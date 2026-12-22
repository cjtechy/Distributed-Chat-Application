-module(chat_ws).

-export([init/2, websocket_init/1, websocket_handle/2, websocket_info/2, terminate/3]).

-define(MAX_ENCRYPTED_MESSAGE_BYTES, 1000000).
-define(AUTH_TIMEOUT_MS, 5000).
-define(GUEST_CHECK_MS, 5000).
-define(WS_OPTS, #{idle_timeout => 600000, max_frame_size => 1048576}).

init(Req, _State) ->
    Qs = cowboy_req:parse_qs(Req),
    case parse_group_id(proplists:get_value(<<"group">>, Qs)) of
        undefined -> reject(Req, 400, <<"{\"error\":\"A valid group ID is required\"}">>);
        GroupId -> init_group(Req, GroupId)
    end.

init_group(Req, GroupId) ->
    {cowboy_websocket, Req, #{pending_auth => true, group_id => GroupId}, ?WS_OPTS}.

reject(Req, Status, Body) ->
    Req2 = cowboy_req:reply(Status, #{
        <<"content-type">> => <<"application/json">>
    }, Body, Req),
    {ok, Req2, #{}}.

websocket_init(#{pending_auth := true} = State) ->
    erlang:send_after(?AUTH_TIMEOUT_MS, self(), auth_timeout),
    {ok, State};
websocket_init(#{username := Username, group_id := GroupId} = State) ->
    start_session(Username, GroupId, State).

start_session(Username, GroupId, State) ->
    case chat_clients:join(self(), Username, GroupId) of
        ok ->
            {Replies, NewState} = connected_replies(Username, GroupId, State),
            case maps:get(guest_id, NewState, undefined) of
                undefined -> ok;
                _ -> erlang:send_after(?GUEST_CHECK_MS, self(), check_guest)
            end,
            {reply, Replies, NewState};
        {error, group_full} ->
            Max = chat_config:max_group_users(),
            Payload = jsone:encode(#{
                type => group_full,
                error => <<"Group is full">>,
                max_users => Max,
                group_id => GroupId
            }),
            {stop, {reply, [{text, Payload}], State}}
    end.

connected_replies(Username, GroupId, State) ->
    {Users, IsNew, GlobalNew} = chat_redis:mark_online(Username, GroupId),
    List = jsone:encode(#{type => online_list, users => Users, group_id => GroupId}),
    Replies = case IsNew of
        true ->
            chat_redis:publish(chat_config:chat_channel(),
                jsone:encode(#{type => online, username => Username, group_id => GroupId})),
            [{text, List}];
        false ->
            [{text, List}]
    end,
    case GlobalNew of
        true ->
            chat_redis:publish(chat_config:chat_channel(),
                jsone:encode(#{type => presence, username => Username, online => true}));
        false ->
            ok
    end,
    Clean = maps:remove(pending_auth, State#{username => Username, group_id => GroupId}),
    {Replies, Clean}.

websocket_handle({text, Raw}, #{pending_auth := true, group_id := GroupId} = State) ->
    try jsone:decode(Raw, [{object_format, map}]) of
        #{<<"type">> := <<"auth">>} = Auth ->
            Ticket = maps:get(<<"ticket">>, Auth, <<>>),
            case authenticate(Ticket, GroupId) of
                {ok, Username, GuestId} ->
                    start_session(Username, GroupId, State#{guest_id => GuestId});
                {error, not_member} ->
                    Payload = jsone:encode(#{type => error, error => <<"Not a member of this group">>}),
                    {stop, {reply, [{text, Payload}], State}};
                {error, _Reason} ->
                    Payload = jsone:encode(#{type => error, error => <<"Invalid or expired room ticket">>}),
                    {stop, {reply, [{text, Payload}], State}}
            end;
        _ ->
            {ok, State}
    catch
        _:_ ->
            {ok, State}
    end;
websocket_handle({text, Raw}, #{username := _, group_id := _} = State) ->
    case active_session(State) of
        true -> handle_message(Raw, State);
        false -> {stop, State}
    end;
websocket_handle(_Frame, State) ->
    {ok, State}.

handle_message(Raw, #{username := Username, group_id := GroupId, guest_id := GuestId} = State) ->
    try jsone:decode(Raw, [{object_format, map}]) of
        #{<<"type">> := <<"auth">>} ->
            {ok, State};
        #{<<"type">> := <<"typing">>} ->
            chat_redis:publish(chat_config:chat_channel(),
                jsone:encode(#{type => typing, username => Username, group_id => GroupId})),
            {ok, State};
        #{<<"type">> := Type} when
                Type =:= <<"call_invite">>;
                Type =:= <<"call_accept">>;
                Type =:= <<"call_reject">>;
                Type =:= <<"call_hangup">>;
                Type =:= <<"call_offer">>;
                Type =:= <<"call_answer">>;
                Type =:= <<"call_ice">>;
                Type =:= <<"call_sfu_answer">> ->
            Error = jsone:encode(#{error => <<"Use the call signaling API.">>}),
            {reply, {text, Error}, State};
        #{<<"type">> := Type} = Receipt when Type =:= <<"viewed">>; Type =:= <<"delivered">> ->
            case receipt_ids(Receipt) of
                [] ->
                    {ok, State};
                Ids ->
                    chat_redis:publish(chat_config:inbound_channel(),
                        jsone:encode(with_guest(#{
                            type => Type,
                            username => Username,
                            group_id => GroupId,
                            ids => Ids
                        }, GuestId))),
                    {ok, State}
            end;
        Payload ->
            case maps:get(<<"message">>, Payload, undefined) of
                Message when is_binary(Message), Message =/= <<>> ->
                    case message_ok(Message) of
                        true ->
                            Inbound = jsone:encode(with_guest(#{
                                username => Username,
                                message => Message,
                                group_id => GroupId
                            }, GuestId)),
                            chat_redis:publish(chat_config:inbound_channel(), Inbound),
                            {ok, State};
                        false ->
                            Error = jsone:encode(#{error => <<"Send messages using an encryption-capable client.">>}),
                            {reply, {text, Error}, State}
                    end;
                _ ->
                    {ok, State}
            end
    catch
        _:_ ->
            {ok, State}
    end.

websocket_info(auth_timeout, #{pending_auth := true} = State) ->
    {stop, State};
websocket_info(auth_timeout, State) ->
    {ok, State};
websocket_info(check_guest, State) ->
    case active_session(State) of
        true ->
            erlang:send_after(?GUEST_CHECK_MS, self(), check_guest),
            {ok, State};
        false -> {stop, State}
    end;
websocket_info({chat, Payload}, State) ->
    case active_session(State) of
        true -> {reply, {text, Payload}, State};
        false -> {stop, State}
    end;
websocket_info(_Info, State) ->
    {ok, State}.

terminate(_Reason, _Req, #{username := Username, group_id := GroupId} = State) ->
    case active_session(State) of
        true -> disconnect_presence(Username, GroupId);
        false -> ok
    end;
terminate(_Reason, _Req, _State) ->
    ok.

disconnect_presence(Username, GroupId) ->
    {WentOffline, GlobalOff, Ts} = chat_redis:mark_offline(Username, GroupId),
    case WentOffline of
        true ->
            chat_redis:publish(chat_config:chat_channel(),
                jsone:encode(#{type => offline, username => Username, group_id => GroupId}));
        false ->
            ok
    end,
    case GlobalOff of
        true ->
            chat_redis:publish(chat_config:chat_channel(),
                jsone:encode(#{type => presence, username => Username, online => false, last_seen => Ts}));
        false ->
            ok
    end,
    ok.

authenticate(Ticket, GroupId) when is_binary(Ticket), byte_size(Ticket) =:= 43 ->
    case chat_redis:consume_ticket(Ticket) of
        {ok, Identity} ->
            case binary:split(Identity, <<":">>, [global]) of
                [Username, Id, Room] ->
                    try
                        case binary_to_integer(Room) of
                            GroupId -> member_or_error(Username, binary_to_integer(Id), GroupId);
                            _ -> {error, invalid_ticket}
                        end
                    catch _:_ -> {error, invalid_ticket}
                    end;
                _ -> {error, invalid_ticket}
            end;
        _ -> {error, invalid_ticket}
    end;
authenticate(_Ticket, _GroupId) ->
    {error, ticket_required}.

member_or_error(Username, GuestId, GroupId) ->
    case valid_identity(Username, GuestId) of
        false -> {error, expired_guest};
        true ->
            case chat_redis:is_member(GroupId, Username) of
                true -> {ok, Username, GuestId};
                false -> {error, not_member}
            end
    end.

valid_identity(Username, undefined) ->
    re:run(Username, <<"^guest_[0-9a-f]{24}\\z">>, [{capture, none}]) =/= match;
valid_identity(Username, GuestId) when is_integer(GuestId), GuestId > 0 ->
    chat_redis:guest_active(Username, GuestId);
valid_identity(_, _) ->
    false.

active_session(#{username := Username, guest_id := GuestId}) ->
    valid_identity(Username, GuestId);
active_session(_) ->
    false.

with_guest(Payload, undefined) -> Payload;
with_guest(Payload, GuestId) -> Payload#{guest_id => GuestId}.

message_ok(<<"e2ee:v1:", _/binary>> = Message) ->
    byte_size(Message) =< 21424 andalso
        re:run(Message, <<"^e2ee:v1:[A-Za-z0-9_-]{43}\\.[A-Za-z0-9_-]{16}\\.[A-Za-z0-9_-]{23,21355}\\z">>,
            [{capture, none}]) =:= match;
message_ok(<<"e2ee:v2:", Payload/binary>> = Message) ->
    byte_size(Message) =< ?MAX_ENCRYPTED_MESSAGE_BYTES andalso
        re:run(Payload, <<"^[A-Za-z0-9_-]+\\z">>, [{capture, none}]) =:= match;
message_ok(_) ->
    false.

parse_group_id(Value) when is_integer(Value), Value > 0 ->
    Value;
parse_group_id(Value) when is_binary(Value) ->
    try binary_to_integer(Value) of
        Id when Id > 0 -> Id;
        _ -> undefined
    catch
        _:_ -> undefined
    end;
parse_group_id(_) ->
    undefined.

receipt_ids(Payload) ->
    Raw = case maps:get(<<"ids">>, Payload, undefined) of
        List when is_list(List) -> List;
        _ ->
            case maps:get(<<"id">>, Payload, undefined) of
                Id when is_integer(Id) -> [Id];
                Id when is_binary(Id) -> [Id];
                _ -> []
            end
    end,
    lists:sublist(Raw, 50).
