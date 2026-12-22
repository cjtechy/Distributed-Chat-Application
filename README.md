# Distributed Chat Application

Real-time chat for a community: a **static frontend**, **FastAPI** for HTTP, auth, and Postgres; **Erlang/OTP** for WebSockets; **Redis** as the bus between them.

Members get a console (chats, group rooms, direct messages, settings). Admins get a portal for members, messages, and health. Live typing, presence, and WhatsApp-style ticks go through Erlang. Voice notes are transcribed on the server. Audio and video calls use WebRTC, with a phone-style overlay that rings on every console screen.

## Architecture

```
Browser  --static HTML/CSS/JS-->  AWS Amplify (or python -m http.server)

Browser  --HTTP (auth, history, groups, inbox, calls, voice)-->  FastAPI  -->  PostgreSQL
                                                                              ^
Browser  --WS  /v1/ws?group=  (auth frame)  ---------------->  Erlang/OTP
                                                                              |
                                                                         Redis Pub/Sub
                                                                         chat:inbound   Erlang → FastAPI (persist + receipts)
                                                                         chat:messages  FastAPI → all Erlang nodes (deliver)
                                                                         chat:group:{id}:members   membership for WS rooms
                                                                         chat:online_users:{id}    presence per room
                                                                         chat:call:ring:{user}     incoming-call inbox
```

1. The UI is static files in `frontend/`. FastAPI does **not** serve those pages (`/` on the API returns `{"message":"api server running"}`).
2. Sign-in, history, groups, DMs, unread counts, transcription, and call signaling stay on FastAPI + Postgres.
3. Live sockets go to Erlang (`ws://127.0.0.1:8080/v1/ws`).
4. Erlang checks a one-time room-bound WebSocket ticket and Redis membership, then publishes chat text to `chat:inbound`.
5. FastAPI batch-writes to Postgres and republishes the saved row on `chat:messages`.
6. Every Erlang node subscribed to `chat:messages` fans out to clients in that room.

Redis payloads on `chat:inbound` and `chat:messages` are HMAC-signed with `SECRET_KEY`. Unsigned or bad signatures are dropped.

Python and Erlang do not share memory. Redis is the contract. Typing and presence skip Postgres; receipts (`delivered` / `viewed`) go inbound so FastAPI can update the row.

### Voice notes

The browser records a short WAV clip and `POST`s it to `/v1/transcribe`. FastAPI runs [SpeechRecognition](https://pypi.org/project/SpeechRecognition/) (`recognize_google`) and returns text into the compose box. No Whisper, no in-browser Web Speech API.

### Calls

Media is **peer-to-peer WebRTC** by default (STUN; optional TURN). Set `WEBRTC_MODE=sfu` and install `aiortc` to relay media through Python.

Signaling is HTTP, not a second WebSocket:

1. `POST /v1/webrtc/signal` publishes `call_*` events on Redis `chat:messages`.
2. Erlang fans those events to whoever is connected to **that room**.
3. Invites are also written to `chat:call:ring:{username}` so a callee who is elsewhere in the app still rings.

Every console page loads `call.js`, polls `GET /v1/webrtc/inbox`, and shows a full-screen overlay (Accept / Decline) above chats, groups, settings, and other rooms. Accepting from another screen opens the right chat and joins. Call events are not stored as chat messages.

If both people call each other at once, one invite is kept and the other side auto-joins (glare). They connect instead of both rings dropping.

## Project structure

```
Distributed-Chat-Application/
├── backend/
│   ├── app/
│   │   ├── main.py            /v1 HTTP API (no static UI)
│   │   ├── database.py        Postgres (users, groups, DMs, messages, receipts)
│   │   ├── redis.py           Pub/Sub, presence, membership cache, call inbox
│   │   ├── message_writer.py  Batched chat inserts
│   │   ├── transcribe.py      SpeechRecognition voice-to-text
│   │   ├── webrtc.py          ICE servers + call signal types
│   │   ├── sfu.py             Optional aiortc media relay
│   │   ├── auth.py            JWT + passwords
│   │   ├── security.py        HMAC bus, cookies, rate limits
│   │   └── models.py          Request/response shapes
│   └── .env.example
├── test/
│   ├── locustfile.py          REST + Community WebSocket load
│   ├── locustfile_rooms.py    Groups + DM WebSocket load
│   ├── seed_load_users.py     Seed guest users and mint JWTs
│   ├── rooms-load.sh          Headless groups/DM runner (Linux)
│   ├── adaptive-load.ps1      Adaptive Locust ramp
│   ├── ws-load.ps1            WebSocket cap test
│   ├── ws-load.js             k6 WebSocket script
│   ├── http-smoke.ps1         hey HTTP smoke
│   └── scale-targets.md       100k users/sec notes
├── erlang-messaging/          Cowboy WebSocket node (chat + call fan-out)
├── frontend/
│   ├── index.html             Landing
│   ├── auth/                  Guest sign-in
│   ├── console/               Chats, rooms, groups, direct, settings
│   ├── scripts/call.js        Global incoming-call overlay
│   ├── console/admin/         Admin portal
│   └── config.js              API_BASE + WS_BASE
├── docker/
│   ├── backend.Dockerfile     FastAPI image
│   ├── erlang.Dockerfile      Cowboy WebSocket image
│   ├── local.env              Shared env for Compose (Postgres/Redis hostnames)
│   └── nginx-frontend.conf    Static UI (pretty URLs)
├── docker-compose.yml         Local stack: Postgres, Redis, API, WS, nginx
├── deploy/
│   ├── cloudformation.yaml   Database + application EC2 stack (frontend is Amplify)
│   └── application.sh        Pull and restart on the application host
```

`frontend/chat.html` only redirects to `/console/chat`.

## Pages

These URLs are the **static frontend**, not FastAPI.

| URL | What it is |
|-----|------------|
| `/` | Landing |
| `/auth/login.html` | Guest sign-in |
| `/console` | Chat list |
| `/console/chat` or `/console/chat?group=<id>` | Room (group or DM); calls start here |
| `/console/group` | Create / join groups |
| `/console/direct` | Private chats |
| `/console/settings` | Session details |
| `/console/admin` | Admin portal (admin sign-in if needed) |
| `/chat` | Redirects to `/console/chat` |

Choose **Continue as a guest** to get a random username. Guest accounts expire after 10 minutes without activity in the app. The server removes the account and returns its username to the guest pool. A recycled username belongs to a new account with fresh credentials and device keys.

Confirm that you’re 18 or older and accept the [Terms and Conditions](frontend/terms.html) to continue as a guest. API clients send `accepted_terms_version: "v2"` with guest sign-in requests.

Click **Chat with a stranger** to join the matching queue. When another guest is also looking, the app opens an encrypted direct chat. **Next stranger** starts a new search and skips your current partner.

Direct chats and groups expire after 10 minutes without messages or an active call. Expiry deletes the conversation and its saved messages and call logs. Viewing a chat or leaving its tab open does not extend the timer.

New accounts start without group memberships. Users can create or join a group, or start a direct message. An existing Community room is available to its current members so they can still access their conversation history.

Incoming calls overlay every `/console/*` screen. Camera and microphone need a secure context (HTTPS, or `http://127.0.0.1`).

## Setup

**Prefer Docker?** Skip this section and use [Run locally with Docker](#run-locally-with-docker).

For a manual install you need **Python 3.11+**, **PostgreSQL**, **Redis**, and **Erlang/OTP 26+**.

From the project root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
Copy-Item backend\.env.example backend\.env
```

Edit `backend/.env` so Postgres and Redis match your machine. FastAPI and Erlang both read this file.

Create the database if it does not exist (names from `.env.example`):

```sql
CREATE USER chatapp WITH PASSWORD 'yourpassword';
CREATE DATABASE chatapp OWNER chatapp;
```

Tables are created on FastAPI startup.

Windows Erlang:

```powershell
winget install Erlang.Erlang
```

Close and reopen PowerShell after install. `erlang-messaging\start.ps1` downloads rebar3 locally.

Redis on WSL/Ubuntu:

```bash
wsl
sudo apt update
sudo apt install redis-server -y
sudo service redis-server start
redis-cli ping
```

You should see `PONG`. Point `REDIS_HOST` at `127.0.0.1` if Redis is reachable from Windows that way.

## Run locally with Docker

This is the simplest way to run the whole stack on one machine. You need **Docker Desktop** (or Docker Engine + Compose v2). You do **not** need a local Python venv, Postgres, Redis, or Erlang install.

From the project root:

```powershell
docker compose up --build
```

That starts five services:

| Service | What it is | Port on your machine |
|---------|------------|----------------------|
| `postgres` | PostgreSQL 16 | `5432` |
| `redis` | Redis 7 | `6379` |
| `api` | FastAPI (`docker/backend.Dockerfile`) | `8000` |
| `ws` | Erlang WebSockets (`docker/erlang.Dockerfile`) | `8080` |
| `frontend` | nginx serving `frontend/` | `5500` and `80` |

Open:

- App: [http://127.0.0.1:5500](http://127.0.0.1:5500) (or [http://127.0.0.1](http://127.0.0.1) on port 80)
- Console (after sign-in): [http://127.0.0.1:5500/console](http://127.0.0.1:5500/console)
- Admin portal: [http://127.0.0.1:5500/console/admin](http://127.0.0.1:5500/console/admin)
- API health: [http://127.0.0.1:8000/v1/health](http://127.0.0.1:8000/v1/health)
- Erlang health: [http://127.0.0.1:8080/health](http://127.0.0.1:8080/health)

`frontend/config.js` already points at `127.0.0.1:8000` and `127.0.0.1:8080` when the hostname is `localhost` or `127.0.0.1`. Open the UI on those hosts, not a LAN IP, or the browser will use the production API instead.

Compose reads **`docker/local.env`**, not `backend/.env`. Hostnames there are the Compose service names (`postgres`, `redis`). Defaults include a bootstrap admin (`ADMIN_USERNAME=admin` / `ADMIN_PASSWORD=change-me-admin`). Change those before sharing the machine.

Useful commands:

```powershell
docker compose up --build          # first run, or after backend / Erlang code changes
docker compose up -d               # background
docker compose logs -f api ws      # follow API and WebSocket logs
docker compose down                # stop containers (keeps the Postgres volume)
docker compose down -v             # stop and delete chat data
```

The frontend is bind-mounted from `./frontend`, so HTML/CSS/JS edits show up after a hard-refresh. Rebuild `api` or `ws` after changing Python or Erlang:

```powershell
docker compose up --build api ws
```

If port **5432** or **6379** is already in use (local Postgres/Redis), stop those processes or change the host ports in `docker-compose.yml`.

Stop Compose with `Ctrl+C` in the foreground terminal, or `docker compose down`.

## Run without Docker

You need **three** processes: API, Erlang, and the static UI.

**Terminal 1 — FastAPI**

```powershell
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

**Terminal 2 — Erlang**

```powershell
.\erlang-messaging\start.ps1
```

**Terminal 3 — frontend**

```powershell
cd frontend
python -m http.server 5500
```

- App: [http://127.0.0.1:5500](http://127.0.0.1:5500)
- Console (after sign-in): [http://127.0.0.1:5500/console](http://127.0.0.1:5500/console)
- API health: [http://127.0.0.1:8000/v1/health](http://127.0.0.1:8000/v1/health)
- Erlang health: [http://127.0.0.1:8080/health](http://127.0.0.1:8080/health)

`frontend/config.js` (local defaults):

```javascript
window.APP_CONFIG = {
  API_BASE: "http://127.0.0.1:8000/v1",
  WS_BASE: "ws://127.0.0.1:8080/v1",
};
```

Set `ADMIN_USERNAME` and `ADMIN_PASSWORD` in the backend environment to provision an admin at startup. The admin portal has a separate password sign-in.

Restart Erlang after changing messaging code (`start.ps1`). FastAPI `--reload` only watches `backend/`. Hard-refresh the frontend after changing JS/CSS.

See [erlang-messaging/README.md](erlang-messaging/README.md).

## Sign-in CAPTCHA

The Python API generates CAPTCHA images for guest and admin sign-in and stores each answer in Redis for three minutes. Each challenge can be used once. Rebuild the Compose API to install the image library, or reinstall `backend/requirements.txt` for a standalone API.

## HTTP API (`/v1`)

Guest sign-in returns a JWT for chat APIs. Send `Authorization: Bearer <token>` with guest requests. Both sign-in requests require the challenge ID in `captcha_id` and the typed characters in `captcha_answer`.

The admin portal uses a separate HttpOnly cookie with a one-hour lifetime. Admin mutations require the `X-CSRF-Token` returned by admin sign-in or `GET /admin/session`. Admin logout ends the current session. A password change ends all sessions for that account, including the one used to change it. Admin accounts use the portal, and guests use the chat app.

| Endpoint | Purpose |
|----------|---------|
| `GET /captcha` | New CAPTCHA challenge with an ID and base64-encoded PNG |
| `POST /login` | Admin password sign-in (rate-limited; sets HttpOnly session cookie) |
| `POST /guest` | Create or resume a browser-generated guest account (rate-limited; sets HttpOnly session cookie) |
| `POST /guest/activity` | Renew a guest account during user activity |
| `POST /logout` | Clear session cookie |
| `GET /me` | Current user + `is_admin` |
| `GET /ws-ticket?group_id=<id>` | One-time 30s ticket for the Erlang WebSocket. Guests need a ticket for their room. |
| `POST /transcribe` | Voice note → text (`multipart` WAV, SpeechRecognition) |
| `GET /webrtc/ice` | STUN/TURN servers + `p2p` / `sfu` mode |
| `POST /webrtc/signal` | Call signaling (`call_invite`, accept, reject, hangup, SDP, ICE) |
| `GET /webrtc/inbox` | Pending incoming call for this user (global ring) |
| `POST /webrtc/sfu/{call_id}` | SFU offer/answer/leave (only if `WEBRTC_MODE=sfu`) |
| `GET /groups`, `POST /groups` | List / create rooms (DMs excluded from the list) |
| `GET /groups/{id}`, `POST /groups/{id}/join` | Room details / join |
| `POST /groups/{id}/read` | Mark a room read (clears unread badge) |
| `GET /people` | Other members |
| `GET /direct`, `POST /direct` | List DMs / open a DM (`{"username": "..."}`) |
| `GET /inbox` | Unread totals for Groups vs Direct |
| `GET /messages?group_id=` | History for a room |
| `GET/PATCH/DELETE /messages/{id}` | Read / edit / delete your message (must be a member of that room) |
| `GET /online?group_id=` | Who is online in that room (members only) |
| `GET /health` | Public liveness (`{"ok": true}`) |
| `GET /status` | Public service health |
| `GET /admin/status` | Internal Postgres, Redis, and writer diagnostics |
| `GET /admin/session` | Current admin username and CSRF token |
| `POST /admin/logout` | Revoke the current admin session |
| `GET /admin/*` | Overview, members, messages (admin session cookie) |
| `PATCH /admin/password` | Change your admin account password using the current password |
| `PATCH /admin/video-calls` | Enable or disable video calls system-wide |
| `GET /admin/chats` | List active direct chats and groups |
| `GET /admin/chats/{group_id}` | View message and call activity for an active chat |
| `DELETE /admin/chats/{group_id}` | End a direct chat and delete its history |

## WebSocket (Erlang)

`ws://127.0.0.1:8080/v1/ws?group=<id>`

First frame after connect (token is **not** put in the URL):

```json
{"type":"auth","ticket":"<from GET /v1/ws-ticket>"}
```

- Invalid auth → JSON `{"type":"error",...}` and the socket closes. Not a member of that group → same.
- Room is full → JSON `{"type":"group_full","max_users":...}` and the socket closes.
- Client → server: `{"message":"e2ee:v2:..."}` (client-encrypted text, up to 4000 characters before encryption), `{"type":"typing"}`, `{"type":"delivered","ids":[...]}`, `{"type":"viewed","ids":[...]}`.
- Server → client: chat rows, `online` / `offline` / `online_list`, `typing`, `update`, `delete`, `delivered`, `viewed`, and `call_*` signaling (invite / accept / reject / hangup / offer / answer / ice) for clients **in that room**. Callees who are elsewhere in the app get the invite from `GET /webrtc/inbox`.

Ticks: one grey = sent, two grey = delivered, two blue = viewed.

## Message encryption

Each browser creates its encryption and signing keys automatically on sign-in. Users can send once the participants have signed in on an encryption-capable device. Use HTTPS in production or localhost for development.

New text and edits are signed and encrypted for the conversation's devices using JOSE. FastAPI and Erlang handle ciphertext. The server still sees room membership, sender names, and timestamps. Old plaintext messages are labeled **Unencrypted**, and the microphone feature still sends audio to the server if you use it for transcription.

The browser trusts the device directory on first contact and pins those device keys. Compare fingerprints using the lock button. Devices added after first contact require approval before they can receive new messages. The browser stores its private keys in IndexedDB. A new device can't read messages sent before it was enrolled, and clearing browser data removes access to that device's old messages. Chats encrypted with a previously saved conversation key remain readable in that browser.

The static frontend bundles JOSE 6.3.1 under [its MIT license](frontend/scripts/vendor/jose.LICENSE.md). The bundle exports `CompactSign`, `compactVerify`, `GeneralEncrypt`, and `generalDecrypt` from the package's Web API build.

## Configuration (`backend/.env`)

| Variable | Purpose |
|----------|---------|
| `HOST` / `PORT` | FastAPI bind (default `127.0.0.1:8000`) |
| `SECRET_KEY` | JWT + Redis HMAC secret (min 32 bytes; never the example value) |
| `JWT_EXPIRE_HOURS` | Token lifetime (default `24`) |
| `COOKIE_SECURE` | Set `1` so the session cookie is HTTPS-only |
| `ADMIN_COOKIE_CROSS_SITE` | Set `1` only if the admin frontend and HTTPS API use different sites and the browser allows third-party cookies |
| `AUTH_RATE_LIMIT_LOCAL` | Set `0` for isolated loopback load tests. Limits are enabled by default and shared through Redis |
| `CORS_ORIGINS` | Browser origins (`*` locally; list exact origins in production) |
| `POSTGRES_*` | Database + pool (`POSTGRES_POOL_MIN` / `MAX`) |
| `MESSAGE_BATCH_SIZE` / `MESSAGE_FLUSH_MS` | Chat insert batching (default `25` / `50`) |
| `REDIS_HOST` / `PORT` / `PASSWORD` / `DB` | Redis |
| `REDIS_CHAT_CHANNEL` | Fan-out channel (default `chat:messages`) |
| `REDIS_INBOUND_CHANNEL` | Persist + receipts (default `chat:inbound`) |
| `REDIS_ONLINE_KEY` | Presence hash prefix (`chat:online_users:{group_id}`) |
| `REDIS_USERNAME_KEY` | Username cache |
| `MAX_GROUP_USERS` | Max concurrent sockets per room (default `1000`) |
| `BCRYPT_ROUNDS` | Password cost (default `12`; `4` only for load-test seeding) |
| `ERLANG_WS_PORT` | Cowboy port (default `8080`) |
| `TRANSCRIBE_LANGUAGE` | SpeechRecognition language (default `en-US`) |
| `TRANSCRIBE_MAX_BYTES` | Max voice upload (default `5242880`) |
| `WEBRTC_MODE` | `p2p` (default) or `sfu` (needs `aiortc`) |
| `TURN_URL` / `TURN_USERNAME` / `TURN_PASSWORD` | Optional TURN for calls behind strict NAT |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Optional bootstrap admin |

Frontend URLs live in `frontend/config.js`. Amplify serves that file as-is.

## Deploy

### Frontend on AWS Amplify

In the Amplify console, choose **Deploy from GitHub**, select the repository, and enter these values on the **Configure your app** screen.

| Field | Value |
|---|---|
| Branch | `main` |
| Root directory | `frontend` |
| Framework | `Other` |
| Install command | `true` |
| Build command | `echo "Static frontend ready"` |
| Output directory | `.` |
| Database and authentication | Leave unchecked |
| Environment variables | Leave empty |
| Permissions | Create a new role (default) |

The frontend is static HTML, CSS, and JavaScript. The output directory `.` publishes the contents of `frontend`. Choose **Create and Deploy**, then open the deployment URL. [AWS Amplify setup guide](https://docs.aws.amazon.com/amplify/latest/userguide/deploy-your-app-app.html)

Open `/auth/login.html` on the deployment URL to test guest sign-in. The page loads from Amplify and shows the connection status while it requests the CAPTCHA from the API.

To serve the custom 404 page on Amplify, open **Hosting → Rewrites and redirects** and add this rule after any specific redirects. If a catch-all rule currently rewrites every path to `/index.html`, replace it with this rule. After deployment, visit `/missing-page` and confirm it displays **Page not found** with HTTP status `404`. [Amplify custom 404 example](https://docs.aws.amazon.com/amplify/hosting/userguide/redirect-rewrite-examples.html#simple-redirects-and-rewrites)

```json
{
  "source": "/<*>",
  "target": "/404.html",
  "status": "404",
  "condition": null
}
```

For an existing Amplify Hosting app that uses the repository’s [`amplify.yml`](amplify.yml), set `AMPLIFY_MONOREPO_APP_ROOT=frontend` in **Hosting → Environment variables** and redeploy `main`. With auto build enabled, future pushes to `main` trigger a frontend deployment. [Amplify Hosting monorepo settings](https://docs.aws.amazon.com/amplify/latest/userguide/monorepo-configuration.html)

### Backend on Lightsail

The [Lightsail CloudFormation template](deploy/lightsail.yaml) defaults to the 4 GB Linux bundle. On first boot it pulls the app from GitHub, generates credentials on the instance, and starts PostgreSQL, Redis, FastAPI, Erlang, and Caddy. Caddy serves HTTPS and WebSockets on ports 80 and 443. The database, Redis, and application ports stay on the private Docker network. [Lightsail bundles](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-bundles.html)

1. In the CloudFormation console, create a stack and upload `deploy/lightsail.yaml`. The template uses the same `AllowedSshCidr`, `KeyName`, `RepoUrl`, `ApiDomain`, `WsDomain`, `FrontendOrigin`, `CertbotEmail`, and `AdminUsername` parameter names as the EC2 template. Leave `AllowedSshCidr` blank to use browser SSH in Lightsail. Set `FrontendOrigin` to your exact Amplify site origin. For `KeyName`, enter an existing Lightsail key pair in the stack’s Region or leave it blank to use the regional default. [CloudFormation console setup](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/cfn-console-create-stack.html)

   If you want to connect directly with your SSH client, run this from the network you’ll connect from and paste the printed value into `AllowedSshCidr`.

   ```bash
   ssh_ipv4=$(curl -4fsS https://checkip.amazonaws.com) && printf '%s/32\n' "$ssh_ipv4"
   ```

2. Keep the default API and WebSocket hostnames to match [`frontend/config.js`](frontend/config.js). If your public DNS zone is in Route 53, set `HostedZoneId` to create both A records. Otherwise, point both hostnames to the stack’s `StaticIpv4` output at your DNS provider. Caddy issues certificates when DNS points to the instance and uses `CertbotEmail` as the optional certificate contact. [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)
3. In the Lightsail console, open the backend instance and choose **Connect using SSH**. If you set `AllowedSshCidr`, you can also connect using the `SshHost` stack output. Wait for first-boot setup and check the service status.

   ```bash
   sudo cloud-init status --wait
   sudo distributed-chat-compose ps
   ```

   Open the `ApiHealthUrl` and `WebSocketHealthUrl` stack outputs after DNS is ready. The API health response should show `"ok": true`. On the Amplify site, test `/auth/login.html` and send a test message.
4. The initial admin username comes from `AdminUsername` and defaults to `admin`. On the instance, retrieve the bootstrap password privately:

   ```bash
   sudo grep '^ADMIN_PASSWORD=' /etc/distributed-chat/server.env
   ```

   Sign in at `/console/admin` and change the password under **Settings → Account**. Use a frontend custom domain on the same site as the API for admin cookies. If the frontend uses a different site, `AdminCookieCrossSite=1` also requires browser support for third-party cookies.

For startup troubleshooting, check `sudo tail -n 150 /var/log/cloud-init-output.log` and `sudo distributed-chat-compose logs --tail=80`. If the first-boot log from an older template shows `set: Illegal option -o pipefail` in `part-001`, run the saved app setup with Bash on the existing instance:

```bash
script=/var/lib/cloud/instance/scripts/part-001
pattern='^[[:space:]]*set -euo pipefail[[:space:]]*$'
sudo grep -q "$pattern" "$script" && sudo sed -n "/$pattern/,\$p" "$script" | sudo bash
sudo distributed-chat-compose ps
```

To update an existing deployment from a branch:

```bash
sudo git -C /opt/distributed-chat pull --ff-only
sudo distributed-chat-compose up -d --build
```

#### Show the matched stranger’s country

If Cloudflare proxies the API hostname, enable **Network → IP Geolocation** in Cloudflare. On Lightsail, Caddy forwards the immediate Cloudflare proxy address to the API. The API checks that address against [Cloudflare’s published IP ranges](https://www.cloudflare.com/ips/) before using the visitor’s country header. This path works without a GeoLite2 database. [Cloudflare IP Geolocation instructions](https://developers.cloudflare.com/network/ip-geolocation/)

For direct API traffic, configure the country database below. It also serves as a fallback when a trusted Cloudflare proxy forwards the visitor’s IP without a usable country code.

Download and extract the [GeoLite2 Country MMDB](https://support.maxmind.com/knowledge-base/articles/download-and-update-maxmind-databases). Copy `GeoLite2-Country.mmdb` to the Lightsail instance, then install it from the directory containing the file.

```bash
sudo install -d -m 0755 /etc/distributed-chat/geoip
sudo install -m 0644 GeoLite2-Country.mmdb /etc/distributed-chat/geoip/GeoLite2-Country.mmdb
```

New Lightsail stacks mount this directory automatically. On an existing instance, use `sudoedit /etc/distributed-chat/compose.lightsail.yml` to add this mount under `services.api`. If `api` already has a `volumes` list, append the item to it.

```yaml
    volumes:
      - /etc/distributed-chat/geoip:/opt/chat/geoip:ro
```

Apply the change with `sudo distributed-chat-compose up -d --build --wait api` and deploy the updated frontend. The API looks up an approximate country through the trusted proxy when a guest starts searching and shares the country code with their match. The chat shows **Stranger joined** when the MMDB is unavailable or the address has no country. After replacing the database file with an updated copy, restart the API so it opens the new file.

### Backend on EC2

The historical template was removed from tracking in `0954b38`. A recovered copy is for reference until its credential bootstrap is updated. The original EC2 user data embeds secret values and enables shell tracing.

The CloudFormation stack creates two EC2 tiers.

| Tier | What runs |
|------|-----------|
| **Database** | PostgreSQL + Redis |
| **Application** | FastAPI + Erlang + nginx (API and WebSocket) + Coturn (TURN) |

Passwords are stack parameters (`NoEcho`). Do not put them in the template or commit them. `FrontendOrigin` is only CORS for the existing Amplify URL.

Copy `deploy/cloudformation-parameters.example.json` to `deploy/cloudformation-parameters.json` (gitignored), fill in VPC/subnet/key/domains, and set `RedisPassword` to the Redis `requirepass` value. Then:

```bash
aws cloudformation create-stack \
  --stack-name distributed-chat \
  --template-body file://deploy/cloudformation.yaml \
  --parameters file://deploy/cloudformation-parameters.json \
  --capabilities CAPABILITY_IAM
```

Point `ApiDomain` and `WsDomain` A records at the stack output `LogicElasticIp`. If you set `CertbotEmail`, userdata requests Let's Encrypt once DNS matches.

Logs: `/var/log/chat-db-userdata.log` and `/var/log/chat-logic-userdata.log`. To pull a new commit on the application host:

```bash
sudo -u ubuntu sh /opt/chat/deploy/application.sh
```

**TURN (calls across different networks):** on the application EC2, open UDP/TCP **3478** and UDP **49160–49200** in the security group, then:

```bash
sudo sh /opt/chat/deploy/coturn.sh
```

That installs Coturn, writes `TURN_URL` / `TURN_USERNAME` / `TURN_PASSWORD` into `backend/.env`, and restarts `chat-api`.

**Multiple FastAPI processes:** Redis Pub/Sub delivers `chat:inbound` to every subscriber. Only **one** FastAPI process should run the inbound writer, or you will duplicate rows. Extra FastAPI instances can serve HTTP only.

## Performance testing

Start FastAPI **without** `--reload` and keep Erlang running.

The HTTP smoke script prompts for the CAPTCHA. For automated guest seeding, set `LOAD_CAPTCHA_REDIS_URL` to the isolated test deployment’s Redis URL so the scripts can seed one-use challenge fixtures. For local Compose, use `redis://127.0.0.1:6379/0`.

```powershell
pip install -r test\requirements.txt
```

| Tool | Script |
|------|--------|
| Locust (REST + WS) | Set `LOAD_GROUP_ID` to a user-created test group, then run `locust -f test/locustfile.py --host=http://127.0.0.1:8000` → [http://localhost:8089](http://localhost:8089) |
| Groups + DMs | `sh test/rooms-load.sh` (see below) |
| Adaptive ramp | `.\test\adaptive-load.ps1` (local default: 5 users/sec, max 200) |
| WebSocket cap test | `.\test\ws-load.ps1` (pre-seeds JWTs; default 1000 connections) |
| k6 | Seed at least 100 guests, then set `LOAD_TOKEN_FILE` and `LOAD_GROUP_ID` when running `k6 run test/ws-load.js` |
| HTTP smoke | `.\test\http-smoke.ps1` |

Adaptive health **ignores** `/v1/guest` and `/v1/login` so bcrypt does not dominate p95. The adaptive and WebSocket PowerShell scripts also use `LOAD_GROUP_ID`.

`ws-load.ps1` optional: `BCRYPT_ROUNDS=4` in `.env` (dev only) before seeding, then restart uvicorn. Reuse tokens with `-SkipSeed`.

**Groups and DMs.** Seed tokens, then on the app host:

```bash
/opt/chat/.venv/bin/python /opt/chat/test/seed_load_users.py \
  --host http://127.0.0.1:8000 --count 400 --tokens-out /tmp/load-tokens.json

# mixed: ~half in LOAD_GROUP_COUNT rooms, ~half in 1:1 DMs
USERS=400 SPAWN=10 TIME=120s LOAD_ROOM_MODE=mixed LOAD_GROUP_COUNT=20 \
  sh /opt/chat/test/rooms-load.sh

LOAD_ROOM_MODE=groups USERS=400 LOAD_GROUP_COUNT=20 sh /opt/chat/test/rooms-load.sh
LOAD_ROOM_MODE=direct USERS=200 sh /opt/chat/test/rooms-load.sh
```

Look at `WS /v1/ws group send` and `WS /v1/ws direct send` separately. These timings run from the send to the matching saved-message echo. To find the point where performance degrades, run fixed stages such as 10, 25, 50, and 100 users for two minutes each. Compare each stage’s p95, errors, and throughput, and watch `message_writer_queue` in the admin overview. Use a fresh token pool for each stage and an even `USERS` count for DMs. The room test covers group and direct messaging. Stranger matching needs its own workload.

Cloud-scale Locust profiles (`Staging` / `Production`) are documented in [test/scale-targets.md](test/scale-targets.md). They are not something this laptop stack can run.

While tests run: [http://127.0.0.1:8000/v1/health](http://127.0.0.1:8000/v1/health) and [http://127.0.0.1:8080/health](http://127.0.0.1:8080/health).

Typical local bottlenecks include bcrypt during sign-in, Postgres write rate (watch `message_writer_queue`), and Windows socket limits at high WebSocket counts.

### Local benchmark (Aug 2026)

Windows laptop, FastAPI + Erlang + Redis (WSL). Architecture check, not an SLA.

**Mixed REST + WS** (`adaptive-load.ps1`, `-MaxUsers 100`, `-MaxP95Ms 2000`): ~80 concurrent users, 40 WS connections, `/v1/messages` p95 ~26 ms, WS send p95 ~1 ms, 0% failures.

**WS-only** (`ws-load.ps1`, 1000 target, 100/sec spawn): **850** stable connections, 0% connect failures, ~121 msg/s, successful send p95 ~7 ms. Send failures climbed under sustained load (`ConnectionResetError 10054`) — sockets dropped, not slow Redis.

Group cap is `MAX_GROUP_USERS` (default 1000), enforced in Erlang.
