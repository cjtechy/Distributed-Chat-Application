import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from psycopg_pool import AsyncConnectionPool

from app.models import ENCRYPTED_MESSAGE_PREFIX

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

POSTGRES_HOST = os.getenv("POSTGRES_HOST", "127.0.0.1")
POSTGRES_PORT = int(os.getenv("POSTGRES_PORT", "5432"))
POSTGRES_USER = os.getenv("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "")
POSTGRES_DB = os.getenv("POSTGRES_DB", "chat")
POSTGRES_POOL_MIN = int(os.getenv("POSTGRES_POOL_MIN", "2"))
POSTGRES_POOL_MAX = int(os.getenv("POSTGRES_POOL_MAX", "20"))
GUEST_IDLE_SECONDS = 600

POSTGRES_CONNINFO = (
    f"host={POSTGRES_HOST} port={POSTGRES_PORT} "
    f"user={POSTGRES_USER} password={POSTGRES_PASSWORD} "
    f"dbname={POSTGRES_DB} connect_timeout=3"
)

pool: AsyncConnectionPool | None = None


def sanitize_postgres_error(message: str) -> str:
    if POSTGRES_PASSWORD:
        return message.replace(POSTGRES_PASSWORD, "****")
    return message


async def open_pool() -> None:
    global pool
    pool = AsyncConnectionPool(
        conninfo=POSTGRES_CONNINFO,
        min_size=POSTGRES_POOL_MIN,
        max_size=POSTGRES_POOL_MAX,
        open=False,
    )
    await pool.open()
    await init_db()


async def close_pool() -> None:
    global pool
    if pool is not None:
        await pool.close()
        pool = None


async def init_db() -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                name TEXT PRIMARY KEY,
                enabled BOOLEAN NOT NULL
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL
            )
            """
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_admin_sessions_user ON admin_sessions (user_id)")
        await conn.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE
            """
        )
        await conn.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS guest_last_active TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS guest_claim TEXT UNIQUE,
            ADD COLUMN IF NOT EXISTS accepted_terms_version TEXT,
            ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ
            """
        )
        await conn.execute(
            """
            UPDATE users SET guest_last_active = NOW()
            WHERE username ~ '^guest_[0-9a-f]{24}$' AND guest_last_active IS NULL
            """
        )
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_guest_activity ON users (guest_last_active)
            WHERE guest_last_active IS NOT NULL AND NOT is_admin
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS guest_username_pool (
                username TEXT PRIMARY KEY,
                old_user_id INTEGER NOT NULL,
                group_ids INTEGER[] NOT NULL,
                ready BOOLEAN NOT NULL DEFAULT FALSE
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS encryption_devices (
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                device_id TEXT NOT NULL,
                encryption_key TEXT NOT NULL,
                signing_key TEXT NOT NULL,
                PRIMARY KEY (username, device_id)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                username TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_id_desc
            ON messages (id DESC)
            """
        )
        await conn.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS email TEXT
            """
        )
        await conn.execute(
            """
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS viewed_at TIMESTAMPTZ
            """
        )
        await conn.execute(
            """
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS groups (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                created_by TEXT NOT NULL,
                is_default BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await conn.execute(
            """
            ALTER TABLE groups
            ADD COLUMN IF NOT EXISTS is_direct BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS is_stranger BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS stranger_left BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS feedback_round INTEGER NOT NULL DEFAULT 0
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS group_members (
                group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (group_id, username)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS direct_chats (
                user_low TEXT NOT NULL,
                user_high TEXT NOT NULL,
                group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                PRIMARY KEY (user_low, user_high)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stranger_queue (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                search_id UUID NOT NULL,
                previous_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                matched_room INTEGER REFERENCES groups(id) ON DELETE CASCADE,
                touched_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
            )
            """
        )
        await conn.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'stranger_queue'::regclass
                      AND conname = 'stranger_queue_matched_room_fkey' AND confdeltype <> 'c'
                ) THEN
                    ALTER TABLE stranger_queue DROP CONSTRAINT stranger_queue_matched_room_fkey;
                    ALTER TABLE stranger_queue ADD CONSTRAINT stranger_queue_matched_room_fkey
                        FOREIGN KEY (matched_room) REFERENCES groups(id) ON DELETE CASCADE;
                END IF;
            END
            $$
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stranger_matched_room ON stranger_queue (matched_room) WHERE matched_room IS NOT NULL"
        )
        await conn.execute(
            "ALTER TABLE stranger_queue ADD COLUMN IF NOT EXISTS search_until TIMESTAMPTZ NOT NULL DEFAULT NOW()"
        )
        await conn.execute("ALTER TABLE stranger_queue ADD COLUMN IF NOT EXISTS country_code VARCHAR(2)")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stranger_search_until ON stranger_queue (search_until) WHERE matched_room IS NULL"
        )
        await conn.execute("DROP INDEX IF EXISTS idx_stranger_waiting")
        await conn.execute(
            """
            ALTER TABLE group_members
            ADD COLUMN IF NOT EXISTS last_read_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ADD COLUMN IF NOT EXISTS stranger_country_code VARCHAR(2)
            """
        )
        await conn.execute(
            """
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS group_id INTEGER
            """
        )
        await conn.execute(
            """
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS call_id TEXT,
            ADD COLUMN IF NOT EXISTS call_status TEXT
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_call
            ON messages (group_id, call_id)
            WHERE call_id IS NOT NULL
            """
        )
        await conn.execute(
            """
            UPDATE messages
            SET group_id = legacy_room.id
            FROM (SELECT id FROM groups WHERE is_default ORDER BY id LIMIT 1) AS legacy_room
            WHERE messages.group_id IS NULL
            """
        )
        await setup_chat_expiry(conn)
        await setup_chat_feedback(conn)
        await conn.commit()
    await _bootstrap_admin()


async def setup_chat_expiry(conn) -> None:
    await conn.execute("ALTER TABLE groups ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_group ON messages (group_id)")
    await conn.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_attrdef d
                JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
                WHERE d.adrelid = 'groups'::regclass AND a.attname = 'expires_at'
                  AND pg_get_expr(d.adbin, d.adrelid) = '(clock_timestamp() + ''00:05:00''::interval)'
            ) THEN
                UPDATE groups
                SET expires_at = expires_at + INTERVAL '5 minutes'
                WHERE expires_at > clock_timestamp();
            END IF;
        END
        $$
        """
    )
    await conn.execute(
        """
        UPDATE groups g
        SET expires_at = GREATEST(g.created_at, (
            SELECT MAX(m.created_at) FROM messages m WHERE m.group_id = g.id
        )) + INTERVAL '10 minutes'
        WHERE g.expires_at IS NULL
        """
    )
    await conn.execute(
        """
        ALTER TABLE groups
        ALTER COLUMN expires_at SET DEFAULT (clock_timestamp() + INTERVAL '10 minutes'),
        ALTER COLUMN expires_at SET NOT NULL
        """
    )
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_groups_expiry ON groups (expires_at)")
    await conn.execute("CREATE TABLE IF NOT EXISTS expired_chat_rooms (group_id INTEGER PRIMARY KEY)")
    await conn.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'messages_group_expiry_fk'
                           AND conrelid = 'messages'::regclass) THEN
                ALTER TABLE messages ADD CONSTRAINT messages_group_expiry_fk
                    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $$
        """
    )
    await conn.execute(
        """
        CREATE OR REPLACE FUNCTION renew_chat_on_message() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.group_id IS NOT NULL THEN
                UPDATE groups SET expires_at = clock_timestamp() + INTERVAL '10 minutes'
                WHERE id = NEW.group_id AND expires_at > clock_timestamp();
                IF NOT FOUND THEN
                    RAISE foreign_key_violation USING MESSAGE = 'This chat has expired';
                END IF;
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    await conn.execute(
        """
        CREATE OR REPLACE TRIGGER renew_chat_on_message
        BEFORE INSERT OR UPDATE OF message, call_status ON messages
        FOR EACH ROW EXECUTE FUNCTION renew_chat_on_message()
        """
    )
    await conn.execute(
        """
        CREATE OR REPLACE FUNCTION queue_expired_chat() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO expired_chat_rooms (group_id) VALUES (OLD.id) ON CONFLICT DO NOTHING;
            RETURN OLD;
        END
        $$
        """
    )
    await conn.execute(
        """
        CREATE OR REPLACE TRIGGER queue_expired_chat AFTER DELETE ON groups
        FOR EACH ROW EXECUTE FUNCTION queue_expired_chat()
        """
    )


async def touch_chat(group_id: int) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE groups SET expires_at = clock_timestamp() + INTERVAL '10 minutes'
            WHERE id = %s AND expires_at > clock_timestamp()
            """,
            (group_id,),
        )
        await conn.commit()
    return result.rowcount == 1


async def setup_chat_feedback(conn) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_feedback_slots (
            group_id INTEGER NOT NULL,
            feedback_round INTEGER NOT NULL,
            guest_id INTEGER NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            rated BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (group_id, feedback_round, guest_id)
        )
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS chat_feedback_slots_expiry ON chat_feedback_slots (expires_at)")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_feedback_totals (
            day DATE NOT NULL,
            positive BOOLEAN NOT NULL,
            votes BIGINT NOT NULL,
            PRIMARY KEY (day, positive)
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_feedback_comments (
            id BIGSERIAL PRIMARY KEY,
            group_id INTEGER NOT NULL,
            feedback_round INTEGER NOT NULL,
            guest_id INTEGER NOT NULL,
            feedback_text TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (group_id, feedback_round, guest_id)
        )
    """)
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS chat_feedback_comments_created_at ON chat_feedback_comments (created_at DESC)"
    )
    await conn.execute("""
        CREATE OR REPLACE FUNCTION open_chat_feedback() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO chat_feedback_slots (group_id, feedback_round, guest_id, expires_at)
            SELECT OLD.id, OLD.feedback_round, u.id, clock_timestamp() + INTERVAL '10 minutes'
            FROM group_members m JOIN users u ON u.username = m.username
            WHERE m.group_id = OLD.id AND u.guest_last_active IS NOT NULL
            ON CONFLICT DO NOTHING;
            RETURN OLD;
        END
        $$
    """)
    await conn.execute("""
        CREATE OR REPLACE TRIGGER open_feedback_on_stranger_departure
        AFTER UPDATE OF stranger_left ON groups
        FOR EACH ROW WHEN (OLD.is_stranger AND NOT OLD.stranger_left AND NEW.stranger_left)
        EXECUTE FUNCTION open_chat_feedback()
    """)
    await conn.execute("""
        CREATE OR REPLACE TRIGGER open_feedback_on_stranger_chat_end
        BEFORE DELETE ON groups
        FOR EACH ROW WHEN (OLD.is_stranger AND NOT OLD.stranger_left)
        EXECUTE FUNCTION open_chat_feedback()
    """)


async def save_chat_feedback(group_id: int, feedback_round: int, guest_id: int, positive: bool) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        vote = await conn.execute(
            """
            WITH claimed AS (
                UPDATE chat_feedback_slots SET rated = TRUE
                WHERE group_id = %s AND feedback_round = %s AND guest_id = %s
                  AND NOT rated AND expires_at > clock_timestamp()
                RETURNING 1
            )
            INSERT INTO chat_feedback_totals (day, positive, votes)
            SELECT CURRENT_DATE, %s, 1 FROM claimed
            ON CONFLICT (day, positive) DO UPDATE SET votes = chat_feedback_totals.votes + 1
            """,
            (group_id, feedback_round, guest_id, positive),
        )
        if vote.rowcount:
            await conn.commit()
            return True
        existing = await conn.execute(
            """
            SELECT 1 FROM chat_feedback_slots
            WHERE group_id = %s AND feedback_round = %s AND guest_id = %s
              AND rated AND expires_at > clock_timestamp()
            """,
            (group_id, feedback_round, guest_id),
        )
        return bool(await existing.fetchone())


async def chat_feedback_totals() -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute("""
            SELECT COALESCE(SUM(votes) FILTER (WHERE positive), 0)::bigint,
                   COALESCE(SUM(votes) FILTER (WHERE NOT positive), 0)::bigint
            FROM chat_feedback_totals
        """)
        positive, negative = await result.fetchone()
    return {"positive": positive, "negative": negative}


async def save_chat_feedback_comment(
    group_id: int, feedback_round: int, guest_id: int, feedback_text: str
) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO chat_feedback_comments (group_id, feedback_round, guest_id, feedback_text)
            SELECT %s, %s, %s, %s
            WHERE EXISTS (
                SELECT 1 FROM chat_feedback_slots
                WHERE group_id = %s AND feedback_round = %s AND guest_id = %s
                  AND expires_at > clock_timestamp()
            )
            ON CONFLICT (group_id, feedback_round, guest_id) DO NOTHING
            RETURNING id
            """,
            (
                group_id,
                feedback_round,
                guest_id,
                feedback_text,
                group_id,
                feedback_round,
                guest_id,
            ),
        )
        if await result.fetchone():
            await conn.commit()
            return True

        existing = await conn.execute(
            """
            SELECT 1 FROM chat_feedback_comments
            WHERE group_id = %s AND feedback_round = %s AND guest_id = %s
            """,
            (group_id, feedback_round, guest_id),
        )
        return bool(await existing.fetchone())


async def list_chat_feedback_comments(limit: int = 100) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT feedback_text, created_at
            FROM chat_feedback_comments
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (limit,),
        )
        rows = await result.fetchall()
    return [{"feedback_text": text, "created_at": created_at} for text, created_at in rows]


async def expire_idle_chats() -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            """
            DELETE FROM groups WHERE id IN (
                SELECT id FROM groups WHERE expires_at <= clock_timestamp()
                ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED
            )
            """
        )
        await conn.execute("DELETE FROM chat_feedback_slots WHERE expires_at <= clock_timestamp()")
        await conn.commit()


async def release_expired_chats(cleanup, group_id: int | None = None) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT group_id FROM expired_chat_rooms
            WHERE (%(group_id)s::integer IS NULL OR group_id = %(group_id)s)
            ORDER BY group_id LIMIT 100 FOR UPDATE SKIP LOCKED
            """,
            {"group_id": group_id},
        )
        for (expired_id,) in await result.fetchall():
            await cleanup(expired_id)
            await conn.execute("DELETE FROM expired_chat_rooms WHERE group_id = %s", (expired_id,))
        await conn.commit()


def _row_to_message(row: tuple) -> dict:
    viewed_at = row[4] if len(row) > 4 else None
    delivered_at = row[5] if len(row) > 5 else None
    group_id = row[6]
    created_at = row[3]
    message = {
        "id": row[0],
        "username": row[1],
        "message": row[2],
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "viewed": viewed_at is not None,
        "delivered": delivered_at is not None or viewed_at is not None,
        "group_id": int(group_id) if group_id is not None else None,
    }
    if len(row) > 7 and row[7] is not None:
        message["call_status"] = row[7]
    return message


async def create_user(username: str, password_hash: str, is_admin: bool = False) -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO users (username, password_hash, is_admin)
            VALUES (%s, %s, %s)
            RETURNING id, username, created_at, is_admin
            """,
            (username, password_hash, is_admin),
        )
        row = await result.fetchone()
        await conn.commit()

    return {
        "id": row[0],
        "username": row[1],
        "created_at": row[2].isoformat(),
        "is_admin": row[3],
    }


async def get_user_by_username(username: str) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT id, username, password_hash, created_at, is_admin, email, guest_last_active
            FROM users
            WHERE username = %s
            """,
            (username,),
        )
        row = await result.fetchone()

    if row is None:
        return None

    return {
        "id": row[0],
        "username": row[1],
        "password_hash": row[2],
        "created_at": row[3].isoformat(),
        "is_admin": bool(row[4]),
        "email": row[5] if len(row) > 5 else None,
        "guest_last_active": row[6],
    }


async def create_admin_session(user_id: int, password_hash: str, token_hash: str, csrf: str, ttl: int) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM admin_sessions WHERE user_id = %s AND expires_at <= clock_timestamp()", (user_id,)
        )
        result = await conn.execute(
            """
            INSERT INTO admin_sessions (token_hash, user_id, csrf_token, expires_at)
            SELECT %s, id, %s, clock_timestamp() + %s * INTERVAL '1 second'
            FROM users WHERE id = %s AND is_admin AND password_hash = %s
            FOR SHARE
            """,
            (token_hash, csrf, ttl, user_id, password_hash),
        )
        await conn.commit()
        return result.rowcount == 1


async def get_admin_session(token_hash: str) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT u.id, u.username, u.password_hash, u.guest_last_active, s.csrf_token
            FROM admin_sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > clock_timestamp() AND u.is_admin
              AND (u.guest_last_active IS NULL
                   OR u.guest_last_active > clock_timestamp() - %s * INTERVAL '1 second')
            """,
            (token_hash, GUEST_IDLE_SECONDS),
        )
        row = await result.fetchone()
    if not row:
        return None
    return dict(zip(("id", "username", "password_hash", "guest_last_active", "csrf_token"), row))


async def delete_admin_session(token_hash: str) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM admin_sessions WHERE token_hash = %s", (token_hash,))
        await conn.commit()


async def update_admin_password(user_id: int, previous_hash: str, new_hash: str) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE users SET password_hash = %s
            WHERE id = %s AND is_admin AND guest_last_active IS NULL AND password_hash = %s
            """,
            (new_hash, user_id, previous_hash),
        )
        changed = result.rowcount == 1
        if changed:
            await conn.execute("DELETE FROM admin_sessions WHERE user_id = %s", (user_id,))
        await conn.commit()
    return changed


async def record_terms_acceptance(user_id: int, version: str) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE users
            SET accepted_terms_version = %s, terms_accepted_at = clock_timestamp()
            WHERE id = %s
            """,
            (version, user_id),
        )
        await conn.commit()
    return result.rowcount == 1


async def create_or_get_guest(claim: str, password_hash: str) -> tuple[int, str, str, bool]:
    assert pool is not None
    async with pool.connection() as conn:
        # Serialize retries of the same signup without blocking independent guest signups.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (claim,))
        result = await conn.execute(
            "SELECT id, username, password_hash, is_admin FROM users WHERE guest_claim = %s", (claim,)
        )
        row = await result.fetchone()
        if row is None:
            result = await conn.execute(
                """
                DELETE FROM guest_username_pool
                WHERE username = (
                    SELECT username FROM guest_username_pool WHERE ready
                    ORDER BY username FOR UPDATE SKIP LOCKED LIMIT 1
                )
                RETURNING username
                """
            )
            recycled = await result.fetchone()
            name = recycled[0] if recycled else "guest_" + secrets.token_hex(12)
            result = await conn.execute(
                """
                INSERT INTO users (username, password_hash, guest_last_active, guest_claim)
                VALUES (%s, %s, NOW(), %s)
                RETURNING id, username, password_hash, is_admin
                """,
                (name, password_hash, claim),
            )
            row = await result.fetchone()
        await conn.commit()
    return row


async def guest_seconds_remaining(username: str, user_id: int) -> int:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT CASE WHEN is_admin THEN %s ELSE
                CEIL(EXTRACT(EPOCH FROM (guest_last_active - clock_timestamp())))::int + %s END
            FROM users
            WHERE username = %s AND id = %s AND guest_last_active IS NOT NULL
            """,
            (GUEST_IDLE_SECONDS, GUEST_IDLE_SECONDS, username, user_id),
        )
        row = await result.fetchone()
    return max(0, row[0]) if row else 0


async def touch_guest(username: str, user_id: int) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE users SET guest_last_active = clock_timestamp()
            WHERE username = %s AND id = %s AND guest_last_active IS NOT NULL
              AND (is_admin OR guest_last_active > clock_timestamp() - %s * INTERVAL '1 second')
            RETURNING id
            """,
            (username, user_id, GUEST_IDLE_SECONDS),
        )
        row = await result.fetchone()
        await conn.commit()
    return row is not None


async def expire_guest_accounts() -> int:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT id, username FROM users
            WHERE NOT is_admin AND guest_last_active <= clock_timestamp() - %s * INTERVAL '1 second'
            ORDER BY guest_last_active LIMIT 50 FOR UPDATE SKIP LOCKED
            """,
            (GUEST_IDLE_SECONDS,),
        )
        expired = await result.fetchall()
        for user_id, username in expired:
            await retire_guest(conn, user_id, username)
        await conn.commit()
    return len(expired)


async def retire_guest(conn, user_id: int, username: str) -> None:
    memberships = await conn.execute(
        "SELECT group_id FROM group_members WHERE username = %s", (username,)
    )
    group_ids = [row[0] for row in await memberships.fetchall()]
    await conn.execute(
        """
        DELETE FROM messages WHERE username = %s OR group_id IN (
            SELECT group_id FROM direct_chats WHERE user_low = %s OR user_high = %s
        )
        """,
        (username, username, username),
    )
    await conn.execute(
        "DELETE FROM groups WHERE id IN (SELECT group_id FROM direct_chats WHERE user_low = %s OR user_high = %s)",
        (username, username),
    )
    await conn.execute("DELETE FROM group_members WHERE username = %s", (username,))
    await conn.execute("UPDATE groups SET created_by = 'system' WHERE created_by = %s", (username,))
    await conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
    await conn.execute(
        "INSERT INTO guest_username_pool (username, old_user_id, group_ids) VALUES (%s, %s, %s)",
        (username, user_id, group_ids),
    )


async def release_guest_usernames(cleanup) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT username, old_user_id, group_ids FROM guest_username_pool
            WHERE NOT ready ORDER BY username LIMIT 50 FOR UPDATE SKIP LOCKED
            """
        )
        for username, user_id, group_ids in await result.fetchall():
            await cleanup(username, user_id, group_ids)
            await conn.execute("UPDATE guest_username_pool SET ready = TRUE WHERE username = %s", (username,))
        await conn.commit()


def _public_user(row: tuple) -> dict:
    return {
        "id": row[0],
        "username": row[1],
        "created_at": row[2].isoformat(),
        "is_admin": bool(row[3]),
        "email": (row[4] if len(row) > 4 else None) or "",
    }


async def count_admins() -> int:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = TRUE")
        row = await result.fetchone()
    return int(row[0]) if row else 0


async def update_user_email(username: str, email: str | None) -> dict | None:
    clean = (email or "").strip() or None
    if clean:
        if "@" not in clean or "." not in clean.split("@")[-1] or len(clean) > 120:
            raise ValueError("Enter a valid email address")
    assert pool is not None
    async with pool.connection() as conn:
        if clean:
            taken = await conn.execute(
                """
                SELECT username FROM users
                WHERE lower(email) = lower(%s) AND username <> %s
                LIMIT 1
                """,
                (clean, username),
            )
            if await taken.fetchone():
                raise ValueError("That email is already in use")
        result = await conn.execute(
            """
            UPDATE users SET email = %s WHERE username = %s
            RETURNING username, email, is_admin
            """,
            (clean, username),
        )
        row = await result.fetchone()
        await conn.commit()
    if row is None:
        return None
    return {"username": row[0], "email": row[1], "is_admin": bool(row[2])}


async def community_stats() -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        members = await conn.execute("SELECT COUNT(*) FROM users")
        admins = await conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = TRUE")
        messages = await conn.execute("SELECT COUNT(*) FROM messages")
        member_count = (await members.fetchone())[0]
        admin_count = (await admins.fetchone())[0]
        message_count = (await messages.fetchone())[0]
    return {
        "members": int(member_count),
        "admins": int(admin_count),
        "messages": int(message_count),
    }


async def list_members(limit: int = 200) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT id, username, created_at, is_admin, email
            FROM users
            ORDER BY is_admin DESC, created_at ASC
            LIMIT %s
            """,
            (limit,),
        )
        rows = await result.fetchall()
    return [_public_user(row) for row in rows]


async def set_member_admin(username: str, is_admin: bool) -> dict | None:
    assert pool is not None
    if not is_admin:
        remaining = await count_admins()
        user = await get_user_by_username(username)
        if user and user["is_admin"] and remaining <= 1:
            raise ValueError("Cannot remove the last admin")

    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE users
            SET is_admin = %s
            WHERE username = %s
            RETURNING id, username, created_at, is_admin, email
            """,
            (is_admin, username),
        )
        row = await result.fetchone()
        if row and not is_admin:
            await conn.execute("DELETE FROM admin_sessions WHERE user_id = %s", (row[0],))
        await conn.commit()
    if row is None:
        return None
    return _public_user(row)


async def delete_member(username: str) -> bool:
    assert pool is not None
    user = await get_user_by_username(username)
    if not user:
        return False
    if user["is_admin"] and await count_admins() <= 1:
        raise ValueError("Cannot remove the last admin")

    async with pool.connection() as conn:
        if user["guest_last_active"] is not None:
            result = await conn.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user["id"],))
            if not await result.fetchone():
                return False
            await retire_guest(conn, user["id"], username)
            await conn.commit()
            return True
        await conn.execute("DELETE FROM group_members WHERE username = %s", (username,))
        await conn.execute(
            "DELETE FROM direct_chats WHERE user_low = %s OR user_high = %s",
            (username, username),
        )
        await conn.execute("DELETE FROM users WHERE username = %s", (username,))
        await conn.commit()
    return True


async def delete_message_by_id(message_id: int) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            "DELETE FROM messages WHERE id = %s RETURNING id, group_id",
            (message_id,),
        )
        row = await result.fetchone()
        await conn.commit()
    if row is None:
        return None
    return {"id": row[0], "group_id": row[1]}


_ADMIN_CHAT_COLUMNS = """
    g.id, g.name, g.is_direct, g.is_stranger, g.expires_at,
    CASE WHEN g.is_direct THEN ARRAY(
        SELECT m.username FROM group_members m WHERE m.group_id = g.id ORDER BY m.username
    ) ELSE ARRAY[]::text[] END AS participants
"""


def _admin_chat_row(row: tuple) -> dict:
    return {
        "id": row[0], "name": row[1], "is_direct": row[2], "is_stranger": row[3],
        "expires_at": row[4].isoformat(), "participants": row[5],
    }


async def list_active_chats(limit: int, before_id: int | None) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            SELECT {_ADMIN_CHAT_COLUMNS} FROM groups g
            WHERE g.expires_at > statement_timestamp()
                AND (%(before)s::integer IS NULL OR g.id < %(before)s)
            ORDER BY g.id DESC LIMIT %(limit)s
            """,
            {"before": before_id, "limit": limit},
        )
        return [_admin_chat_row(row) for row in await result.fetchall()]


async def get_active_chat_activity(group_id: int, limit: int, before_id: int | None) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            SELECT {_ADMIN_CHAT_COLUMNS} FROM groups g
            WHERE g.id = %s AND g.expires_at > statement_timestamp()
            """,
            (group_id,),
        )
        room = await result.fetchone()
        if not room:
            return None
        result = await conn.execute(
            """
            SELECT id, username, created_at, call_status,
                CASE WHEN call_id IS NOT NULL AND message IN ('Voice call', 'Video call') THEN message
                     WHEN starts_with(message, %(encrypted_prefix)s) THEN 'Encrypted message'
                     ELSE 'Message hidden' END AS activity
            FROM messages
            WHERE group_id = %(group_id)s AND (%(before)s::bigint IS NULL OR id < %(before)s)
            ORDER BY id DESC LIMIT %(limit)s
            """,
            {"group_id": group_id, "before": before_id, "limit": limit, "encrypted_prefix": ENCRYPTED_MESSAGE_PREFIX},
        )
        return {
            "chat": _admin_chat_row(room),
            "messages": [
                {"id": mid, "username": name, "created_at": at.isoformat(), "call_status": status, "message": label}
                for mid, name, at, status, label in await result.fetchall()
            ],
        }


async def end_direct_chat(group_id: int) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            "DELETE FROM groups WHERE id = %s AND is_direct AND expires_at > clock_timestamp()",
            (group_id,),
        )
        await conn.commit()
        return result.rowcount == 1


async def _bootstrap_admin() -> None:
    admin_username = os.getenv("ADMIN_USERNAME", "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    if not admin_username:
        return

    existing = await get_user_by_username(admin_username)
    if existing:
        if not existing["is_admin"]:
            await set_member_admin(admin_username, True)
        return

    if not admin_password:
        return

    from app.auth import hash_password

    await create_user(admin_username, hash_password(admin_password), is_admin=True)


async def save_message(username: str, message: str, group_id: int) -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO messages (username, message, group_id)
            VALUES (%s, %s, %s)
            RETURNING id, username, message, created_at, viewed_at, delivered_at, group_id
            """,
            (username, message, group_id),
        )
        row = await result.fetchone()
        await conn.commit()

    return _row_to_message(row)


async def save_messages_batch(items: list[tuple[str, str, int]]) -> list[dict]:
    """Insert many messages in one round-trip to reduce Postgres overhead."""
    assert pool is not None
    if not items:
        return []

    placeholders = ", ".join(["(%s, %s, %s)"] * len(items))
    params: list = []
    for username, message, group_id in items:
        params.extend([username, message, group_id])

    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            INSERT INTO messages (username, message, group_id)
            VALUES {placeholders}
            RETURNING id, username, message, created_at, viewed_at, delivered_at, group_id
            """,
            params,
        )
        rows = await result.fetchall()
        await conn.commit()

    return [_row_to_message(row) for row in rows]


async def video_calls_enabled() -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute("SELECT enabled FROM app_settings WHERE name = 'video_calls'")
        row = await result.fetchone()
    return row is None or row[0]


async def set_video_calls_enabled(enabled: bool) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app_settings (name, enabled) VALUES ('video_calls', %s)
            ON CONFLICT (name) DO UPDATE SET enabled = EXCLUDED.enabled
            """,
            (enabled,),
        )
        await conn.commit()


async def start_call_log(group_id: int, call_id: str, caller: str, media: str) -> dict | None:
    assert pool is not None
    label = "Voice call" if media == "audio" else "Video call"
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO messages (group_id, username, message, call_id, call_status)
            VALUES (%s, %s, %s, %s, 'started')
            ON CONFLICT (group_id, call_id) WHERE call_id IS NOT NULL DO NOTHING
            RETURNING id, username, message, created_at, viewed_at, delivered_at, group_id, call_status
            """,
            (group_id, caller, label, call_id),
        )
        row = await result.fetchone()
        await conn.commit()
    return _row_to_message(row) if row else None


async def update_call_log(
    group_id: int, call_id: str, actor: str, status: str, *, is_direct: bool, timed_out: bool
) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE messages
            SET call_status = CASE
                WHEN call_status = 'started' AND %(status)s = 'ended' THEN
                    CASE WHEN %(timed_out)s THEN 'missed' ELSE 'canceled' END
                ELSE %(status)s
            END
            WHERE group_id = %(group_id)s AND call_id = %(call_id)s
              AND (call_status = 'started' OR (call_status = 'answered' AND %(status)s = 'ended'))
              AND (
                  (%(status)s = 'ended' AND (%(is_direct)s OR username = %(actor)s))
                  OR (%(status)s <> 'ended' AND username <> %(actor)s)
              )
            RETURNING id, username, message, created_at, viewed_at, delivered_at, group_id, call_status
            """,
            {
                "group_id": group_id,
                "call_id": call_id,
                "actor": actor,
                "status": status,
                "is_direct": is_direct,
                "timed_out": timed_out,
            },
        )
        row = await result.fetchone()
        await conn.commit()
    return _row_to_message(row) if row else None


async def get_message_by_id(message_id: int) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT id, username, message, created_at, viewed_at, delivered_at, group_id, call_status
            FROM messages
            WHERE id = %s
            """,
            (message_id,),
        )
        row = await result.fetchone()

    if row is None:
        return None

    return _row_to_message(row)


async def update_message(message_id: int, username: str, message: str) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE messages
            SET message = %s
            WHERE id = %s AND username = %s AND call_id IS NULL
              AND EXISTS (SELECT 1 FROM groups WHERE id = messages.group_id AND expires_at > clock_timestamp())
            RETURNING id, username, message, created_at, viewed_at, delivered_at, group_id
            """,
            (message, message_id, username),
        )
        row = await result.fetchone()
        await conn.commit()

    if row is None:
        return None

    return _row_to_message(row)


async def delete_message(message_id: int, username: str) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            DELETE FROM messages
            WHERE id = %s AND username = %s AND call_id IS NULL
            RETURNING id, group_id
            """,
            (message_id, username),
        )
        row = await result.fetchone()
        await conn.commit()

    if row is None:
        return None
    return {"id": row[0], "group_id": row[1]}


async def get_recent_messages(limit: int = 50, group_id: int | None = None) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        if group_id is None:
            result = await conn.execute(
                """
                SELECT id, username, message, created_at, viewed_at, delivered_at, group_id, call_status
                FROM messages
                ORDER BY id DESC
                LIMIT %s
                """,
                (limit,),
            )
        else:
            result = await conn.execute(
                """
                SELECT id, username, message, created_at, viewed_at, delivered_at, group_id, call_status
                FROM messages
                WHERE group_id = %s
                ORDER BY id DESC
                LIMIT %s
                """,
                (group_id, limit),
            )
        rows = await result.fetchall()

    messages = [_row_to_message(row) for row in rows]
    messages.reverse()
    return messages


def _clean_message_ids(ids: list) -> list[int]:
    clean: list[int] = []
    for item in ids[:50]:
        try:
            message_id = int(item)
        except (TypeError, ValueError):
            continue
        if message_id > 0:
            clean.append(message_id)
    return clean


async def mark_messages_viewed(viewer: str, ids: list) -> list[int]:
    """Mark messages as viewed by someone other than the author. Returns newly viewed ids."""
    clean = _clean_message_ids(ids)
    if not clean:
        return []

    placeholders = ", ".join(["%s"] * len(clean))
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            UPDATE messages
            SET viewed_at = NOW(),
                delivered_at = COALESCE(delivered_at, NOW())
            WHERE id IN ({placeholders})
              AND username <> %s
              AND call_id IS NULL
              AND viewed_at IS NULL
            RETURNING id
            """,
            [*clean, viewer],
        )
        rows = await result.fetchall()
        await conn.commit()

    return [row[0] for row in rows]


async def mark_messages_delivered(recipient: str, ids: list) -> list[int]:
    """Mark messages delivered to another member's device. Returns newly delivered ids."""
    clean = _clean_message_ids(ids)
    if not clean:
        return []

    placeholders = ", ".join(["%s"] * len(clean))
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            UPDATE messages
            SET delivered_at = NOW()
            WHERE id IN ({placeholders})
              AND username <> %s
              AND call_id IS NULL
              AND delivered_at IS NULL
            RETURNING id
            """,
            [*clean, recipient],
        )
        rows = await result.fetchall()
        await conn.commit()

    return [row[0] for row in rows]


async def mark_delivered_for_recipient(username: str) -> list[tuple[int, int]]:
    """Mark incoming messages delivered because this user is in the app."""
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            UPDATE messages msg
            SET delivered_at = NOW()
            FROM group_members gm
            WHERE gm.username = %s
              AND msg.group_id = gm.group_id
              AND msg.username <> %s
              AND msg.call_id IS NULL
              AND msg.delivered_at IS NULL
            RETURNING msg.id, msg.group_id
            """,
            (username, username),
        )
        rows = await result.fetchall()
        await conn.commit()
    return [(int(row[0]), int(row[1])) for row in rows]


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _row_to_group(row: tuple) -> dict:
    is_direct = bool(row[7]) if len(row) > 7 else False
    is_member = bool(row[5]) if len(row) > 5 else False
    is_stranger = bool(row[13]) if len(row) > 13 else False
    peer_info = row[8] if len(row) > 8 and row[8] else {}
    peer = peer_info.get("username")
    unread = int(row[9]) if len(row) > 9 and row[9] is not None else 0
    last_at = row[11] if len(row) > 11 else None
    last_message = row[10] if len(row) > 10 else None
    if last_message and last_message.startswith(ENCRYPTED_MESSAGE_PREFIX):
        last_message = "Encrypted message"
    return {
        "id": row[0],
        "name": peer if is_direct and peer else row[1],
        "created_by": row[2],
        "is_default": bool(row[3]),
        "created_at": _iso(row[4]),
        "is_member": is_member,
        "member_count": int(row[6]) if len(row) > 6 else 0,
        "is_direct": is_direct,
        "peer": peer,
        "unread_count": unread,
        "last_message": last_message,
        "last_at": _iso(last_at) if last_at else None,
        "last_sender": row[12] if len(row) > 12 else None,
        "is_stranger": is_stranger,
        "peer_country_code": peer_info.get("country_code") if is_member and is_stranger and is_direct else None,
        "stranger_left": bool(row[14]) if len(row) > 14 else False,
        "feedback_round": row[15] if len(row) > 15 else None,
    }


_GROUP_SELECT = """
            SELECT g.id, g.name, g.created_by, g.is_default, g.created_at,
                   EXISTS(
                       SELECT 1 FROM group_members m
                       WHERE m.group_id = g.id AND m.username = %s
                   ) AS is_member,
                   (SELECT COUNT(*) FROM group_members m WHERE m.group_id = g.id) AS member_count,
                   COALESCE(g.is_direct, FALSE) AS is_direct,
                   (SELECT jsonb_build_object('username', m.username, 'country_code', m.stranger_country_code)
                    FROM group_members m
                    WHERE m.group_id = g.id AND m.username <> %s
                    LIMIT 1) AS peer,
                   COALESCE((
                       SELECT COUNT(*)::int FROM messages msg
                       WHERE msg.group_id = g.id
                         AND msg.username <> %s
                         AND msg.created_at > COALESCE(
                             (SELECT m.last_read_at FROM group_members m
                              WHERE m.group_id = g.id AND m.username = %s),
                             '-infinity'::timestamptz
                         )
                   ), 0) AS unread_count,
                   (SELECT msg.message FROM messages msg
                    WHERE msg.group_id = g.id
                    ORDER BY msg.created_at DESC LIMIT 1) AS last_message,
                   (SELECT msg.created_at FROM messages msg
                    WHERE msg.group_id = g.id
                    ORDER BY msg.created_at DESC LIMIT 1) AS last_at,
                   (SELECT msg.username FROM messages msg
                    WHERE msg.group_id = g.id
                    ORDER BY msg.created_at DESC LIMIT 1) AS last_sender,
                   g.is_stranger, g.stranger_left, g.feedback_round
            FROM groups g
            """


async def add_group_member(group_id: int, username: str) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO group_members (group_id, username)
            VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            RETURNING username
            """,
            (group_id, username),
        )
        row = await result.fetchone()
        await conn.commit()
    return row is not None


async def is_group_member(group_id: int, username: str) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT 1 FROM group_members JOIN groups ON groups.id = group_members.group_id
            WHERE group_id = %s AND username = %s AND expires_at > clock_timestamp()
            """,
            (group_id, username),
        )
        row = await result.fetchone()
    return row is not None


async def get_group(group_id: int, username: str | None = None) -> dict | None:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            _GROUP_SELECT + " WHERE g.id = %s AND g.expires_at > clock_timestamp()",
            (username or "", username or "", username or "", username or "", group_id),
        )
        row = await result.fetchone()
    if row is None:
        return None
    return _row_to_group(row)


async def list_groups(username: str) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            _GROUP_SELECT
            + """
            WHERE COALESCE(g.is_direct, FALSE) = FALSE
              AND g.expires_at > clock_timestamp()
              AND (NOT g.is_default OR EXISTS (
                  SELECT 1 FROM group_members m WHERE m.group_id = g.id AND m.username = %s
              ))
            ORDER BY g.created_at DESC
            """,
            (username, username, username, username, username),
        )
        rows = await result.fetchall()
    return [_row_to_group(row) for row in rows]


async def list_group_memberships() -> list[tuple[int, str]]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute("SELECT group_id, username FROM group_members")
        rows = await result.fetchall()
    return [(int(row[0]), row[1]) for row in rows]


async def list_group_usernames(group_id: int) -> list[str]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            "SELECT username FROM group_members WHERE group_id = %s",
            (group_id,),
        )
        rows = await result.fetchall()
    return [row[0] for row in rows]


async def register_encryption_device(username: str, device_id: str, encryption_key: str, signing_key: str) -> bool:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO encryption_devices (username, device_id, encryption_key, signing_key)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (username, device_id) DO NOTHING
            """,
            (username, device_id, encryption_key, signing_key),
        )
        result = await conn.execute(
            "SELECT encryption_key, signing_key FROM encryption_devices WHERE username = %s AND device_id = %s",
            (username, device_id),
        )
        row = await result.fetchone()
        await conn.commit()
    return row == (encryption_key, signing_key)


async def list_encryption_devices(group_id: int) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT gm.username, d.device_id, d.encryption_key, d.signing_key
            FROM group_members gm LEFT JOIN encryption_devices d USING (username)
            WHERE gm.group_id = %s
            ORDER BY gm.username, d.device_id
            """,
            (group_id,),
        )
        return [
            {"username": username, "device_id": device_id, "encryption_key": encryption_key, "signing_key": signing_key}
            for username, device_id, encryption_key, signing_key in await result.fetchall()
        ]


async def create_group(name: str, created_by: str) -> dict:
    assert pool is not None
    trimmed = name.strip()
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            INSERT INTO groups (name, created_by, is_default)
            VALUES (%s, %s, FALSE)
            RETURNING id, name, created_by, is_default, created_at
            """,
            (trimmed, created_by),
        )
        row = await result.fetchone()
        group_id = int(row[0])
        await conn.execute(
            """
            INSERT INTO group_members (group_id, username)
            VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            """,
            (group_id, created_by),
        )
        await conn.commit()
    group = await get_group(group_id, created_by)
    assert group is not None
    return group


async def list_people(username: str, limit: int = 200) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            """
            SELECT username
            FROM users
            WHERE username <> %s AND NOT is_admin
            ORDER BY username ASC
            LIMIT %s
            """,
            (username, limit),
        )
        rows = await result.fetchall()
    return [{"username": row[0]} for row in rows]


_DIRECT_CHAT_HAS_ADMIN = """
    EXISTS (
        SELECT 1 FROM group_members member
        JOIN users u ON u.username = member.username
        WHERE member.group_id = g.id AND u.is_admin
    )
"""


async def list_direct_chats(username: str) -> list[dict]:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            _GROUP_SELECT
            + f"""
            JOIN group_members mine
              ON mine.group_id = g.id AND mine.username = %s
            WHERE COALESCE(g.is_direct, FALSE) = TRUE
              AND g.expires_at > clock_timestamp()
              AND NOT {_DIRECT_CHAT_HAS_ADMIN}
            ORDER BY last_at DESC NULLS LAST, g.created_at DESC
            """,
            (username, username, username, username, username),
        )
        rows = await result.fetchall()
    return [_row_to_group(row) for row in rows]


async def direct_chat_id(conn, me: str, other: str) -> int:
    low, high = sorted([me, other])
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (f"{low}:{high}",))
    result = await conn.execute(
        """
        SELECT g.id, g.expires_at > clock_timestamp()
        FROM direct_chats d JOIN groups g ON g.id = d.group_id
        WHERE d.user_low = %s AND d.user_high = %s
        FOR UPDATE OF g
        """,
        (low, high),
    )
    row = await result.fetchone()
    if row:
        group_id, active = row
        if active:
            return group_id
        await conn.execute("DELETE FROM groups WHERE id = %s", (group_id,))

    result = await conn.execute(
        "INSERT INTO groups (name, created_by, is_direct) VALUES ('Direct', %s, TRUE) RETURNING id", (me,)
    )
    group_id = (await result.fetchone())[0]
    await conn.execute(
        "INSERT INTO group_members (group_id, username) VALUES (%s, %s), (%s, %s)",
        (group_id, me, group_id, other),
    )
    await conn.execute(
        "INSERT INTO direct_chats (user_low, user_high, group_id) VALUES (%s, %s, %s)", (low, high, group_id)
    )
    return group_id


async def get_or_create_direct_chat(me: str, other: str) -> dict:
    other_name = other.strip()
    if not other_name or other_name == me:
        raise ValueError("Choose another member to message")
    assert pool is not None
    async with pool.connection() as conn:
        participants = await conn.execute(
            """
            SELECT username FROM users
            WHERE username IN (%s, %s) AND NOT is_admin
            ORDER BY username FOR SHARE
            """,
            (me, other_name),
        )
        if len(await participants.fetchall()) != 2:
            raise ValueError("User not found")
        group_id = await direct_chat_id(conn, me, other_name)
        await conn.commit()
    group = await get_group(group_id, me)
    if group is None:
        raise ValueError("This chat has expired. Open a new conversation.")
    return group


async def search_stranger(
    user_id: int, username: str, search_id, start: bool, previous_group_id: int | None, *, country_code: str | None = None
) -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        account = await conn.execute(
            """
            SELECT id FROM users u WHERE id = %s AND username = %s AND NOT u.is_admin
                AND guest_last_active > clock_timestamp() - %s * INTERVAL '1 second'
                AND EXISTS (SELECT 1 FROM encryption_devices d WHERE d.username = u.username)
            FOR KEY SHARE
            """,
            (user_id, username, GUEST_IDLE_SECONDS),
        )
        if not await account.fetchone():
            return {"status": "unavailable"}

        left_chat = None
        if start:
            started = await conn.execute(
                """
                INSERT INTO stranger_queue (user_id, search_id, previous_user_id, search_until, country_code)
                VALUES (%s, %s, (
                    SELECT peer.id FROM direct_chats d JOIN users peer ON peer.username =
                        CASE WHEN d.user_low = %s THEN d.user_high ELSE d.user_low END
                    WHERE d.group_id = %s AND %s IN (d.user_low, d.user_high)
                ), clock_timestamp() + INTERVAL '5 minutes', %s)
                ON CONFLICT (user_id) DO UPDATE
                    SET search_id = EXCLUDED.search_id, previous_user_id = EXCLUDED.previous_user_id,
                        matched_room = NULL, touched_at = clock_timestamp(), search_until = EXCLUDED.search_until,
                        country_code = EXCLUDED.country_code
                WHERE stranger_queue.search_id <> EXCLUDED.search_id
                RETURNING user_id
                """,
                (user_id, search_id, username, previous_group_id, username, country_code),
            )
            if await started.fetchone() and previous_group_id is not None:
                left = await conn.execute(
                    """
                    UPDATE groups g SET stranger_left = TRUE
                    WHERE g.id = %s AND g.is_stranger AND NOT g.stranger_left
                      AND g.expires_at > clock_timestamp()
                      AND EXISTS (
                          SELECT 1 FROM group_members m
                          WHERE m.group_id = g.id AND m.username = %s
                      )
                    RETURNING g.id, g.feedback_round
                    """,
                    (previous_group_id, username),
                )
                left_row = await left.fetchone()
                if left_row:
                    left_chat = {"group_id": left_row[0], "feedback_round": left_row[1]}
        result = await conn.execute(
            """
            UPDATE stranger_queue SET touched_at = clock_timestamp()
            WHERE user_id = %s AND search_id = %s
            RETURNING matched_room, search_until > clock_timestamp()
            """,
            (user_id, search_id),
        )
        row = await result.fetchone()
        if not row:
            return {"status": "inactive"}
        matched_room, still_searching = row
        if matched_room is not None:
            await conn.commit()
            return {"status": "matched", "group_id": matched_room, "left_chat": left_chat}
        if not still_searching:
            # The poll holds the queue row lock. Once removed, this search cannot match later.
            await conn.execute(
                "DELETE FROM stranger_queue WHERE user_id = %s AND search_id = %s", (user_id, search_id)
            )
            await conn.commit()
            return {"status": "expired"}

        # Sample the searches closest to expiring without sorting the entire queue randomly.
        result = await conn.execute(
            """
            WITH candidates AS MATERIALIZED (
                SELECT q.user_id, q.search_id, q.previous_user_id
                FROM stranger_queue q JOIN users u ON u.id = q.user_id
                WHERE q.matched_room IS NULL AND q.search_until > statement_timestamp()
                  AND q.touched_at > statement_timestamp() - INTERVAL '15 seconds'
                  AND NOT u.is_admin
                  AND u.guest_last_active > statement_timestamp() - %s * INTERVAL '1 second'
                ORDER BY q.search_until, q.user_id
                LIMIT 32
            )
            SELECT a.user_id, ua.username, qa.country_code, b.user_id, ub.username, qb.country_code
            FROM candidates a JOIN candidates b ON a.user_id < b.user_id
                AND a.previous_user_id IS DISTINCT FROM b.user_id
                AND b.previous_user_id IS DISTINCT FROM a.user_id
            JOIN stranger_queue qa ON qa.user_id = a.user_id AND qa.search_id = a.search_id
            JOIN stranger_queue qb ON qb.user_id = b.user_id AND qb.search_id = b.search_id
            JOIN users ua ON ua.id = a.user_id
            JOIN users ub ON ub.id = b.user_id
            WHERE qa.matched_room IS NULL AND qb.matched_room IS NULL
              AND qa.search_until > clock_timestamp() AND qb.search_until > clock_timestamp()
              AND qa.touched_at > clock_timestamp() - INTERVAL '15 seconds'
              AND qb.touched_at > clock_timestamp() - INTERVAL '15 seconds'
              AND NOT ua.is_admin AND NOT ub.is_admin
            ORDER BY random() LIMIT 1
            FOR UPDATE OF qa, qb SKIP LOCKED FOR SHARE OF ua, ub SKIP LOCKED
            """,
            (GUEST_IDLE_SECONDS,),
        )
        pair = await result.fetchone()
        if not pair:
            await conn.commit()
            return {"status": "waiting", "left_chat": left_chat}

        first_id, first_name, first_country, second_id, second_name, second_country = pair
        group_id = await direct_chat_id(conn, first_name, second_name)
        await conn.execute(
            """
            UPDATE groups SET is_stranger = TRUE, stranger_left = FALSE,
                              feedback_round = feedback_round + 1,
                              expires_at = clock_timestamp() + INTERVAL '10 minutes'
            WHERE id = %s
            """,
            (group_id,),
        )
        await conn.execute(
            """
            UPDATE group_members SET stranger_country_code = CASE WHEN username = %s THEN %s ELSE %s END
            WHERE group_id = %s AND username IN (%s, %s)
            """,
            (first_name, first_country, second_country, group_id, first_name, second_name),
        )
        await conn.execute(
            """
            UPDATE stranger_queue SET matched_room = %s, touched_at = clock_timestamp(), country_code = NULL
            WHERE user_id IN (%s, %s)
            """,
            (group_id, first_id, second_id),
        )
        await conn.commit()
    if user_id in (first_id, second_id):
        return {"status": "matched", "group_id": group_id, "left_chat": left_chat}
    return {"status": "waiting", "left_chat": left_chat}


async def cancel_stranger_search(user_id: int, search_id) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM stranger_queue WHERE user_id = %s AND search_id = %s",
            (user_id, search_id),
        )
        await conn.commit()


async def mark_group_read(group_id: int, username: str) -> None:
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(
            """
            UPDATE group_members
            SET last_read_at = NOW()
            WHERE group_id = %s AND username = %s
            """,
            (group_id, username),
        )
        await conn.commit()


async def unread_inbox(username: str) -> dict:
    assert pool is not None
    async with pool.connection() as conn:
        result = await conn.execute(
            f"""
            SELECT
              COALESCE(SUM(CASE WHEN NOT counts.is_direct THEN counts.unread ELSE 0 END), 0)::int,
              COALESCE(SUM(CASE WHEN counts.is_direct THEN counts.unread ELSE 0 END), 0)::int
            FROM (
              SELECT COALESCE(g.is_direct, FALSE) AS is_direct,
                     (
                       SELECT COUNT(*)::int FROM messages msg
                       WHERE msg.group_id = g.id
                         AND msg.username <> %s
                         AND msg.created_at > COALESCE(mine.last_read_at, '-infinity'::timestamptz)
                     ) AS unread
              FROM group_members mine
              JOIN groups g ON g.id = mine.group_id
              WHERE mine.username = %s
                AND (NOT COALESCE(g.is_direct, FALSE) OR NOT {_DIRECT_CHAT_HAS_ADMIN})
            ) counts
            """,
            (username, username),
        )
        row = await result.fetchone()
    return {
        "groups": int(row[0] or 0) if row else 0,
        "directs": int(row[1] or 0) if row else 0,
    }


async def postgres_status() -> dict:
    try:
        assert pool is not None
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        stats = pool.get_stats()
        return {
            "connected": True,
            "user": POSTGRES_USER,
            "database": POSTGRES_DB,
            "pool_size": stats.get("pool_size"),
            "pool_available": stats.get("pool_available"),
            "pool_max": POSTGRES_POOL_MAX,
        }
    except Exception as exc:
        message = sanitize_postgres_error(str(exc))
        return {
            "connected": False,
            "user": POSTGRES_USER,
            "database": POSTGRES_DB,
            "error": message,
        }
