"""
Database Module for Dorm Inspector Bot (Multi-Tenant Platform)
Supports both universal multi-dorm management and backward-compatible single dorm access.
Async SQLite storage using python's sqlite3 engine with thread pooling.
Provides 100% persistence across restarts, ACID transactions, and idempotency.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

import config

logger = logging.getLogger(__name__)

DB_PATH = config.DB_PATH

_pg_pool: Optional[Any] = None
_pg_checked: bool = False
_pg_init_lock = threading.Lock()
_init_db_lock = threading.Lock()
_polling_lock_id = 7731001234567890123
_dorm_change_listeners_lock = threading.Lock()
_dorm_change_listeners: Set[Callable[[int], None]] = set()

def register_dorm_change_listener(listener: Callable[[int], None]) -> None:
    """Register a synchronous callback invoked when a dorm's duty/financial state changes."""
    with _dorm_change_listeners_lock:
        _dorm_change_listeners.add(listener)

def unregister_dorm_change_listener(listener: Callable[[int], None]) -> None:
    """Unregister a previously registered dorm change callback."""
    with _dorm_change_listeners_lock:
        _dorm_change_listeners.discard(listener)

def notify_dorm_change(dorm_id: Optional[int]) -> None:
    """Notify all listeners that the specified dorm's state changed."""
    resolved_id = _resolve_dorm_id(dorm_id)
    with _dorm_change_listeners_lock:
        listeners = list(_dorm_change_listeners)
    for listener in listeners:
        try:
            listener(resolved_id)
        except Exception as exc:
            logger.debug("Dorm change listener error: %s", exc)

def is_postgres() -> bool:
    """Return True if PostgreSQL is configured and reachable."""
    global _pg_pool, _pg_checked
    # Always use isolated SQLite when unit tests redirect db.DB_PATH
    if DB_PATH != config.DB_PATH:
        return False
    if _pg_checked:
        return _pg_pool is not None
    with _pg_init_lock:
        if _pg_checked:
            return _pg_pool is not None
        db_url = getattr(config, "DATABASE_URL", "") or os.getenv("DATABASE_URL", "").strip().strip('"').strip("'")
        if not db_url or not (db_url.startswith("postgres://") or db_url.startswith("postgresql://")):
            _pg_checked = True
            _pg_pool = None
            return False
        try:
            import psycopg2
            from psycopg2 import pool
            probe = psycopg2.connect(
                db_url,
                connect_timeout=3,
                keepalives=1,
                keepalives_idle=20,
                keepalives_interval=5,
                keepalives_count=3,
            )
            probe.close()
            _pg_pool = pool.ThreadedConnectionPool(
                minconn=1,
                maxconn=8,
                dsn=db_url,
                keepalives=1,
                keepalives_idle=20,
                keepalives_interval=5,
                keepalives_count=3,
            )
            _pg_checked = True
            host_disp = db_url.split("@")[-1] if "@" in db_url else "configured host"
            logger.info("Database engine: PostgreSQL connected (%s)", host_disp)
            return True
        except Exception as e:
            host_disp = db_url.split("@")[-1] if "@" in db_url else "configured host"
            _pg_pool = None
            raise RuntimeError(f"PostgreSQL is unreachable at {host_disp}: {e}") from e

def acquire_polling_lock():
    """Wait for exclusive PostgreSQL ownership before starting Telegram polling."""
    db_url = getattr(config, "DATABASE_URL", "") or os.getenv("DATABASE_URL", "").strip().strip('"').strip("'")
    if not db_url:
        raise RuntimeError("DATABASE_URL is required for the Telegram polling lock.")

    import psycopg2

    lock_conn = psycopg2.connect(
        db_url,
        connect_timeout=5,
        keepalives=1,
        keepalives_idle=20,
        keepalives_interval=5,
        keepalives_count=3,
        application_name="dorm-inspector-bot-polling-lock",
    )
    try:
        lock_conn.autocommit = True
        with lock_conn.cursor() as cursor:
            logger.info("Waiting for exclusive Telegram polling ownership.")
            cursor.execute("SELECT pg_advisory_lock(%s)", (_polling_lock_id,))
        logger.info("Exclusive Telegram polling ownership acquired.")
        return lock_conn
    except Exception:
        lock_conn.close()
        raise

def release_polling_lock(lock_conn: Any) -> None:
    """Release PostgreSQL polling ownership by closing its dedicated connection."""
    lock_conn.close()
    logger.info("Exclusive Telegram polling ownership released.")

def _sqlite_to_pg_query(query: str, escape_percent: bool = False) -> str:
    """Translate SQLite SQL syntax to PostgreSQL compatible SQL."""
    parts = []
    in_quote = False
    for char in query:
        if char == "'":
            in_quote = not in_quote
            parts.append(char)
        elif char == "?" and not in_quote:
            parts.append("%s")
        elif char == "%" and escape_percent:
            parts.append("%%")
        else:
            parts.append(char)
    sql = "".join(parts)
    sql = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bBIGINT\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bTIMESTAMP\b", "TIMESTAMPTZ", sql, flags=re.IGNORECASE)
    return sql

def _normalize_pg_row(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out: Dict[str, Any] = {}
    for k, v in dict(row).items():
        if isinstance(v, (datetime, date)):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out

class _PgCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor
        self.lastrowid = None

    def execute(self, query: str, params: Optional[Union[tuple, list]] = None):
        q_strip = query.strip()
        if q_strip.upper().startswith("PRAGMA"):
            if "table_info" in q_strip.lower():
                m = re.search(r"table_info\s*\(\s*['\"]?(\w+)['\"]?\s*\)", q_strip, re.IGNORECASE)
                if m:
                    tbl = m.group(1).lower()
                    self._cursor.execute(
                        "SELECT column_name AS name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = %s;",
                        (tbl,),
                    )
            return self

        has_params = params is not None
        sql = _sqlite_to_pg_query(query, escape_percent=has_params)

        if "INSERT INTO swap_requests" in sql and "RETURNING" not in sql.upper():
            sql = sql.rstrip("; \t\n") + " RETURNING id;"

        if has_params:
            self._cursor.execute(sql, tuple(params))
        else:
            self._cursor.execute(sql)

        if "RETURNING id" in sql:
            try:
                row = self._cursor.fetchone()
                if row is not None:
                    self.lastrowid = row.get("id") if isinstance(row, dict) else row[0]
            except Exception:
                pass
        return self

    def fetchone(self):
        return _normalize_pg_row(self._cursor.fetchone())

    def fetchall(self):
        return [_normalize_pg_row(r) for r in self._cursor.fetchall()]

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __iter__(self):
        for row in self._cursor:
            yield _normalize_pg_row(row)

class _PgConnectionWrapper:
    def __init__(self, raw_conn):
        self.raw_conn = raw_conn

    def cursor(self):
        from psycopg2.extras import RealDictCursor
        return _PgCursorWrapper(self.raw_conn.cursor(cursor_factory=RealDictCursor))

    def execute(self, query: str, params: Optional[Union[tuple, list]] = None):
        cur = self.cursor()
        return cur.execute(query, params)

    def commit(self):
        self.raw_conn.commit()

    def rollback(self):
        self.raw_conn.rollback()

class _PgConnectionContext:
    def __init__(self, pg_pool):
        self.pool = pg_pool
        self.raw_conn = None

    def __enter__(self):
        conn = self.pool.getconn()
        try:
            if getattr(conn, "closed", 0) != 0:
                raise RuntimeError("Closed connection")
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
        except Exception:
            try:
                self.pool.putconn(conn, close=True)
            except Exception:
                pass
            conn = self.pool.getconn()
        self.raw_conn = conn
        return _PgConnectionWrapper(self.raw_conn)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.raw_conn is not None:
            discard = False
            try:
                if exc_type is not None:
                    self.raw_conn.rollback()
                else:
                    self.raw_conn.commit()
            except Exception:
                discard = True
            finally:
                try:
                    self.pool.putconn(self.raw_conn, close=discard)
                except Exception:
                    pass

class _DBConnectionContext:
    def __init__(self, db_path: Optional[Path] = None):
        target_path = db_path if db_path is not None else DB_PATH
        self.conn = sqlite3.connect(str(target_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")

    def __enter__(self) -> sqlite3.Connection:
        self.conn.__enter__()
        return self.conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            self.conn.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.conn.close()

def _get_connection(db_path: Optional[Path] = None):
    """Create a managed PostgreSQL (if configured) or SQLite connection context."""
    if db_path is not None:
        return _DBConnectionContext(db_path)
    if is_postgres() and _pg_pool is not None:
        return _PgConnectionContext(_pg_pool)
    return _DBConnectionContext(db_path)

# ---------------------------------------------------------------------------
# Cryptographically Secure Dorm Code Utilities
# ---------------------------------------------------------------------------
DORM_CODE_CHARSET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
DORM_CODE_IDENTITY_SQL = (
    "REPLACE(REPLACE(REPLACE(REPLACE(UPPER(dorm_code), 'DORM-', ''), "
    "'DORM', ''), '-', ''), ' ', '')"
)

def _dorm_code_identity(code: Optional[str]) -> str:
    """Return the identity used by both exact and prefix-insensitive code lookup."""
    return (code or "").strip().upper().replace("DORM-", "").replace("DORM", "").replace("-", "").replace(" ", "")

def is_weak_dorm_code(code: Optional[str]) -> bool:
    """Check if a dorm code is missing, sequential, or easily guessable."""
    if not code:
        return True
    clean = str(code).strip().upper()
    if clean in ("DORM-101", "101", "DORM-0001", "0001", "DORM-102", "102"):
        return True
    # If it's just DORM- followed by simple digits (e.g. DORM-101, DORM-4077)
    if clean.startswith("DORM-") and clean[5:].isdigit():
        return True
    if clean.isdigit():
        return True
    # If total length is too short (< 8 chars)
    if len(clean) < 8:
        return True
    return False

def generate_secure_dorm_code(prefix: str = "DORM") -> str:
    """Generate a high-entropy, human-readable cryptographically secure dorm code (e.g. DORM-7K9P-4X2M)."""
    import secrets
    part1 = "".join(secrets.choice(DORM_CODE_CHARSET) for _ in range(4))
    part2 = "".join(secrets.choice(DORM_CODE_CHARSET) for _ in range(4))
    return f"{prefix}-{part1}-{part2}"

def _generate_unique_dorm_code_sync(cursor, dorm_id: Optional[int] = None) -> str:
    """Generate a collision-free, cryptographically unguessable dorm code."""
    while True:
        code = generate_secure_dorm_code("DORM")
        cursor.execute(f"SELECT 1 FROM dorms WHERE {DORM_CODE_IDENTITY_SQL} = ?", (_dorm_code_identity(code),))
        if not cursor.fetchone():
            return code

# ---------------------------------------------------------------------------
# Database Schema Initialization & Auto-Migration
# ---------------------------------------------------------------------------
def _init_db_sync(db_path: Optional[Path] = None) -> None:
    """Synchronous schema initialization with automatic column migrations."""
    with _init_db_lock:
        _init_db_sync_locked(db_path)

def _init_db_sync_locked(db_path: Optional[Path] = None) -> None:
    target_path = db_path if db_path is not None else DB_PATH
    with _get_connection(db_path) as conn:
        cursor = conn.cursor()

        # 1. Dorms Table (Each Telegram Group / Topic is a Dorm)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS dorms (
                dorm_id BIGINT PRIMARY KEY,
                topic_id BIGINT,
                admin_id BIGINT NOT NULL,
                dorm_name TEXT NOT NULL,
                fine_amount INTEGER DEFAULT 100,
                start_date TEXT NOT NULL,
                status TEXT DEFAULT 'active',
                ai_api_key TEXT,
                dorm_code TEXT,
                cleaners_per_week INTEGER DEFAULT 2,
                cycle_interval_weeks INTEGER DEFAULT 1,
                expected_members INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 2. Users Table (Tracks global chat_id from /start for private DMs)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                name TEXT NOT NULL,
                chat_id BIGINT,
                username TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 3. Dorm Members Table (Scoping members to specific dorms)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS dorm_members (
                dorm_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                name TEXT NOT NULL,
                chat_id BIGINT,
                username TEXT,
                is_admin INTEGER DEFAULT 0,
                pair_number INTEGER,
                tsidat_balance INTEGER DEFAULT 0,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (dorm_id, user_id)
            );
        """)

        # 4. Dorm Pairs Table (Configured cleaning pairs per dorm)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS dorm_pairs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dorm_id BIGINT NOT NULL,
                pair_number INTEGER NOT NULL,
                cleaner1_id BIGINT NOT NULL,
                cleaner2_id BIGINT NOT NULL,
                cleaner3_id BIGINT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(dorm_id, pair_number)
            );
        """)

        # 5. Weeks Table (Multi-tenant weekly records)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS weeks (
                week_start TEXT NOT NULL,
                dorm_id BIGINT DEFAULT 0,
                week_number INTEGER NOT NULL,
                cleaner1_id BIGINT NOT NULL,
                cleaner2_id BIGINT NOT NULL,
                cleaner3_id BIGINT DEFAULT 0,
                approver_id BIGINT NOT NULL,
                announced INTEGER DEFAULT 0,
                announced_at TIMESTAMP,
                announcement_claimed_at TIMESTAMP,
                reminder_sent INTEGER DEFAULT 0,
                reminder_sent_at TIMESTAMP,
                done_reported INTEGER DEFAULT 0,
                done_reported_at TIMESTAMP,
                photo_file_id TEXT,
                photo_submitted_at TIMESTAMP,
                photo_submitted_by BIGINT,
                photo_status TEXT DEFAULT 'none',
                rating INTEGER DEFAULT 5,
                review_text TEXT,
                early_bonus INTEGER DEFAULT 0,
                check_sent INTEGER DEFAULT 0,
                cleaner1_response TEXT,
                cleaner2_response TEXT,
                cleaner3_response TEXT,
                cleaners_answered_at TIMESTAMP,
                approver_final_decision TEXT,
                approver_decided_at TIMESTAMP,
                final_status TEXT DEFAULT 'pending',
                timeout_deadline TIMESTAMP,
                timeout_processed INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (dorm_id, week_start)
            );
        """)

        # Migration check: Ensure dorm_id, rating, review_text, cleaner3_id exist on weeks table
        cursor.execute("PRAGMA table_info(weeks);")
        week_cols = [r["name"] for r in cursor.fetchall()]
        if "dorm_id" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN dorm_id BIGINT DEFAULT 0;")
        if "rating" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN rating INTEGER DEFAULT 5;")
        if "review_text" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN review_text TEXT;")
        if "cleaner3_id" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN cleaner3_id BIGINT DEFAULT 0;")
        if "cleaner3_response" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN cleaner3_response TEXT;")
        if "announcement_claimed_at" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN announcement_claimed_at TIMESTAMP;")
        if "done_reported_at" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN done_reported_at TIMESTAMP;")
        if "early_bonus" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN early_bonus INTEGER DEFAULT 0;")
        if "reminder_sent_at" not in week_cols:
            cursor.execute("ALTER TABLE weeks ADD COLUMN reminder_sent_at TIMESTAMP;")

        # Migration check: Ensure cleaner3_id exists on dorm_pairs table
        cursor.execute("PRAGMA table_info(dorm_pairs);")
        dp_cols = [r["name"] for r in cursor.fetchall()]
        if "cleaner3_id" not in dp_cols:
            cursor.execute("ALTER TABLE dorm_pairs ADD COLUMN cleaner3_id BIGINT DEFAULT 0;")

        # Migration check: Ensure tsidat_balance exists on dorm_members table
        cursor.execute("PRAGMA table_info(dorm_members);")
        dm_cols = [r["name"] for r in cursor.fetchall()]
        if "tsidat_balance" not in dm_cols:
            cursor.execute("ALTER TABLE dorm_members ADD COLUMN tsidat_balance INTEGER DEFAULT 0;")

        # Migration check: Ensure ai_api_key, dorm_code, cleaners_per_week exist on dorms table
        cursor.execute("PRAGMA table_info(dorms);")
        dorm_cols = [r["name"] for r in cursor.fetchall()]
        if "ai_api_key" not in dorm_cols:
            cursor.execute("ALTER TABLE dorms ADD COLUMN ai_api_key TEXT;")
        if "dorm_code" not in dorm_cols:
            cursor.execute("ALTER TABLE dorms ADD COLUMN dorm_code TEXT;")
        if "cleaners_per_week" not in dorm_cols:
            cursor.execute("ALTER TABLE dorms ADD COLUMN cleaners_per_week INTEGER DEFAULT 2;")
        if "cycle_interval_weeks" not in dorm_cols:
            cursor.execute("ALTER TABLE dorms ADD COLUMN cycle_interval_weeks INTEGER DEFAULT 1;")
        if "expected_members" not in dorm_cols:
            cursor.execute("ALTER TABLE dorms ADD COLUMN expected_members INTEGER;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dorms_dorm_code ON dorms(dorm_code);")

        # Assign unique cryptographically secure codes, including to legacy duplicates.
        cursor.execute("SELECT dorm_id, dorm_code FROM dorms;")
        existing_dorms = cursor.fetchall()
        seen_code_identities = set()
        for r in existing_dorms:
            d_id = r["dorm_id"]
            cur_code = r["dorm_code"]
            code_identity = _dorm_code_identity(cur_code)
            if is_weak_dorm_code(cur_code) or code_identity in seen_code_identities:
                new_code = _generate_unique_dorm_code_sync(cursor, d_id)
                cursor.execute("UPDATE dorms SET dorm_code = ? WHERE dorm_id = ?", (new_code, d_id))
                code_identity = _dorm_code_identity(new_code)
            seen_code_identities.add(code_identity)

        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_dorms_unique_code_identity "
            f"ON dorms({DORM_CODE_IDENTITY_SQL});"
        )

        # 6. Fines Ledger Table (Multi-tenant fines ledger)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS fines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dorm_id BIGINT DEFAULT 0,
                week_start TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                user_name TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'unpaid',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at TIMESTAMP,
                marked_paid_by BIGINT,
                UNIQUE(dorm_id, week_start, user_id)
            );
        """)

        # Migration check: Ensure dorm_id exists on legacy fines table
        cursor.execute("PRAGMA table_info(fines);")
        fine_cols = [r["name"] for r in cursor.fetchall()]
        if "dorm_id" not in fine_cols:
            cursor.execute("ALTER TABLE fines ADD COLUMN dorm_id BIGINT DEFAULT 0;")

        # 7. System Settings Key-Value Store
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 8. Peer Swap Requests Table (One-week temporary duty swaps)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS swap_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dorm_id BIGINT NOT NULL,
                week_start TEXT NOT NULL,
                requester_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 9. AI Chat History Table (Conversational memory across group and private chats)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dorm_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                user_name TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ai_history_chat ON ai_chat_history(chat_id, id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ai_history_dorm ON ai_chat_history(dorm_id, id);")

        # Repair any previously poisoned non-private (<= 0) chat_id entries written from group messages
        cursor.execute("UPDATE users SET chat_id = NULL WHERE chat_id <= 0;")
        cursor.execute("UPDATE dorm_members SET chat_id = NULL WHERE chat_id <= 0;")

        # Ensure legacy/relocated Dorm Cleaning Schedule row is anchored to canonical supergroup -1002378440774
        cursor.execute("SELECT dorm_id, status, ai_api_key FROM dorms WHERE dorm_id = -1002378440774")
        canon_row = cursor.fetchone()
        canon_is_empty_stub = False
        if canon_row:
            cursor.execute("SELECT COUNT(*) AS cnt FROM dorm_members WHERE dorm_id = -1002378440774")
            canon_members = int(cursor.fetchone()["cnt"] or 0)
            cursor.execute("SELECT 1 FROM weeks WHERE dorm_id = -1002378440774 LIMIT 1")
            canon_has_weeks = bool(cursor.fetchone())
            cursor.execute("SELECT 1 FROM fines WHERE dorm_id = -1002378440774 LIMIT 1")
            canon_has_fines = bool(cursor.fetchone())
            canon_has_ai = bool((canon_row["ai_api_key"] or "").strip())
            if canon_row["status"] != "active" and not canon_has_weeks and not canon_has_fines:
                canon_is_empty_stub = True
            elif canon_members <= 1 and not canon_has_weeks and not canon_has_fines and not canon_has_ai:
                canon_is_empty_stub = True

        if not canon_row or canon_is_empty_stub:
            source_gid = None
            cursor.execute(
                "SELECT dorm_id FROM dorms WHERE dorm_id IN (-2378440774, 2378440774, 0) AND status = 'active' ORDER BY dorm_id ASC LIMIT 1"
            )
            legacy_src = cursor.fetchone()
            if legacy_src:
                source_gid = int(legacy_src["dorm_id"])
            else:
                cursor.execute(
                    """
                    SELECT dorm_id FROM dorms
                    WHERE status = 'active'
                      AND dorm_name = 'Dorm Cleaning Schedule'
                      AND (SELECT COUNT(*) FROM dorm_members dm WHERE dm.dorm_id = dorms.dorm_id) >= 6
                      AND EXISTS (
                          SELECT 1 FROM dorm_members dm
                          WHERE dm.dorm_id = dorms.dorm_id
                            AND (dm.user_id = 6163528558 OR LOWER(TRIM(dm.name)) = 'mintesnot')
                      )
                    ORDER BY dorm_id ASC LIMIT 1
                    """
                )
                named_src = cursor.fetchone()
                if named_src:
                    source_gid = int(named_src["dorm_id"])

            if source_gid is not None and source_gid != -1002378440774:
                if canon_row and canon_is_empty_stub:
                    for tbl in ("ai_chat_history", "swap_requests", "dorm_pairs", "dorm_members"):
                        cursor.execute(f"DELETE FROM {tbl} WHERE dorm_id = -1002378440774")
                    cursor.execute("DELETE FROM dorms WHERE dorm_id = -1002378440774")

                cursor.execute(
                    "UPDATE dorms SET dorm_id = -1002378440774, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                    (source_gid,),
                )
                for tbl in ("dorm_members", "dorm_pairs", "weeks", "fines", "swap_requests", "ai_chat_history"):
                    cursor.execute(f"UPDATE {tbl} SET dorm_id = -1002378440774 WHERE dorm_id = ?", (source_gid,))
                cursor.execute("SELECT key, value FROM settings")
                for s_row in cursor.fetchall():
                    sk = s_row["key"]
                    if not isinstance(sk, str):
                        continue
                    new_sk = None
                    if sk == f"all_connected_{source_gid}":
                        new_sk = "all_connected_-1002378440774"
                    elif sk.startswith(f"all_connected_{source_gid}_"):
                        new_sk = f"all_connected_-1002378440774_{sk[len(f'all_connected_{source_gid}_'):]}"
                    elif sk.startswith(f"announced_{source_gid}_"):
                        new_sk = f"announced_-1002378440774_{sk[len(f'announced_{source_gid}_'):]}"
                    if new_sk:
                        cursor.execute(
                            "UPDATE settings SET key = ? WHERE key = ? AND NOT EXISTS (SELECT 1 FROM settings s2 WHERE s2.key = ?)",
                            (new_sk, sk, new_sk),
                        )
                logger.info("Migrated established Dorm Cleaning Schedule from %s to canonical -1002378440774.", source_gid)

        # Clean up legacy variant duplicate rows when canonical supergroup -1002378440774 exists
        cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = -1002378440774 AND status = 'active'")
        if cursor.fetchone():
            for legacy_dup in (-2378440774, 2378440774, 0):
                cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (legacy_dup,))
                if cursor.fetchone():
                    cursor.execute("DELETE FROM dorm_members WHERE dorm_id = ?", (legacy_dup,))
                    cursor.execute("DELETE FROM dorm_pairs WHERE dorm_id = ?", (legacy_dup,))
                    cursor.execute("UPDATE dorms SET status = 'inactive', updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (legacy_dup,))

        _reconcile_established_dorms_sync(conn)

        conn.commit()
    engine_label = "PostgreSQL" if (db_path is None and is_postgres()) else str(target_path)
    logger.info("Database schema initialized and verified successfully (%s)", engine_label)

async def init_db(db_path: Optional[Path] = None) -> None:
    """Async wrapper for initializing the database."""
    await asyncio.to_thread(_init_db_sync, db_path)

def _resolve_dorm_id(dorm_id: Optional[int]) -> int:
    """Resolve target dorm_id, falling back to config.GROUP_ID for backward compatibility."""
    if dorm_id is not None and dorm_id != 0:
        return dorm_id
    return getattr(config, "GROUP_ID", 0)

# ---------------------------------------------------------------------------
# Dorm Platform Operations
# ---------------------------------------------------------------------------
def _dorm_has_history_sync(dorm_id: int) -> bool:
    """Return True when a dorm already has recorded weeks, fines, or Tsidat activity."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM weeks WHERE dorm_id = ? LIMIT 1", (dorm_id,))
        if cursor.fetchone():
            return True
        cursor.execute("SELECT 1 FROM fines WHERE dorm_id = ? LIMIT 1", (dorm_id,))
        if cursor.fetchone():
            return True
        cursor.execute(
            "SELECT 1 FROM dorm_members WHERE dorm_id = ? AND COALESCE(tsidat_balance, 0) > 0 LIMIT 1",
            (dorm_id,),
        )
        return bool(cursor.fetchone())

async def dorm_has_history(dorm_id: int) -> bool:
    return await asyncio.to_thread(_dorm_has_history_sync, dorm_id)

def _reconstruct_dorm_pairs_for_dorm_sync(conn: Any, dorm_id: int) -> List[Tuple[int, int, int]]:
    """
    Reconstruct missing dorm_pairs for an active dorm without altering historical rotation order.
    Preserves existing rotation order recorded in `weeks`, then appends remaining active members.
    Never overwrites existing dorm_pairs rows.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM dorm_pairs WHERE dorm_id = ? LIMIT 1", (dorm_id,))
    if cursor.fetchone():
        return []

    cursor.execute("SELECT status, cleaners_per_week FROM dorms WHERE dorm_id = ?", (dorm_id,))
    d_row = cursor.fetchone()
    if not d_row or d_row["status"] != "active":
        return []

    cursor.execute(
        """
        SELECT user_id, pair_number
        FROM dorm_members
        WHERE dorm_id = ?
        ORDER BY COALESCE(pair_number, 999999) ASC, joined_at ASC, user_id ASC
        """,
        (dorm_id,),
    )
    member_rows = [dict(r) for r in cursor.fetchall()]
    if not member_rows:
        return []

    valid_member_ids = [int(r["user_id"]) for r in member_rows]
    valid_set = set(valid_member_ids)
    team_size = int(d_row["cleaners_per_week"] or 2)
    if team_size not in (1, 2, 3):
        team_size = 2
    team_size = min(team_size, len(valid_member_ids))

    # Build swap reversal map per week so temporary one-week swaps don't distort canonical pairs
    swaps_by_week: Dict[str, List[Tuple[int, int]]] = {}
    cursor.execute(
        "SELECT week_start, requester_id, target_id FROM swap_requests WHERE dorm_id = ? AND status = 'accepted' ORDER BY id DESC",
        (dorm_id,),
    )
    for sw in cursor.fetchall():
        ws = sw["week_start"]
        if ws:
            swaps_by_week.setdefault(ws, []).append((int(sw["requester_id"]), int(sw["target_id"])))

    teams: List[Tuple[int, int, int]] = []
    seen_members: Set[int] = set()

    # 1. Reconstruct historical pairs in exact week order from `weeks`
    cursor.execute(
        """
        SELECT week_start, cleaner1_id, cleaner2_id, cleaner3_id
        FROM weeks
        WHERE dorm_id = ?
        ORDER BY week_number ASC, week_start ASC
        """,
        (dorm_id,),
    )
    for wk_row in cursor.fetchall():
        wk = dict(wk_row)
        wk_cleaners = [
            int(cid) for cid in (wk.get("cleaner1_id") or 0, wk.get("cleaner2_id") or 0, wk.get("cleaner3_id") or 0) if cid
        ]
        for req_id, tgt_id in swaps_by_week.get(wk["week_start"], []):
            if tgt_id in wk_cleaners and req_id not in wk_cleaners:
                wk_cleaners = [req_id if x == tgt_id else x for x in wk_cleaners]

        unassigned = []
        for cid in wk_cleaners:
            if cid in valid_set and cid not in seen_members and cid not in unassigned:
                unassigned.append(cid)

        if len(unassigned) >= team_size or (unassigned and len(wk_cleaners) == len(unassigned)):
            teams.append((
                unassigned[0] if len(unassigned) > 0 else 0,
                unassigned[1] if len(unassigned) > 1 else 0,
                unassigned[2] if len(unassigned) > 2 else 0,
            ))
            seen_members.update(unassigned)

    # 2. Group remaining active members (preserving any saved pair_number groups first)
    by_saved_pair: Dict[int, List[int]] = {}
    no_pair_num: List[int] = []
    for r in member_rows:
        uid = int(r["user_id"])
        if uid in seen_members:
            continue
        pnum = r.get("pair_number")
        if pnum and int(pnum) > 0:
            by_saved_pair.setdefault(int(pnum), []).append(uid)
        else:
            no_pair_num.append(uid)

    leftovers: List[int] = []
    for pnum in sorted(by_saved_pair.keys()):
        grp = by_saved_pair[pnum]
        if len(grp) == team_size and team_size in (1, 2, 3):
            teams.append((
                grp[0],
                grp[1] if len(grp) > 1 else 0,
                grp[2] if len(grp) > 2 else 0,
            ))
            seen_members.update(grp)
        else:
            leftovers.extend(grp)
    leftovers.extend(no_pair_num)

    if leftovers:
        if team_size == 1:
            for uid in leftovers:
                teams.append((uid, 0, 0))
        elif team_size == 2:
            if len(leftovers) % 2 != 0:
                if len(leftovers) == 3:
                    teams.append((leftovers[0], leftovers[1], leftovers[2]))
                else:
                    for i in range(0, len(leftovers) - 3, 2):
                        teams.append((leftovers[i], leftovers[i + 1], 0))
                    teams.append((leftovers[-3], leftovers[-2], leftovers[-1]))
            else:
                for i in range(0, len(leftovers), 2):
                    teams.append((leftovers[i], leftovers[i + 1], 0))
        else:
            for i in range(0, len(leftovers), 3):
                chunk = leftovers[i:i + 3]
                teams.append((
                    chunk[0],
                    chunk[1] if len(chunk) > 1 else 0,
                    chunk[2] if len(chunk) > 2 else 0,
                ))

    if not teams:
        return []

    for idx, (c1, c2, c3) in enumerate(teams, start=1):
        conn.execute(
            """
            INSERT INTO dorm_pairs (dorm_id, pair_number, cleaner1_id, cleaner2_id, cleaner3_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(dorm_id, pair_number) DO NOTHING;
            """,
            (dorm_id, idx, c1, c2, c3),
        )
        active_ids = [uid for uid in (c1, c2, c3) if uid]
        if active_ids:
            qmarks = ",".join("?" for _ in active_ids)
            conn.execute(
                f"UPDATE dorm_members SET pair_number = ? WHERE dorm_id = ? AND user_id IN ({qmarks})",
                (idx, dorm_id, *active_ids),
            )
    logger.info("Reconstructed %d missing rotation pair(s) for active dorm %s.", len(teams), dorm_id)
    return teams

def _reconcile_established_dorms_sync(conn: Any) -> None:
    """
    Preserve schedule continuity for dorms with prior cleaning activity:
    - Migrate orphaned dorm_id=0 weeks/fines to the active default dorm even when env vars are unset.
    - Anchor dorms.start_date to at least the earliest recorded week/fine so week numbers never reset.
    - Mark onboarding milestone flags so active dorms never trigger first-time celebrations again.
    """
    cursor = conn.cursor()

    # 1. Migrate orphaned dorm_id=0 rows to the established default dorm if present
    cursor.execute("SELECT 1 FROM weeks WHERE dorm_id = 0 LIMIT 1")
    has_zero_weeks = bool(cursor.fetchone())
    cursor.execute("SELECT 1 FROM fines WHERE dorm_id = 0 LIMIT 1")
    has_zero_fines = bool(cursor.fetchone())
    if has_zero_weeks or has_zero_fines:
        target_gid = getattr(config, "GROUP_ID", 0) or 0
        if not target_gid:
            cursor.execute(
                "SELECT dorm_id FROM dorms WHERE dorm_name = 'Dorm Cleaning Schedule' AND status = 'active' ORDER BY dorm_id ASC LIMIT 1"
            )
            row = cursor.fetchone()
            if row:
                target_gid = int(row["dorm_id"])
            else:
                cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = -1002378440774 AND status = 'active' LIMIT 1")
                row2 = cursor.fetchone()
                if row2:
                    target_gid = int(row2["dorm_id"])
        if target_gid:
            conn.execute(
                "DELETE FROM weeks WHERE dorm_id = 0 AND week_start IN (SELECT week_start FROM weeks WHERE dorm_id = ?)",
                (target_gid,),
            )
            conn.execute("UPDATE weeks SET dorm_id = ? WHERE dorm_id = 0", (target_gid,))
            conn.execute(
                """
                DELETE FROM fines
                WHERE dorm_id = 0
                  AND EXISTS (
                      SELECT 1 FROM fines f2
                      WHERE f2.dorm_id = ? AND f2.week_start = fines.week_start AND f2.user_id = fines.user_id
                  )
                """,
                (target_gid,),
            )
            conn.execute("UPDATE fines SET dorm_id = ? WHERE dorm_id = 0", (target_gid,))

    # 2. Reconcile start_date and onboarding flags for every dorm that already has history
    current_monday = config.get_monday_of_week(config.get_current_date()).isoformat()
    cursor.execute("SELECT dorm_id, dorm_name, start_date, status, expected_members, created_at FROM dorms")
    dorms = [dict(r) for r in cursor.fetchall()]

    for dorm in dorms:
        d_id = int(dorm["dorm_id"])
        cur_start = (dorm.get("start_date") or "").strip()

        if dorm.get("status") == "active":
            _reconstruct_dorm_pairs_for_dorm_sync(conn, d_id)

        cursor.execute(
            "SELECT MIN(week_start) AS earliest FROM weeks WHERE dorm_id = ? AND week_start IS NOT NULL AND week_start != ''",
            (d_id,),
        )
        w_row = cursor.fetchone()
        w_earliest = w_row["earliest"] if w_row and w_row["earliest"] else None

        cursor.execute(
            "SELECT MIN(week_start) AS earliest FROM fines WHERE dorm_id = ? AND week_start IS NOT NULL AND week_start != ''",
            (d_id,),
        )
        f_row = cursor.fetchone()
        f_earliest = f_row["earliest"] if f_row and f_row["earliest"] else None

        candidates = [c for c in (w_earliest, f_earliest) if isinstance(c, str) and len(c) == 10]
        earliest_activity = min(candidates) if candidates else None

        cursor.execute(
            "SELECT 1 FROM dorm_members WHERE dorm_id = ? AND COALESCE(tsidat_balance, 0) > 0 LIMIT 1",
            (d_id,),
        )
        has_tsidat = bool(cursor.fetchone())

        has_history = bool(earliest_activity or has_tsidat)
        if not has_history:
            continue

        if earliest_activity and (not cur_start or cur_start > earliest_activity):
            conn.execute(
                "UPDATE dorms SET start_date = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                (earliest_activity, d_id),
            )
        elif has_tsidat and dorm.get("status") == "active" and (not cur_start or cur_start > current_monday):
            fallback_start = current_monday
            created_raw = dorm.get("created_at")
            c_date: Optional[date] = None
            if isinstance(created_raw, datetime):
                c_date = created_raw.date()
            elif isinstance(created_raw, date):
                c_date = created_raw
            elif isinstance(created_raw, str) and len(created_raw) >= 10:
                try:
                    c_date = date.fromisoformat(created_raw[:10])
                except ValueError:
                    c_date = None
            if c_date is not None:
                c_mon = config.get_monday_of_week(c_date).isoformat()
                if c_mon <= current_monday:
                    fallback_start = c_mon
            conn.execute(
                "UPDATE dorms SET start_date = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                (fallback_start, d_id),
            )

        # Ensure established dorms never re-trigger first-time onboarding celebrations or name prompts
        cursor.execute("SELECT user_id, name FROM dorm_members WHERE dorm_id = ?", (d_id,))
        member_rows = [dict(r) for r in cursor.fetchall()]
        member_count = len(member_rows)

        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, '1', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
            """,
            (f"all_connected_{d_id}",),
        )
        if member_count >= 2:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, '1', CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
                """,
                (f"all_connected_{d_id}_{member_count}",),
            )
        exp = dorm.get("expected_members")
        if exp:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, '1', CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
                """,
                (f"all_connected_{d_id}_{exp}",),
            )
        for mr in member_rows:
            if (mr.get("name") or "").strip():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, '1', CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
                    """,
                    (f"name_confirmed_{mr['user_id']}",),
                )

def _create_or_update_dorm_sync(
    dorm_id: int,
    admin_id: int,
    dorm_name: str,
    topic_id: Optional[int] = None,
    fine_amount: int = 100,
    start_date: Optional[str] = None,
    status: str = "active",
    dorm_code: Optional[str] = None,
    cleaners_per_week: int = 2
) -> Dict[str, Any]:
    explicit_start_date = start_date
    if not start_date:
        start_date = getattr(config, "START_DATE_STR", "2026-11-23")

    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_code:
            cursor.execute(
                f"SELECT dorm_id FROM dorms WHERE {DORM_CODE_IDENTITY_SQL} = ? AND dorm_id != ?",
                (_dorm_code_identity(dorm_code), dorm_id)
            )
            conflicting_dorm = cursor.fetchone()
            if conflicting_dorm:
                raise ValueError(f"Dorm code '{dorm_code}' is already assigned to another dorm.")
        cursor.execute("SELECT dorm_code FROM dorms WHERE dorm_id = ?", (dorm_id,))
        existing = cursor.fetchone()
        if not dorm_code:
            if existing and existing["dorm_code"] and not is_weak_dorm_code(existing["dorm_code"]):
                dorm_code = existing["dorm_code"]
            else:
                dorm_code = _generate_unique_dorm_code_sync(cursor, dorm_id)

        conn.execute("""
            INSERT INTO dorms (dorm_id, topic_id, admin_id, dorm_name, fine_amount, start_date, status, dorm_code, cleaners_per_week, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(dorm_id) DO UPDATE SET
                topic_id = COALESCE(excluded.topic_id, dorms.topic_id),
                admin_id = excluded.admin_id,
                dorm_name = excluded.dorm_name,
                fine_amount = excluded.fine_amount,
                start_date = COALESCE(?, dorms.start_date),
                status = excluded.status,
                dorm_code = COALESCE(dorms.dorm_code, excluded.dorm_code),
                cleaners_per_week = COALESCE(excluded.cleaners_per_week, dorms.cleaners_per_week, 2),
                updated_at = CURRENT_TIMESTAMP;
        """, (dorm_id, topic_id, admin_id, dorm_name, fine_amount, start_date, status, dorm_code, cleaners_per_week, explicit_start_date))
        conn.commit()

        cursor = conn.cursor()
        cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (dorm_id,))
        return dict(cursor.fetchone())

async def create_or_update_dorm(
    dorm_id: int,
    admin_id: int,
    dorm_name: str,
    topic_id: Optional[int] = None,
    fine_amount: int = 100,
    start_date: Optional[str] = None,
    status: str = "active",
    dorm_code: Optional[str] = None,
    cleaners_per_week: int = 2
) -> Dict[str, Any]:
    res = await asyncio.to_thread(
        _create_or_update_dorm_sync, dorm_id, admin_id, dorm_name, topic_id, fine_amount, start_date, status, dorm_code, cleaners_per_week
    )
    notify_dorm_change(dorm_id)
    return res

def _get_dorm_by_code_sync(code: str) -> Optional[Dict[str, Any]]:
    raw = (code or "").replace("`", "").replace("'", "").replace('"', '').replace("#", "").strip()
    clean = raw.upper()
    if not clean:
        return None

    compact = clean.replace("DORM-", "").replace("DORM", "").replace("-", "").replace(" ", "")
    with_prefix = f"DORM-{compact}" if not clean.startswith("DORM-") else clean

    with _get_connection() as conn:
        cursor = conn.cursor()

        # If database is completely empty, auto-seed default dorm first
        cursor.execute("SELECT COUNT(*) AS cnt FROM dorms;")
        if cursor.fetchone()["cnt"] == 0:
            _seed_default_dorm_sync()

        # 1. Direct match by exact code or with DORM- prefix
        cursor.execute("""
            SELECT * FROM dorms
            WHERE UPPER(dorm_code) = ? OR UPPER(dorm_code) = ?
            LIMIT 1
        """, (clean, with_prefix))
        row = cursor.fetchone()
        if row:
            return dict(row)

        # 2. Match compact stripped characters (ignores hyphens, spaces, and casing)
        if compact and len(compact) >= 3:
            cursor.execute("""
                SELECT * FROM dorms
                WHERE REPLACE(REPLACE(REPLACE(UPPER(dorm_code), 'DORM-', ''), 'DORM', ''), '-', '') = ?
                LIMIT 1
            """, (compact,))
            row = cursor.fetchone()
            if row:
                return dict(row)

        # 3. Match code without DORM- prefix (e.g. user entered 'E58A-9P45')
        cursor.execute("""
            SELECT * FROM dorms
            WHERE UPPER(dorm_code) = ? OR UPPER(dorm_code) = ?
            LIMIT 1
        """, (f"DORM-{clean}", f"DORM-{raw}"))
        row = cursor.fetchone()
        if row:
            return dict(row)

        return None

async def get_dorm_by_code(code: str) -> Optional[Dict[str, Any]]:
    """Look up a dorm by its human-readable dorm code (e.g. 'DORM-101' or '101')."""
    return await asyncio.to_thread(_get_dorm_by_code_sync, code)

def _set_dorm_code_sync(dorm_id: int, new_code: str) -> Tuple[bool, str]:
    clean = (new_code or "").strip().upper()
    if len(clean) < 3 or len(clean) > 24:
        return False, "Dorm code must be between 3 and 24 characters."
    import re
    if not re.match(r"^[A-Z0-9\-_]+$", clean):
        return False, "Dorm code can only contain letters, numbers, hyphens, and underscores."
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT dorm_id FROM dorms WHERE {DORM_CODE_IDENTITY_SQL} = ? AND dorm_id != ?",
            (_dorm_code_identity(clean), dorm_id)
        )
        if cursor.fetchone():
            return False, f"Dorm code '{clean}' is already taken by another dorm."
        cursor.execute("UPDATE dorms SET dorm_code = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (clean, dorm_id))
        conn.commit()
        return True, clean

async def set_dorm_code(dorm_id: int, new_code: str) -> Tuple[bool, str]:
    """Set or update a custom dorm code for a dorm."""
    ok, msg = await asyncio.to_thread(_set_dorm_code_sync, dorm_id, new_code)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, msg

def _get_dorm_sync(dorm_id: int) -> Optional[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    canonical_gid = default_gid or getattr(config, "GROUP_ID", 0) or -1002378440774
    legacy_variants = (-2378440774, 2378440774, 0)
    group_variants = (default_gid, getattr(config, "GROUP_ID", 0), 0, -2378440774, 2378440774)
    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_id in legacy_variants:
            cursor.execute("SELECT * FROM dorms WHERE dorm_id = ? AND status = 'active'", (canonical_gid,))
            canonical_row = cursor.fetchone()
            if canonical_row:
                return dict(canonical_row)
        cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (dorm_id,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        if dorm_id == canonical_gid or dorm_id == -1002378440774:
            cursor.execute("SELECT * FROM dorms WHERE dorm_id IN (-2378440774, 2378440774, 0) AND status = 'active' LIMIT 1")
            legacy_active = cursor.fetchone()
            if legacy_active:
                return dict(legacy_active)
        if dorm_id in group_variants:
            _seed_default_dorm_sync()
            cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (dorm_id,))
            row = cursor.fetchone()
            if row:
                return dict(row)
            cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (canonical_gid,))
            row = cursor.fetchone()
            if row:
                return dict(row)
        return None

async def get_dorm(dorm_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_dorm_sync, resolved_id)

def _get_all_active_dorms_sync() -> List[Dict[str, Any]]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM dorms WHERE status = 'active'")
        return [dict(r) for r in cursor.fetchall()]

async def get_all_active_dorms() -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_all_active_dorms_sync)

def _get_public_bot_stats_sync() -> Dict[str, Any]:
    """Return strictly non-private aggregate counts across registered dorms and members."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                COUNT(*) AS registered_dorms,
                COALESCE(SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END), 0) AS active_dorms,
                COALESCE(SUM(CASE WHEN status = 'setup' THEN 1 ELSE 0 END), 0) AS setup_dorms,
                COALESCE(SUM(CASE WHEN ai_api_key IS NOT NULL AND TRIM(ai_api_key) != '' THEN 1 ELSE 0 END), 0) AS dorms_with_ai
            FROM dorms;
        """)
        d_row = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) AS total_members FROM dorm_members;")
        m_row = cursor.fetchone()
        cursor.execute("""
            SELECT COUNT(*) AS connected_members
            FROM dorm_members dm
            JOIN users u ON dm.user_id = u.user_id
            WHERE u.chat_id IS NOT NULL;
        """)
        c_row = cursor.fetchone()

    return {
        "registered_dorms": int(d_row["registered_dorms"] or 0) if d_row else 0,
        "active_dorms": int(d_row["active_dorms"] or 0) if d_row else 0,
        "setup_dorms": int(d_row["setup_dorms"] or 0) if d_row else 0,
        "dorms_with_ai": int(d_row["dorms_with_ai"] or 0) if d_row else 0,
        "total_members": int(m_row["total_members"] or 0) if m_row else 0,
        "connected_members": int(c_row["connected_members"] or 0) if c_row else 0,
    }

async def get_public_bot_stats() -> Dict[str, Any]:
    """Return aggregate bot statistics with no dorm-identifying or personal data."""
    return await asyncio.to_thread(_get_public_bot_stats_sync)

def _is_recent_timestamp(ts_value: Any, now_utc: datetime, days: int = 7) -> bool:
    """Return True when an ISO/SQL timestamp string falls within the last `days` days."""
    if not ts_value:
        return False
    raw = str(ts_value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    delta_seconds = (now_utc - parsed).total_seconds()
    return 0 <= delta_seconds <= days * 86400

def _get_admin_overview_sync() -> Dict[str, Any]:
    """Return full platform inventory of dorms, users, fines, and recent weeks for bot admin use only."""
    now_utc = datetime.now(timezone.utc)
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dorm_id, topic_id, admin_id, dorm_name, fine_amount, start_date,
                   status, dorm_code, cleaners_per_week, cycle_interval_weeks, expected_members,
                   CASE WHEN ai_api_key IS NOT NULL AND TRIM(ai_api_key) != '' THEN 1 ELSE 0 END AS has_ai_key,
                   created_at, updated_at
            FROM dorms
            ORDER BY COALESCE(created_at, updated_at) DESC, dorm_id DESC;
        """)
        dorm_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT dm.dorm_id, dm.user_id, dm.name, dm.is_admin, dm.pair_number,
                   dm.tsidat_balance, dm.joined_at,
                   COALESCE(NULLIF(TRIM(dm.username), ''), u.username, '') AS username,
                   COALESCE(dm.chat_id, u.chat_id) AS dm_chat_id,
                   d.dorm_name, d.dorm_code, d.status AS dorm_status
            FROM dorm_members dm
            LEFT JOIN dorms d ON dm.dorm_id = d.dorm_id
            LEFT JOIN users u ON dm.user_id = u.user_id
            ORDER BY dm.joined_at DESC, dm.user_id DESC;
        """)
        member_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT user_id, name, chat_id, username, updated_at
            FROM users
            ORDER BY updated_at DESC, user_id DESC;
        """)
        user_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT dorm_id, status, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total_amount
            FROM fines
            GROUP BY dorm_id, status;
        """)
        fine_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT dorm_id, week_start, week_number, photo_status, final_status
            FROM weeks
            ORDER BY week_start DESC;
        """)
        week_rows = [dict(r) for r in cursor.fetchall()]

    users_by_id = {u["user_id"]: u for u in user_rows}
    member_count_by_dorm: Dict[int, int] = {}
    connected_by_dorm: Dict[int, int] = {}
    members_by_dorm_user: Dict[Tuple[int, int], Dict[str, Any]] = {}
    dorm_member_user_ids: Set[int] = set()
    memberships: List[Dict[str, Any]] = []

    for m in member_rows:
        d_id = int(m["dorm_id"])
        u_id = int(m["user_id"])
        dm_connected = m.get("dm_chat_id") is not None
        dorm_member_user_ids.add(u_id)
        member_count_by_dorm[d_id] = member_count_by_dorm.get(d_id, 0) + 1
        if dm_connected:
            connected_by_dorm[d_id] = connected_by_dorm.get(d_id, 0) + 1
        members_by_dorm_user[(d_id, u_id)] = m
        memberships.append({
            "dorm_id": d_id,
            "dorm_name": m.get("dorm_name") or f"Dorm {d_id}",
            "dorm_code": m.get("dorm_code") or "",
            "dorm_status": m.get("dorm_status") or "",
            "user_id": u_id,
            "name": m.get("name") or f"User {u_id}",
            "username": (m.get("username") or "").lstrip("@"),
            "is_admin": bool(m.get("is_admin")),
            "pair_number": m.get("pair_number"),
            "tsidat_balance": int(m.get("tsidat_balance") or 0),
            "dm_connected": dm_connected,
            "joined_at": m.get("joined_at"),
            "is_new": _is_recent_timestamp(m.get("joined_at"), now_utc, days=7),
        })

    standalone_users: List[Dict[str, Any]] = []
    for u in user_rows:
        u_id = int(u["user_id"])
        if u_id not in dorm_member_user_ids:
            standalone_users.append({
                "user_id": u_id,
                "name": u.get("name") or f"User {u_id}",
                "username": (u.get("username") or "").lstrip("@"),
                "dm_connected": u.get("chat_id") is not None,
                "updated_at": u.get("updated_at"),
                "is_new": _is_recent_timestamp(u.get("updated_at"), now_utc, days=7),
            })

    fines_by_dorm: Dict[int, Dict[str, int]] = {}
    total_unpaid_etb = 0
    total_paid_etb = 0
    for f in fine_rows:
        d_id = int(f.get("dorm_id") or 0)
        entry = fines_by_dorm.setdefault(d_id, {"unpaid_etb": 0, "unpaid_count": 0, "paid_etb": 0})
        amount = int(f.get("total_amount") or 0)
        cnt = int(f.get("cnt") or 0)
        if f.get("status") == "unpaid":
            entry["unpaid_etb"] += amount
            entry["unpaid_count"] += cnt
            total_unpaid_etb += amount
        elif f.get("status") == "paid":
            entry["paid_etb"] += amount
            total_paid_etb += amount

    weeks_by_dorm: Dict[int, Dict[str, Any]] = {}
    completed_weeks_total = 0
    pending_reviews_total = 0
    for w in week_rows:
        d_id = int(w.get("dorm_id") or 0)
        entry = weeks_by_dorm.setdefault(d_id, {
            "total": 0,
            "completed": 0,
            "latest_week_start": w.get("week_start"),
            "latest_week_number": w.get("week_number"),
            "latest_status": "pending",
        })
        entry["total"] += 1
        f_status = w.get("final_status") or "pending"
        p_status = w.get("photo_status") or "none"
        if f_status == "completed" or p_status == "approved":
            entry["completed"] += 1
            completed_weeks_total += 1
        elif f_status == "pending" and p_status == "submitted":
            pending_reviews_total += 1

        if entry["total"] == 1:
            if f_status == "completed" or p_status == "approved":
                entry["latest_status"] = "completed"
            elif f_status == "fined":
                entry["latest_status"] = "fined"
            elif p_status == "submitted":
                entry["latest_status"] = "review_pending"
            elif p_status == "rejected":
                entry["latest_status"] = "rejected"
            else:
                entry["latest_status"] = "in_progress"

    dorms_out: List[Dict[str, Any]] = []
    active_count = 0
    setup_count = 0
    new_dorms_7d = 0
    dorms_with_ai = 0
    for d in dorm_rows:
        d_id = int(d["dorm_id"])
        admin_id = int(d["admin_id"])
        admin_member = members_by_dorm_user.get((d_id, admin_id)) or {}
        admin_user = users_by_id.get(admin_id) or {}
        admin_name = admin_member.get("name") or admin_user.get("name") or f"ID {admin_id}"
        admin_username = (admin_member.get("username") or admin_user.get("username") or "").lstrip("@")
        status_val = d.get("status") or "active"
        has_ai = bool(d.get("has_ai_key"))
        is_new = _is_recent_timestamp(d.get("created_at"), now_utc, days=7)

        if status_val == "active":
            active_count += 1
        else:
            setup_count += 1
        if has_ai:
            dorms_with_ai += 1
        if is_new:
            new_dorms_7d += 1

        f_stats = fines_by_dorm.get(d_id, {"unpaid_etb": 0, "unpaid_count": 0, "paid_etb": 0})
        w_stats = weeks_by_dorm.get(d_id, {"total": 0, "completed": 0, "latest_week_start": None, "latest_week_number": None, "latest_status": "none"})
        dorms_out.append({
            "dorm_id": d_id,
            "topic_id": d.get("topic_id"),
            "dorm_name": d.get("dorm_name") or f"Dorm {d_id}",
            "dorm_code": d.get("dorm_code") or "",
            "status": status_val,
            "is_new": is_new,
            "admin_id": admin_id,
            "admin_name": admin_name,
            "admin_username": admin_username,
            "member_count": member_count_by_dorm.get(d_id, 0),
            "connected_members": connected_by_dorm.get(d_id, 0),
            "expected_members": d.get("expected_members"),
            "cleaners_per_week": int(d.get("cleaners_per_week") or 2),
            "cycle_interval_weeks": int(d.get("cycle_interval_weeks") or 1),
            "fine_amount": int(d.get("fine_amount") or 100),
            "start_date": d.get("start_date") or "",
            "has_ai_key": has_ai,
            "unpaid_fines_etb": f_stats["unpaid_etb"],
            "unpaid_fines_count": f_stats["unpaid_count"],
            "paid_fines_etb": f_stats["paid_etb"],
            "total_weeks": w_stats["total"],
            "completed_weeks": w_stats["completed"],
            "latest_week_start": w_stats["latest_week_start"],
            "latest_week_status": w_stats["latest_status"],
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
        })

    connected_unique = sum(1 for u_id in dorm_member_user_ids if (users_by_id.get(u_id) or {}).get("chat_id") is not None)
    # Also count dm_chat_id directly on dorm_members when users row is absent
    connected_member_ids = {m["user_id"] for m in memberships if m["dm_connected"]}
    unique_total_users = len(dorm_member_user_ids | set(users_by_id.keys()))
    connected_total_users = len(connected_member_ids | {int(u["user_id"]) for u in user_rows if u.get("chat_id") is not None})

    return {
        "summary": {
            "total_dorms": len(dorms_out),
            "active_dorms": active_count,
            "setup_dorms": setup_count,
            "new_dorms_7d": new_dorms_7d,
            "dorms_with_ai": dorms_with_ai,
            "total_memberships": len(memberships),
            "unique_users": unique_total_users,
            "connected_users": connected_total_users,
            "dm_only_users": len(standalone_users),
            "admin_memberships": sum(1 for m in memberships if m["is_admin"]),
            "total_unpaid_fines_etb": total_unpaid_etb,
            "total_paid_fines_etb": total_paid_etb,
            "completed_weeks": completed_weeks_total,
            "pending_reviews": pending_reviews_total,
        },
        "dorms": dorms_out,
        "memberships": memberships,
        "standalone_users": standalone_users,
    }

async def get_admin_overview() -> Dict[str, Any]:
    """Return full platform overview for authenticated bot platform administrators."""
    return await asyncio.to_thread(_get_admin_overview_sync)

def _admin_rotate_dorm_code_sync(dorm_id: int) -> Tuple[bool, str]:
    """Generate and persist a fresh unique dorm code for an existing dorm."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (dorm_id,))
        if not cursor.fetchone():
            return False, "Dorm not found."
        new_code = _generate_unique_dorm_code_sync(cursor, dorm_id)
        cursor.execute(
            "UPDATE dorms SET dorm_code = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
            (new_code, dorm_id),
        )
        conn.commit()
        return True, new_code

async def admin_rotate_dorm_code(dorm_id: int) -> Tuple[bool, str]:
    ok, result = await asyncio.to_thread(_admin_rotate_dorm_code_sync, dorm_id)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, result

def _admin_clear_dorm_fines_sync(dorm_id: int, admin_id: int = 0) -> Tuple[bool, int]:
    """Mark all unpaid fines in a dorm as paid."""
    now_iso = config.get_current_time().isoformat()
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (dorm_id,))
        if not cursor.fetchone():
            return False, 0
        default_gid = getattr(config, "DEFAULT_GROUP_ID", getattr(config, "GROUP_ID", 0))
        if dorm_id in (0, default_gid):
            cursor.execute(
                """
                UPDATE fines
                SET status = 'paid', paid_at = ?, marked_paid_by = ?
                WHERE (dorm_id = ? OR dorm_id = 0) AND status = 'unpaid';
                """,
                (now_iso, admin_id, dorm_id),
            )
        else:
            cursor.execute(
                """
                UPDATE fines
                SET status = 'paid', paid_at = ?, marked_paid_by = ?
                WHERE dorm_id = ? AND status = 'unpaid';
                """,
                (now_iso, admin_id, dorm_id),
            )
        cleared = int(cursor.rowcount or 0)
        conn.commit()
        return True, cleared

async def admin_clear_dorm_fines(dorm_id: int, admin_id: int = 0) -> Tuple[bool, int]:
    ok, cleared = await asyncio.to_thread(_admin_clear_dorm_fines_sync, dorm_id, admin_id)
    if ok and cleared > 0:
        notify_dorm_change(dorm_id)
    return ok, cleared

def _admin_delete_dorm_sync(dorm_id: int) -> Tuple[bool, Dict[str, Any]]:
    """Permanently delete a dorm and its dorm-scoped records."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT dorm_id, dorm_name, dorm_code FROM dorms WHERE dorm_id = ?", (dorm_id,))
        row = cursor.fetchone()
        if not row:
            return False, {}
        info = dict(row)
        for table in ("ai_chat_history", "swap_requests", "fines", "weeks", "dorm_pairs", "dorm_members"):
            cursor.execute(f"DELETE FROM {table} WHERE dorm_id = ?", (dorm_id,))
        for prefix in (
            "all_connected_",
            "bot_setup_done_",
            "bot_setup_pending_",
            "onboarding_msg_",
            "setup_notice_",
            "ai_notice_",
            "setup_step_",
            "dorm_cycle_anchor_",
            "late_join_until_",
        ):
            cursor.execute("DELETE FROM settings WHERE key = ?", (f"{prefix}{dorm_id}",))
        cursor.execute("DELETE FROM settings WHERE key LIKE ?", (f"announced_{dorm_id}_%",))
        cursor.execute("DELETE FROM dorms WHERE dorm_id = ?", (dorm_id,))
        conn.commit()
        return True, info

async def admin_delete_dorm(dorm_id: int) -> Tuple[bool, Dict[str, Any]]:
    ok, info = await asyncio.to_thread(_admin_delete_dorm_sync, dorm_id)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, info

def _admin_remove_dorm_member_sync(dorm_id: int, user_id: int) -> Tuple[bool, Dict[str, Any]]:
    """Admin-initiated removal of a member from a dorm, preserving admin/pair consistency."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT dorm_id, user_id, name, is_admin FROM dorm_members WHERE dorm_id = ? AND user_id = ?",
            (dorm_id, user_id),
        )
        member = cursor.fetchone()
        if not member:
            return False, {"error": "Member not found in this dorm."}
        member_dict = dict(member)

        cursor.execute("SELECT dorm_name, status FROM dorms WHERE dorm_id = ?", (dorm_id,))
        dorm_row = cursor.fetchone()
        dorm_name = (dict(dorm_row).get("dorm_name") if dorm_row else None) or f"Dorm {dorm_id}"

        cursor.execute("DELETE FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, user_id))
        cursor.execute(
            "DELETE FROM swap_requests WHERE dorm_id = ? AND (requester_id = ? OR target_id = ?)",
            (dorm_id, user_id, user_id),
        )
        cursor.execute(
            "DELETE FROM fines WHERE dorm_id = ? AND user_id = ? AND status = 'unpaid'",
            (dorm_id, user_id),
        )

        cursor.execute(
            "SELECT user_id, is_admin FROM dorm_members WHERE dorm_id = ? ORDER BY is_admin DESC, joined_at ASC",
            (dorm_id,),
        )
        remaining = [dict(r) for r in cursor.fetchall()]

        if not remaining:
            conn.execute(
                "UPDATE dorms SET status = 'setup', updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                (dorm_id,),
            )
        elif member_dict.get("is_admin") == 1:
            has_other_admin = any(r.get("is_admin") == 1 for r in remaining)
            if not has_other_admin:
                new_admin_id = remaining[0]["user_id"]
                conn.execute(
                    "UPDATE dorm_members SET is_admin = 1 WHERE dorm_id = ? AND user_id = ?",
                    (dorm_id, new_admin_id),
                )
                conn.execute(
                    "UPDATE dorms SET admin_id = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                    (new_admin_id, dorm_id),
                )

        cursor.execute(
            "SELECT * FROM dorm_pairs WHERE dorm_id = ? AND (cleaner1_id = ? OR cleaner2_id = ? OR cleaner3_id = ?)",
            (dorm_id, user_id, user_id, user_id),
        )
        for p_row in cursor.fetchall():
            p = dict(p_row)
            p_num = p["pair_number"]
            c1 = p["cleaner1_id"] if p["cleaner1_id"] != user_id else 0
            c2 = p["cleaner2_id"] if p["cleaner2_id"] != user_id else 0
            c3 = (p.get("cleaner3_id") or 0) if (p.get("cleaner3_id") or 0) != user_id else 0
            if c1 == 0 and c2 == 0 and c3 == 0:
                conn.execute("DELETE FROM dorm_pairs WHERE dorm_id = ? AND pair_number = ?", (dorm_id, p_num))
            else:
                conn.execute(
                    "UPDATE dorm_pairs SET cleaner1_id = ?, cleaner2_id = ?, cleaner3_id = ? WHERE dorm_id = ? AND pair_number = ?",
                    (c1, c2, c3, dorm_id, p_num),
                )

        conn.commit()
        return True, {
            "dorm_id": dorm_id,
            "dorm_name": dorm_name,
            "user_id": user_id,
            "name": member_dict.get("name") or f"User {user_id}",
        }

async def admin_remove_dorm_member(dorm_id: int, user_id: int) -> Tuple[bool, Dict[str, Any]]:
    ok, info = await asyncio.to_thread(_admin_remove_dorm_member_sync, dorm_id, user_id)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, info

def _admin_delete_standalone_user_sync(user_id: int) -> Tuple[bool, Dict[str, Any]]:
    """Delete a DM-only user from users table when they do not belong to any dorm."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, name FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            return False, {"error": "User not found."}
        info = dict(row)
        cursor.execute("SELECT 1 FROM dorm_members WHERE user_id = ? LIMIT 1", (user_id,))
        if cursor.fetchone():
            return False, {"error": "User still belongs to a dorm. Remove their dorm membership instead."}
        cursor.execute("DELETE FROM ai_chat_history WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        conn.commit()
        return True, {"user_id": user_id, "name": info.get("name") or f"User {user_id}"}

async def admin_delete_standalone_user(user_id: int) -> Tuple[bool, Dict[str, Any]]:
    return await asyncio.to_thread(_admin_delete_standalone_user_sync, user_id)

def _update_dorm_status_sync(dorm_id: int, status: str) -> None:
    with _get_connection() as conn:
        conn.execute("UPDATE dorms SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (status, dorm_id))
        conn.commit()

async def update_dorm_status(dorm_id: int, status: str) -> None:
    await asyncio.to_thread(_update_dorm_status_sync, dorm_id, status)
    notify_dorm_change(dorm_id)

def _update_dorm_settings_sync(
    dorm_id: int,
    dorm_name: Optional[str] = None,
    fine_amount: Optional[int] = None,
    topic_id: Optional[int] = None,
    start_date: Optional[str] = None,
    cleaners_per_week: Optional[int] = None,
    cycle_interval_weeks: Optional[int] = None,
) -> None:
    with _get_connection() as conn:
        if dorm_name is not None:
            conn.execute("UPDATE dorms SET dorm_name = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (dorm_name, dorm_id))
        if fine_amount is not None:
            conn.execute("UPDATE dorms SET fine_amount = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (fine_amount, dorm_id))
        if topic_id is not None:
            conn.execute("UPDATE dorms SET topic_id = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (topic_id, dorm_id))
        if start_date is not None:
            conn.execute("UPDATE dorms SET start_date = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (start_date, dorm_id))
        if cleaners_per_week is not None:
            conn.execute("UPDATE dorms SET cleaners_per_week = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (cleaners_per_week, dorm_id))
        if cycle_interval_weeks is not None:
            interval = max(1, min(4, int(cycle_interval_weeks)))
            conn.execute("UPDATE dorms SET cycle_interval_weeks = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (interval, dorm_id))
        conn.commit()

async def update_dorm_settings(
    dorm_id: int,
    dorm_name: Optional[str] = None,
    fine_amount: Optional[int] = None,
    topic_id: Optional[int] = None,
    start_date: Optional[str] = None,
    cleaners_per_week: Optional[int] = None,
    cycle_interval_weeks: Optional[int] = None,
) -> None:
    await asyncio.to_thread(
        _update_dorm_settings_sync,
        dorm_id,
        dorm_name,
        fine_amount,
        topic_id,
        start_date,
        cleaners_per_week,
        cycle_interval_weeks,
    )
    notify_dorm_change(dorm_id)

def _set_dorm_interval_sync(
    dorm_id: int,
    interval_weeks: int,
    anchor_payload: Optional[Dict[str, Any]] = None,
    clear_anchor: bool = False,
) -> bool:
    interval = max(1, min(4, int(interval_weeks)))
    with _get_connection() as conn:
        cursor = conn.execute(
            "UPDATE dorms SET cycle_interval_weeks = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
            (interval, dorm_id),
        )
        if clear_anchor:
            conn.execute("DELETE FROM settings WHERE key = ?", (f"dorm_cycle_anchor_{dorm_id}",))
        elif anchor_payload is not None:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP;
                """,
                (f"dorm_cycle_anchor_{dorm_id}", json.dumps(anchor_payload)),
            )
        conn.commit()
        return cursor.rowcount == 1

async def set_dorm_interval(
    dorm_id: int,
    interval_weeks: int,
    anchor_payload: Optional[Dict[str, Any]] = None,
    clear_anchor: bool = False,
) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(_set_dorm_interval_sync, resolved_id, interval_weeks, anchor_payload, clear_anchor)
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _migrate_dorm_id_sync(old_dorm_id: int, new_dorm_id: int) -> bool:
    """Safely migrate a dorm and all related records when Telegram upgrades a group to a supergroup."""
    if not old_dorm_id or not new_dorm_id or old_dorm_id == new_dorm_id:
        return False
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (old_dorm_id,))
        if not cursor.fetchone():
            return False
        cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (new_dorm_id,))
        if cursor.fetchone():
            # Avoid overwriting an already-configured target supergroup dorm
            return False

        conn.execute(
            "UPDATE dorms SET dorm_id = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
            (new_dorm_id, old_dorm_id),
        )
        for table in ("dorm_members", "dorm_pairs", "weeks", "fines", "swap_requests", "ai_chat_history"):
            conn.execute(f"UPDATE {table} SET dorm_id = ? WHERE dorm_id = ?", (new_dorm_id, old_dorm_id))

        prefix = f"all_connected_{old_dorm_id}_"
        ann_prefix = f"announced_{old_dorm_id}_"
        cursor.execute("SELECT key, value FROM settings")
        for row in cursor.fetchall():
            k = row["key"]
            if not isinstance(k, str):
                continue
            new_key = None
            if k == f"all_connected_{old_dorm_id}":
                new_key = f"all_connected_{new_dorm_id}"
            elif k.startswith(prefix):
                new_key = f"all_connected_{new_dorm_id}_{k[len(prefix):]}"
            elif k.startswith(ann_prefix):
                new_key = f"announced_{new_dorm_id}_{k[len(ann_prefix):]}"
            if new_key:
                conn.execute(
                    "UPDATE settings SET key = ? WHERE key = ? AND NOT EXISTS (SELECT 1 FROM settings s2 WHERE s2.key = ?)",
                    (new_key, k, new_key),
                )
        conn.commit()
        return True

async def migrate_dorm_id(old_dorm_id: int, new_dorm_id: int) -> bool:
    migrated = await asyncio.to_thread(_migrate_dorm_id_sync, old_dorm_id, new_dorm_id)
    if migrated:
        notify_dorm_change(old_dorm_id)
        notify_dorm_change(new_dorm_id)
    return migrated

def _set_dorm_expected_members_sync(dorm_id: int, expected_members: int) -> bool:
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE dorms
            SET expected_members = ?, updated_at = CURRENT_TIMESTAMP
            WHERE dorm_id = ? AND status = 'setup';
        """, (expected_members, dorm_id))
        conn.commit()
        return cursor.rowcount == 1

async def set_dorm_expected_members(dorm_id: int, expected_members: int) -> bool:
    ok = await asyncio.to_thread(_set_dorm_expected_members_sync, dorm_id, expected_members)
    if ok:
        notify_dorm_change(dorm_id)
    return ok

def _set_dorm_team_size_sync(dorm_id: int, team_size: int) -> bool:
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE dorms
            SET cleaners_per_week = ?, updated_at = CURRENT_TIMESTAMP
            WHERE dorm_id = ? AND status = 'setup';
        """, (team_size, dorm_id))
        conn.commit()
        return cursor.rowcount == 1

async def set_dorm_team_size(dorm_id: int, team_size: int) -> bool:
    ok = await asyncio.to_thread(_set_dorm_team_size_sync, dorm_id, team_size)
    if ok:
        notify_dorm_change(dorm_id)
    return ok

def _activate_dorm_if_ready_sync(
    dorm_id: int,
    start_date: str,
    team_size: int,
    expected_members: int
) -> bool:
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE dorms
            SET status = 'active',
                start_date = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE dorm_id = ?
              AND status = 'setup'
              AND cleaners_per_week = ?
              AND expected_members = ?
              AND expected_members > 0
              AND expected_members = (
                  SELECT COUNT(*) FROM dorm_members WHERE dorm_id = ?
              )
              AND expected_members = (
                  SELECT COUNT(*)
                  FROM dorm_members AS members
                  JOIN users ON users.user_id = members.user_id
                  WHERE members.dorm_id = ? AND users.chat_id IS NOT NULL
              );
        """, (start_date, dorm_id, team_size, expected_members, dorm_id, dorm_id))
        conn.commit()
        return cursor.rowcount == 1

async def activate_dorm_if_ready(
    dorm_id: int,
    start_date: str,
    team_size: int,
    expected_members: int
) -> bool:
    """Activate a setup dorm once its expected roster is fully registered and connected."""
    ok = await asyncio.to_thread(
        _activate_dorm_if_ready_sync, dorm_id, start_date, team_size, expected_members
    )
    if ok:
        notify_dorm_change(dorm_id)
    return ok

def _resolve_ai_target_dorm_id(conn: Any, dorm_id: int) -> int:
    """Resolve legacy/zero aliases to canonical dorm_id when targeting dorms.ai_api_key."""
    cursor = conn.cursor()
    cursor.execute("SELECT dorm_id FROM dorms WHERE dorm_id = ?", (dorm_id,))
    if cursor.fetchone():
        return dorm_id
    if dorm_id in (-2378440774, 2378440774, 0):
        dorm = _get_dorm_sync(dorm_id)
        if dorm and dorm.get("dorm_id"):
            return int(dorm["dorm_id"])
    return dorm_id

def _set_dorm_ai_key_sync(dorm_id: int, api_key: Optional[str]) -> None:
    with _get_connection() as conn:
        target_id = _resolve_ai_target_dorm_id(conn, dorm_id)
        conn.execute("UPDATE dorms SET ai_api_key = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (api_key, target_id))
        conn.commit()

async def set_dorm_ai_key(dorm_id: int, api_key: Optional[str]) -> None:
    await asyncio.to_thread(_set_dorm_ai_key_sync, dorm_id, api_key)

def _get_dorm_ai_key_sync(dorm_id: int) -> Optional[str]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        target_id = _resolve_ai_target_dorm_id(conn, dorm_id)
        cursor.execute("SELECT ai_api_key FROM dorms WHERE dorm_id = ?", (target_id,))
        row = cursor.fetchone()
        if row and row["ai_api_key"]:
            return row["ai_api_key"].strip()
        return None

async def get_dorm_ai_key(dorm_id: int) -> Optional[str]:
    return await asyncio.to_thread(_get_dorm_ai_key_sync, dorm_id)

# ---------------------------------------------------------------------------
# User & Member Management Operations
# ---------------------------------------------------------------------------
def _sanitize_private_chat_id(chat_id: Optional[int]) -> Optional[int]:
    """Only private Telegram chat IDs (> 0) are valid for direct messaging."""
    if isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id > 0:
        return chat_id
    return None

def _normalize_telegram_username(username: Optional[str]) -> Optional[str]:
    if not isinstance(username, str):
        return None
    clean = username.strip().lstrip("@")
    return clean or None

def _upsert_user_sync(user_id: int, name: str, chat_id: Optional[int], username: Optional[str]) -> None:
    chat_id = _sanitize_private_chat_id(chat_id)
    username = _normalize_telegram_username(username)
    with _get_connection() as conn:
        conn.execute("""
            INSERT INTO users (user_id, name, chat_id, username, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                name = excluded.name,
                chat_id = COALESCE(excluded.chat_id, users.chat_id),
                username = excluded.username,
                updated_at = CURRENT_TIMESTAMP;
        """, (user_id, name, chat_id, username))
        # Also sync chat_id and username to any dorm_members records for this user
        if chat_id is not None:
            conn.execute("UPDATE dorm_members SET chat_id = ? WHERE user_id = ?", (chat_id, user_id))
        conn.execute("UPDATE dorm_members SET username = ? WHERE user_id = ?", (username, user_id))
        conn.commit()

async def upsert_user(user_id: int, name: str, chat_id: Optional[int] = None, username: Optional[str] = None) -> None:
    await asyncio.to_thread(_upsert_user_sync, user_id, name, chat_id, username)

def _sync_telegram_profile_sync(
    user_id: int,
    fallback_name: str,
    chat_id: Optional[int],
    username: Optional[str]
) -> None:
    name = fallback_name.strip() if isinstance(fallback_name, str) else ""
    if not name:
        name = f"User {user_id}"
    chat_id = _sanitize_private_chat_id(chat_id)
    username = _normalize_telegram_username(username)
    with _get_connection() as conn:
        conn.execute("""
            INSERT INTO users (user_id, name, chat_id, username, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id = COALESCE(excluded.chat_id, users.chat_id),
                username = excluded.username,
                updated_at = CURRENT_TIMESTAMP;
        """, (user_id, name, chat_id, username))
        if chat_id is not None:
            conn.execute("UPDATE dorm_members SET chat_id = ? WHERE user_id = ?", (chat_id, user_id))
        conn.execute("UPDATE dorm_members SET username = ? WHERE user_id = ?", (username, user_id))
        conn.commit()

async def sync_telegram_profile(
    user_id: int,
    fallback_name: str,
    chat_id: Optional[int] = None,
    username: Optional[str] = None
) -> None:
    await asyncio.to_thread(_sync_telegram_profile_sync, user_id, fallback_name, chat_id, username)

def _update_member_name_sync(user_id: int, new_name: str, dorm_id: Optional[int] = None) -> None:
    with _get_connection() as conn:
        conn.execute("UPDATE users SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (new_name, user_id))
        if dorm_id:
            conn.execute("UPDATE dorm_members SET name = ? WHERE user_id = ? AND dorm_id = ?", (new_name, user_id, dorm_id))
        else:
            conn.execute("UPDATE dorm_members SET name = ? WHERE user_id = ?", (new_name, user_id))
        conn.commit()

async def update_member_name(user_id: int, new_name: str, dorm_id: Optional[int] = None) -> None:
    await asyncio.to_thread(_update_member_name_sync, user_id, new_name, dorm_id)
    if dorm_id:
        notify_dorm_change(dorm_id)
    else:
        for d in await get_user_dorms(user_id):
            notify_dorm_change(d.get("dorm_id"))

def _get_user_chat_id_sync(user_id: int) -> Optional[int]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row and row["chat_id"] and row["chat_id"] > 0:
            return row["chat_id"]
        return None

async def get_user_chat_id(user_id: int) -> Optional[int]:
    return await asyncio.to_thread(_get_user_chat_id_sync, user_id)

def _add_dorm_member_sync(
    dorm_id: int,
    user_id: int,
    name: str,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    is_admin: int = 0
) -> Tuple[bool, str]:
    if not isinstance(name, str) or not name.strip():
        name = "Dorm Member"
    else:
        name = name.strip()
    if not isinstance(username, str):
        username = None
    elif username.strip():
        username = username.strip().lstrip("@")
    else:
        username = None
    chat_id = _sanitize_private_chat_id(chat_id)
    with _get_connection() as conn:
        cursor = conn.cursor()
        # Enforce strict single-dorm membership:
        # Check if user is already an active member of another active dorm
        cursor.execute("""
            SELECT d.dorm_id, d.dorm_name
            FROM dorm_members dm
            JOIN dorms d ON dm.dorm_id = d.dorm_id
            WHERE dm.user_id = ? AND dm.dorm_id != ? AND d.status IN ('active', 'setup');
        """, (user_id, dorm_id))
        existing = cursor.fetchone()
        if existing:
            return False, f"You are already a member of {existing['dorm_name']}."

        # First upsert into global users table
        conn.execute("""
            INSERT INTO users (user_id, name, chat_id, username, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                name = excluded.name,
                chat_id = COALESCE(excluded.chat_id, users.chat_id),
                username = COALESCE(excluded.username, users.username),
                updated_at = CURRENT_TIMESTAMP;
        """, (user_id, name, chat_id, username))

        # Check existing chat_id from users table if not passed
        if not chat_id:
            c = conn.cursor()
            c.execute("SELECT chat_id FROM users WHERE user_id = ?", (user_id,))
            r = c.fetchone()
            if r and r["chat_id"]:
                chat_id = r["chat_id"]

        # Insert or update in dorm_members
        conn.execute("""
            INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, username, is_admin, joined_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(dorm_id, user_id) DO UPDATE SET
                name = excluded.name,
                chat_id = COALESCE(excluded.chat_id, dorm_members.chat_id),
                username = COALESCE(excluded.username, dorm_members.username),
                is_admin = CASE WHEN excluded.is_admin = 1 THEN 1 ELSE dorm_members.is_admin END;
        """, (dorm_id, user_id, name, chat_id, username, is_admin))
        conn.commit()
        return True, "Success"

async def add_dorm_member(
    dorm_id: int,
    user_id: int,
    name: str,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    is_admin: int = 0
) -> Tuple[bool, str]:
    ok, msg = await asyncio.to_thread(_add_dorm_member_sync, dorm_id, user_id, name, chat_id, username, is_admin)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, msg

def _remove_dorm_member_sync(dorm_id: int, user_id: int) -> None:
    with _get_connection() as conn:
        conn.execute("DELETE FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, user_id))
        conn.commit()

async def remove_dorm_member(dorm_id: int, user_id: int) -> None:
    await asyncio.to_thread(_remove_dorm_member_sync, dorm_id, user_id)
    notify_dorm_change(dorm_id)

def _leave_dorm_sync(dorm_id: int, user_id: int) -> Tuple[bool, str]:
    """Cleanly remove a member from a dorm with duty checks and pair maintenance."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, user_id))
        member = cursor.fetchone()
        if not member:
            return False, "You are not a member of this dorm."

        cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (dorm_id,))
        dorm = cursor.fetchone()
        dorm_name = dorm["dorm_name"] if dorm else "Dorm"

        # Check if user is currently scheduled for cleaning duty this week
        cursor.execute("""
            SELECT * FROM weeks 
            WHERE dorm_id = ? AND (cleaner1_id = ? OR cleaner2_id = ? OR cleaner3_id = ?) 
              AND final_status = 'pending'
            ORDER BY week_start DESC LIMIT 1;
        """, (dorm_id, user_id, user_id, user_id))
        active_week = cursor.fetchone()
        if active_week:
            return False, "You cannot leave while scheduled on duty this week. Complete cleaning or swap duty (/swap) first."

        # Delete member from dorm_members
        conn.execute("DELETE FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, user_id))

        # Check remaining members
        cursor.execute("SELECT * FROM dorm_members WHERE dorm_id = ? ORDER BY joined_at ASC", (dorm_id,))
        remaining = cursor.fetchall()

        if not remaining:
            conn.execute("UPDATE dorms SET status = 'inactive', updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (dorm_id,))
        elif member["is_admin"] == 1:
            cursor.execute("SELECT * FROM dorm_members WHERE dorm_id = ? AND is_admin = 1", (dorm_id,))
            has_other_admin = cursor.fetchone()
            if not has_other_admin:
                new_admin_id = remaining[0]["user_id"]
                conn.execute("UPDATE dorm_members SET is_admin = 1 WHERE dorm_id = ? AND user_id = ?", (dorm_id, new_admin_id))
                conn.execute("UPDATE dorms SET admin_id = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?", (new_admin_id, dorm_id))

        # Cleanup dorm_pairs
        cursor.execute("SELECT * FROM dorm_pairs WHERE dorm_id = ? AND (cleaner1_id = ? OR cleaner2_id = ? OR cleaner3_id = ?)", (dorm_id, user_id, user_id, user_id))
        for p in cursor.fetchall():
            p_num = p["pair_number"]
            c1 = p["cleaner1_id"] if p["cleaner1_id"] != user_id else 0
            c2 = p["cleaner2_id"] if p["cleaner2_id"] != user_id else 0
            c3 = p.get("cleaner3_id", 0) if p.get("cleaner3_id", 0) != user_id else 0
            if c1 == 0 and c2 == 0 and c3 == 0:
                conn.execute("DELETE FROM dorm_pairs WHERE dorm_id = ? AND pair_number = ?", (dorm_id, p_num))
            else:
                conn.execute("UPDATE dorm_pairs SET cleaner1_id = ?, cleaner2_id = ?, cleaner3_id = ? WHERE dorm_id = ? AND pair_number = ?", (c1, c2, c3, dorm_id, p_num))

        conn.commit()
        return True, f"Successfully left {dorm_name}."

async def leave_dorm(dorm_id: int, user_id: int) -> Tuple[bool, str]:
    ok, msg = await asyncio.to_thread(_leave_dorm_sync, dorm_id, user_id)
    if ok:
        notify_dorm_change(dorm_id)
    return ok, msg

def _get_dorm_members_sync(dorm_id: int) -> List[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dm.dorm_id, dm.user_id, dm.name, dm.chat_id, 
                   COALESCE(dm.username, u.username) AS username, 
                   dm.is_admin, dm.pair_number, dm.joined_at
            FROM dorm_members dm
            LEFT JOIN users u ON dm.user_id = u.user_id
            WHERE dm.dorm_id = ?
            ORDER BY dm.joined_at ASC
        """, (dorm_id,))
        rows = cursor.fetchall()
        if rows:
            return [dict(r) for r in rows]
        if dorm_id in (default_gid, getattr(config, "GROUP_ID", 0), 0):
            _seed_default_dorm_sync()
            cursor.execute("""
                SELECT dm.dorm_id, dm.user_id, dm.name, dm.chat_id, 
                       COALESCE(dm.username, u.username) AS username, 
                       dm.is_admin, dm.pair_number, dm.joined_at
                FROM dorm_members dm
                LEFT JOIN users u ON dm.user_id = u.user_id
                WHERE dm.dorm_id = ?
                ORDER BY dm.joined_at ASC
            """, (dorm_id,))
            return [dict(r) for r in cursor.fetchall()]
        return []

async def get_dorm_members(dorm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_dorm_members_sync, resolved_id)

def _get_dorm_member_sync(dorm_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dm.dorm_id, dm.user_id, dm.name, dm.chat_id, 
                   COALESCE(dm.username, u.username) AS username, 
                   dm.is_admin, dm.pair_number, dm.joined_at
            FROM dorm_members dm
            LEFT JOIN users u ON dm.user_id = u.user_id
            WHERE dm.dorm_id = ? AND dm.user_id = ?
        """, (dorm_id, user_id))
        row = cursor.fetchone()
        if row:
            return dict(row)

        if (dorm_id in (default_gid, getattr(config, "GROUP_ID", 0), 0)) and config.is_member(user_id):
            cm = config.get_member(user_id)
            if cm:
                _seed_default_dorm_sync()
                cursor.execute("""
                    SELECT dm.dorm_id, dm.user_id, dm.name, dm.chat_id, 
                           COALESCE(dm.username, u.username) AS username, 
                           dm.is_admin, dm.pair_number, dm.joined_at
                    FROM dorm_members dm
                    LEFT JOIN users u ON dm.user_id = u.user_id
                    WHERE dm.dorm_id = ? AND dm.user_id = ?
                """, (dorm_id, user_id))
                row = cursor.fetchone()
                if row:
                    return dict(row)
                return {
                    "dorm_id": dorm_id,
                    "user_id": cm.user_id,
                    "name": cm.name,
                    "is_admin": 1 if cm.user_id == config.ADMIN_ID else 0,
                    "pair_number": None,
                    "chat_id": cm.user_id,
                    "username": None
                }
        return None

async def get_dorm_member(dorm_id: Optional[int], user_id: int) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_dorm_member_sync, resolved_id, user_id)

def _get_dorm_member_by_name_sync(dorm_id: int, name: str) -> Optional[Dict[str, Any]]:
    target_norm = name.strip().lower()
    if target_norm in ("hasan", "hassen", "hasen"):
        target_norm = "hassan"

    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM dorm_members WHERE dorm_id = ?", (dorm_id,))
        for row in cursor.fetchall():
            row_norm = row["name"].strip().lower()
            if row_norm in ("hasan", "hassen", "hasen"):
                row_norm = "hassan"
            if row_norm == target_norm:
                return dict(row)
        return None

async def get_dorm_member_by_name(dorm_id: Optional[int], name: str) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_dorm_member_by_name_sync, resolved_id, name)

def _get_user_dorms_sync(user_id: int, include_setup: bool = False) -> List[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", 0) or getattr(config, "GROUP_ID", 0) or -1002378440774
    status_clause = "d.status IN ('active', 'setup')" if include_setup else "d.status = 'active'"
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT d.*, m.is_admin AS user_is_admin, m.name AS member_name
            FROM dorms d
            JOIN dorm_members m ON d.dorm_id = m.dorm_id
            WHERE m.user_id = ? AND {status_clause}
            ORDER BY CASE WHEN d.status = 'active' THEN 0 ELSE 1 END,
                     CASE WHEN d.dorm_id = ? THEN 0 ELSE 1 END,
                     d.created_at ASC, d.dorm_id ASC;
        """, (user_id, default_gid))
        return [dict(r) for r in cursor.fetchall()]

async def get_user_dorms(user_id: int, include_setup: bool = False) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_user_dorms_sync, user_id, include_setup)

async def resolve_dorm_for_user(user_id: int) -> Optional[int]:
    """Return the user's primary active dorm_id, or None when unresolved."""
    user_dorms = await get_user_dorms(user_id)
    if not user_dorms:
        return None
    if len(user_dorms) == 1:
        return user_dorms[0]["dorm_id"]
    primary_ids = {gid for gid in (getattr(config, "DEFAULT_GROUP_ID", 0), getattr(config, "GROUP_ID", 0), -1002378440774) if gid}
    for d in user_dorms:
        if d["dorm_id"] in primary_ids:
            return d["dorm_id"]
    scheduled = [d for d in user_dorms if await get_dorm_pairs(d["dorm_id"])]
    if len(scheduled) == 1:
        return scheduled[0]["dorm_id"]
    mintesnot_candidates = []
    for d in (scheduled or user_dorms):
        members = await get_dorm_members(d["dorm_id"])
        if d.get("dorm_name") == "Dorm Cleaning Schedule" or any(
            m.get("user_id") == 6163528558 or (m.get("name") or "").strip().lower() == "mintesnot"
            for m in members
        ):
            mintesnot_candidates.append((len(members), d["dorm_id"]))
    if mintesnot_candidates:
        mintesnot_candidates.sort(key=lambda item: (-item[0], item[1]))
        return mintesnot_candidates[0][1]
    return None

# ---------------------------------------------------------------------------
# Pairs Management Operations
# ---------------------------------------------------------------------------
def _set_dorm_pairs_sync(dorm_id: int, pairs: List[Any]) -> None:
    with _get_connection() as conn:
        conn.execute("DELETE FROM dorm_pairs WHERE dorm_id = ?", (dorm_id,))
        for idx, p in enumerate(pairs, start=1):
            c1 = p[0] if len(p) > 0 else 0
            c2 = p[1] if len(p) > 1 else 0
            c3 = p[2] if len(p) > 2 else 0
            conn.execute("""
                INSERT INTO dorm_pairs (dorm_id, pair_number, cleaner1_id, cleaner2_id, cleaner3_id)
                VALUES (?, ?, ?, ?, ?);
            """, (dorm_id, idx, c1, c2, c3))
            active_ids = [uid for uid in (c1, c2, c3) if uid]
            if active_ids:
                qmarks = ",".join("?" for _ in active_ids)
                conn.execute(f"UPDATE dorm_members SET pair_number = ? WHERE dorm_id = ? AND user_id IN ({qmarks})", (idx, dorm_id, *active_ids))
        conn.commit()

async def set_dorm_pairs(dorm_id: int, pairs: List[Any]) -> None:
    await asyncio.to_thread(_set_dorm_pairs_sync, dorm_id, pairs)
    notify_dorm_change(dorm_id)

def _get_dorm_pairs_sync(dorm_id: int) -> List[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM dorm_pairs WHERE dorm_id = ? ORDER BY pair_number ASC", (dorm_id,))
        rows = cursor.fetchall()
        if rows:
            return [dict(r) for r in rows]
        if dorm_id in (default_gid, getattr(config, "GROUP_ID", 0), 0):
            _seed_default_dorm_sync()
            cursor.execute("SELECT * FROM dorm_pairs WHERE dorm_id = ? ORDER BY pair_number ASC", (dorm_id,))
            rows = cursor.fetchall()
            if rows:
                return [dict(r) for r in rows]
        _reconstruct_dorm_pairs_for_dorm_sync(conn, dorm_id)
        conn.commit()
        cursor.execute("SELECT * FROM dorm_pairs WHERE dorm_id = ? ORDER BY pair_number ASC", (dorm_id,))
        return [dict(r) for r in cursor.fetchall()]

async def get_dorm_pairs(dorm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_dorm_pairs_sync, resolved_id)

def _auto_generate_dorm_pairs_sync(dorm_id: int) -> List[Tuple[int, ...]]:
    """Automatically group registered dorm members into 1, 2, or 3 cleaners per week based on dorm settings."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM dorm_members WHERE dorm_id = ? ORDER BY joined_at ASC", (dorm_id,))
        members = [r["user_id"] for r in cursor.fetchall()]
        cursor.execute("SELECT cleaners_per_week FROM dorms WHERE dorm_id = ?", (dorm_id,))
        d_row = cursor.fetchone()
        team_size = d_row["cleaners_per_week"] if (d_row and d_row["cleaners_per_week"]) else 2

    if not members:
        return []

    if team_size not in (1, 2, 3):
        team_size = 2

    if len(members) < team_size:
        team_size = max(1, len(members))

    teams: List[Tuple[int, ...]] = []
    if team_size == 1:
        for u in members:
            teams.append((u, 0, 0))
    elif team_size == 2:
        if len(members) % 2 != 0:
            if len(members) == 3:
                teams.append((members[0], members[1], members[2]))
            else:
                for i in range(0, len(members) - 3, 2):
                    teams.append((members[i], members[i + 1], 0))
                teams.append((members[-3], members[-2], members[-1]))
        else:
            for i in range(0, len(members), 2):
                teams.append((members[i], members[i + 1], 0))
    elif team_size == 3:
        for i in range(0, len(members), 3):
            chunk = members[i:i+3]
            if len(chunk) == 3:
                teams.append((chunk[0], chunk[1], chunk[2]))
            elif len(chunk) == 2:
                teams.append((chunk[0], chunk[1], 0))
            elif len(chunk) == 1:
                teams.append((chunk[0], 0, 0))

    _set_dorm_pairs_sync(dorm_id, teams)
    return teams

async def auto_generate_dorm_pairs(dorm_id: int) -> List[Tuple[int, ...]]:
    teams = await asyncio.to_thread(_auto_generate_dorm_pairs_sync, dorm_id)
    notify_dorm_change(dorm_id)
    return teams

def _rebalance_dorm_pairs_for_new_member_sync(dorm_id: int, new_user_id: int) -> List[Tuple[int, int, int]]:
    """
    Slot a newly added roommate into an already-configured dorm's rotation pairs
    without altering existing pairs' relative order or past/current week records.
    Also keeps expected_members synced so new members can stay connected smoothly.
    """
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT cleaners_per_week, expected_members, status FROM dorms WHERE dorm_id = ?", (dorm_id,))
        d_row = cursor.fetchone()
        if not d_row:
            return []
        team_size = int(d_row["cleaners_per_week"] or 2)
        if team_size not in (1, 2, 3):
            team_size = 2
        expected_members = d_row["expected_members"]

        cursor.execute("SELECT COUNT(*) AS cnt FROM dorm_members WHERE dorm_id = ?", (dorm_id,))
        member_count = int(cursor.fetchone()["cnt"] or 0)
        if expected_members is not None and member_count > int(expected_members):
            conn.execute(
                "UPDATE dorms SET expected_members = ?, updated_at = CURRENT_TIMESTAMP WHERE dorm_id = ?",
                (member_count, dorm_id),
            )

        cursor.execute(
            "SELECT pair_number, cleaner1_id, cleaner2_id, cleaner3_id FROM dorm_pairs WHERE dorm_id = ? ORDER BY pair_number ASC",
            (dorm_id,),
        )
        pair_rows = [dict(r) for r in cursor.fetchall()]

    if not pair_rows:
        return _auto_generate_dorm_pairs_sync(dorm_id)

    teams: List[List[int]] = []
    already_present = False
    for r in pair_rows:
        c1 = int(r.get("cleaner1_id") or 0)
        c2 = int(r.get("cleaner2_id") or 0)
        c3 = int(r.get("cleaner3_id") or 0)
        if new_user_id in (c1, c2, c3):
            already_present = True
        teams.append([c1, c2, c3])

    if already_present:
        return [(t[0], t[1], t[2]) for t in teams]

    inserted = False
    if team_size == 1:
        # Fill any vacant 1-slot first, otherwise append cleanly at the end of rotation
        for t in teams:
            if t[0] == 0:
                t[0] = new_user_id
                inserted = True
                break
        if not inserted:
            teams.append([new_user_id, 0, 0])
    elif team_size == 2:
        # 1. Fill any existing incomplete 1-person slot
        for t in teams:
            if t[0] == 0:
                t[0] = new_user_id
                inserted = True
                break
            if t[1] == 0:
                t[1] = new_user_id
                inserted = True
                break
        # 2. If a remainder 3-person team exists, split (c1, c2, c3) + new -> (c1, c2) & (c3, new)
        if not inserted:
            for idx, t in enumerate(teams):
                if t[2] != 0:
                    c3 = t[2]
                    t[2] = 0
                    teams.insert(idx + 1, [c3, new_user_id, 0])
                    inserted = True
                    break
        # 3. Otherwise attach as 3rd cleaner on the final team (same convention as auto-generate for odd sizes)
        if not inserted:
            if len(teams[-1]) >= 3 and teams[-1][2] == 0:
                teams[-1][2] = new_user_id
            else:
                teams.append([new_user_id, 0, 0])
    else:  # team_size == 3
        for t in teams:
            if t[0] == 0:
                t[0] = new_user_id
                inserted = True
                break
            if t[1] == 0:
                t[1] = new_user_id
                inserted = True
                break
            if t[2] == 0:
                t[2] = new_user_id
                inserted = True
                break
        if not inserted:
            teams.append([new_user_id, 0, 0])

    result = [(t[0], t[1], t[2]) for t in teams]
    _set_dorm_pairs_sync(dorm_id, result)
    return result

async def rebalance_dorm_pairs_for_new_member(dorm_id: int, new_user_id: int) -> List[Tuple[int, int, int]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    teams = await asyncio.to_thread(_rebalance_dorm_pairs_for_new_member_sync, resolved_id, new_user_id)
    notify_dorm_change(resolved_id)
    return teams

async def open_dorm_late_join(dorm_id: int, hours: int = 24) -> str:
    """Open an active dorm's invite link for new roommates for `hours` hours."""
    resolved_id = _resolve_dorm_id(dorm_id)
    until = (config.get_current_time() + timedelta(hours=max(1, hours))).isoformat()
    await set_setting(f"late_join_until_{resolved_id}", until)
    return until

async def close_dorm_late_join(dorm_id: int) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await set_setting(f"late_join_until_{resolved_id}", "")

async def is_dorm_late_join_open(dorm_id: int) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    val = (await get_setting(f"late_join_until_{resolved_id}") or "").strip()
    if not val:
        return False
    if val == "open":
        return True
    try:
        until_dt = datetime.fromisoformat(val)
        if until_dt.tzinfo is None:
            until_dt = until_dt.replace(tzinfo=config.TIMEZONE)
        return config.get_current_time() < until_dt
    except ValueError:
        return False

# ---------------------------------------------------------------------------
# Week Duty Operations (Scoped to dorm_id)
# ---------------------------------------------------------------------------
def _get_or_create_week_sync(
    week_start: str,
    week_number: int,
    cleaner1_id: int,
    cleaner2_id: int,
    eligible_approver_ids: List[int],
    dorm_id: int = 0,
    cleaner3_id: int = 0
) -> Dict[str, Any]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM weeks WHERE dorm_id = ? AND week_start = ?", (dorm_id, week_start))
        row = cursor.fetchone()
        if row:
            return dict(row)

        # Pick approver at random from eligible members
        approver_id = random.choice(eligible_approver_ids) if eligible_approver_ids else cleaner1_id
        cursor.execute("""
            INSERT INTO weeks (
                dorm_id, week_start, week_number, cleaner1_id, cleaner2_id, cleaner3_id, approver_id, final_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending');
        """, (dorm_id, week_start, week_number, cleaner1_id, cleaner2_id, cleaner3_id, approver_id))
        conn.commit()

        cursor.execute("SELECT * FROM weeks WHERE dorm_id = ? AND week_start = ?", (dorm_id, week_start))
        return dict(cursor.fetchone())

async def get_or_create_week(
    week_start: str,
    week_number: int,
    cleaner1_id: int,
    cleaner2_id: int,
    eligible_approver_ids: List[int],
    dorm_id: Optional[int] = None,
    cleaner3_id: int = 0
) -> Dict[str, Any]:
    resolved_id = _resolve_dorm_id(dorm_id)
    existed = await get_week(week_start, dorm_id=resolved_id) is not None
    week = await asyncio.to_thread(
        _get_or_create_week_sync, week_start, week_number, cleaner1_id, cleaner2_id, eligible_approver_ids, resolved_id, cleaner3_id
    )
    if not existed:
        notify_dorm_change(resolved_id)
    return week

def _set_week_approver_sync(week_start: str, approver_id: int, dorm_id: int = 0) -> bool:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET approver_id = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (approver_id, week_start, target_id, target_id, default_gid))
        conn.commit()
        return cursor.rowcount == 1

async def set_week_approver(week_start: str, approver_id: int, dorm_id: Optional[int] = None) -> bool:
    """Assign or update the approver for an existing week record."""
    resolved_id = _resolve_dorm_id(dorm_id)
    updated = await asyncio.to_thread(_set_week_approver_sync, week_start, approver_id, resolved_id)
    if updated:
        notify_dorm_change(resolved_id)
    return updated

async def ensure_active_week(
    dorm: Optional[Dict[str, Any]],
    pairs: List[Dict[str, Any]],
    members: List[Dict[str, Any]],
    week_info: Any,
) -> Optional[Dict[str, Any]]:
    """Return the active week's DB record, creating it with an eligible approver if it does not exist yet."""
    if not dorm or not week_info or getattr(week_info, "week_number", 0) < 1:
        return None
    dorm_id = dorm["dorm_id"]
    existing = await get_week(week_info.week_start, dorm_id=dorm_id)
    if existing and existing.get("approver_id"):
        return existing
    if not pairs or not members:
        return existing

    cleaner_ids = set(getattr(week_info, "cleaner_ids", ()) or ())
    eligible_approver_ids = [
        m["user_id"] for m in members
        if m.get("user_id") and m["user_id"] not in cleaner_ids
    ]
    if not eligible_approver_ids:
        eligible_approver_ids = [week_info.cleaner1_id] if getattr(week_info, "cleaner1_id", 0) else []
    if not eligible_approver_ids:
        return existing

    if not existing:
        return await get_or_create_week(
            week_start=week_info.week_start,
            week_number=week_info.week_number,
            cleaner1_id=week_info.cleaner1_id,
            cleaner2_id=week_info.cleaner2_id,
            eligible_approver_ids=eligible_approver_ids,
            dorm_id=dorm_id,
            cleaner3_id=getattr(week_info, "cleaner3_id", 0),
        )

    chosen_id = random.choice(eligible_approver_ids)
    await set_week_approver(week_info.week_start, chosen_id, dorm_id=dorm_id)
    return await get_week(week_info.week_start, dorm_id=dorm_id)

def _get_week_sync(week_start: str, dorm_id: int = 0) -> Optional[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM weeks
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (week_start, target_id, target_id, default_gid))
        row = cursor.fetchone()
        return dict(row) if row else None

async def get_week(week_start: str, dorm_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_week_sync, week_start, resolved_id)

def _mark_announced_sync(week_start: str, dorm_id: int = 0) -> None:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        conn.execute("""
            UPDATE weeks
            SET announced = 1,
                announced_at = ?,
                announcement_claimed_at = NULL,
                reminder_sent_at = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (now_iso, now_iso, week_start, target_id, target_id, default_gid))
        conn.commit()

async def mark_announced(week_start: str, dorm_id: Optional[int] = None) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_mark_announced_sync, week_start, resolved_id)

def _claim_week_announcement_sync(week_start: str, dorm_id: int = 0) -> bool:
    now = config.get_current_time()
    claim_expiry = (now - timedelta(minutes=10)).isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET announcement_claimed_at = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND announced = 0
              AND final_status = 'pending'
              AND COALESCE(done_reported, 0) = 0
              AND (photo_status IS NULL OR photo_status IN ('', 'none'))
              AND (
                  announcement_claimed_at IS NULL
                  OR announcement_claimed_at < ?
              );
        """, (now.isoformat(), week_start, target_id, target_id, default_gid, claim_expiry))
        conn.commit()
        return cursor.rowcount == 1

async def claim_week_announcement(week_start: str, dorm_id: Optional[int] = None) -> bool:
    """Atomically claim an unannounced week; abandoned claims expire after ten minutes."""
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_claim_week_announcement_sync, week_start, resolved_id)

def _mark_reminder_sent_sync(week_start: str, dorm_id: int = 0) -> None:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        conn.execute("""
            UPDATE weeks
            SET reminder_sent = 1, reminder_sent_at = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (now_iso, week_start, target_id, target_id, default_gid))
        conn.commit()

async def mark_reminder_sent(week_start: str, dorm_id: Optional[int] = None) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_mark_reminder_sent_sync, week_start, resolved_id)

def _claim_week_reminder_sync(
    week_start: str,
    dorm_id: int = 0,
    interval_hours: int = 6
) -> bool:
    now = config.get_current_time()
    interval_start = (now - timedelta(hours=interval_hours)).isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET reminder_sent = 1, reminder_sent_at = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND announced = 1
              AND final_status = 'pending'
              AND photo_status IN ('none', 'rejected')
              AND done_reported = 0
              AND COALESCE(reminder_sent_at, announced_at) <= ?;
        """, (
            now.isoformat(), week_start, target_id, target_id, default_gid, interval_start
        ))
        conn.commit()
        return cursor.rowcount == 1

async def claim_week_reminder(
    week_start: str,
    dorm_id: Optional[int] = None,
    interval_hours: int = 6
) -> bool:
    """Atomically claim a reminder only when the last one was at least interval_hours ago."""
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(
        _claim_week_reminder_sync, week_start, resolved_id, interval_hours
    )

def _claim_week_friday_prompt_sync(
    week_start: str,
    dorm_id: int,
    timeout_deadline: str
) -> bool:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET check_sent = 1,
                timeout_deadline = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status = 'submitted'
              AND check_sent = 0;
        """, (timeout_deadline, week_start, target_id, target_id, default_gid))
        conn.commit()
        return cursor.rowcount == 1

async def claim_week_friday_prompt(
    week_start: str,
    dorm_id: Optional[int],
    timeout_deadline: str
) -> bool:
    """Claim the one-time Friday reminder for an approver reviewing submitted proof."""
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(
        _claim_week_friday_prompt_sync, week_start, resolved_id, timeout_deadline
    )

def _mark_done_reported_sync(week_start: str, dorm_id: int = 0, user_id: Optional[int] = None) -> bool:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET done_reported = 1,
                done_reported_at = CASE
                    WHEN photo_status = 'rejected' THEN ?
                    ELSE COALESCE(done_reported_at, ?)
                END
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status IN ('none', 'rejected')
              AND (? IS NULL OR ? IN (cleaner1_id, cleaner2_id, cleaner3_id));
        """, (now_iso, now_iso, week_start, target_id, target_id, default_gid, user_id, user_id))
        conn.commit()
        return cursor.rowcount == 1

async def mark_done_reported(
    week_start: str,
    dorm_id: Optional[int] = None,
    user_id: Optional[int] = None
) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(_mark_done_reported_sync, week_start, resolved_id, user_id)
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _submit_photo_sync(week_start: str, file_id: str, user_id: int, dorm_id: int = 0) -> bool:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET photo_file_id = ?,
                photo_submitted_at = ?,
                photo_submitted_by = ?,
                photo_status = 'submitted',
                done_reported = 1,
                done_reported_at = COALESCE(done_reported_at, ?)
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status IN ('none', 'rejected')
              AND ? IN (cleaner1_id, cleaner2_id, cleaner3_id);
        """, (
            file_id, now_iso, user_id, now_iso, week_start,
            target_id, target_id, default_gid, user_id
        ))
        conn.commit()
        return cursor.rowcount == 1

async def submit_photo(week_start: str, file_id: str, user_id: int, dorm_id: Optional[int] = None) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(_submit_photo_sync, week_start, file_id, user_id, resolved_id)
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _resubmit_pending_photo_sync(week_start: str, file_id: str, user_id: int, dorm_id: int = 0) -> bool:
    """Update the pending proof photo when an assigned cleaner submits an updated photo before review."""
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET photo_file_id = ?,
                photo_submitted_at = ?,
                photo_submitted_by = ?,
                done_reported = 1,
                done_reported_at = COALESCE(done_reported_at, ?)
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status = 'submitted'
              AND ? IN (cleaner1_id, cleaner2_id, cleaner3_id);
        """, (
            file_id, now_iso, user_id, now_iso, week_start,
            target_id, target_id, default_gid, user_id
        ))
        conn.commit()
        return cursor.rowcount == 1

async def resubmit_pending_photo(week_start: str, file_id: str, user_id: int, dorm_id: Optional[int] = None) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(_resubmit_pending_photo_sync, week_start, file_id, user_id, resolved_id)
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _update_photo_status_sync(
    week_start: str,
    status: str,
    final_status: Optional[str] = None,
    dorm_id: int = 0,
    rating: Optional[int] = None,
    review_text: Optional[str] = None
) -> None:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        if final_status:
            conn.execute("""
                UPDATE weeks
                SET photo_status = ?,
                    final_status = ?,
                    rating = COALESCE(?, rating, 5),
                    review_text = COALESCE(?, review_text),
                    approver_final_decision = CASE WHEN ? = 'approved' THEN 'cleaned' ELSE approver_final_decision END,
                    approver_decided_at = ?
                WHERE week_start = ?
                  AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
            """, (
                status, final_status, rating, review_text, status, now_iso,
                week_start, target_id, target_id, default_gid
            ))
        else:
            conn.execute("""
                UPDATE weeks
                SET photo_status = ?
                WHERE week_start = ?
                  AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
            """, (status, week_start, target_id, target_id, default_gid))
        conn.commit()

async def update_photo_status(
    week_start: str,
    status: str,
    final_status: Optional[str] = None,
    dorm_id: Optional[int] = None,
    rating: Optional[int] = None,
    review_text: Optional[str] = None
) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_update_photo_status_sync, week_start, status, final_status, resolved_id, rating, review_text)
    notify_dorm_change(resolved_id)

def _early_cleaning_bonus(week_start: str, cleaned_at: Optional[Any], interval_weeks: int = 1) -> int:
    if not cleaned_at:
        return 0
    try:
        cleaned_time = cleaned_at if isinstance(cleaned_at, datetime) else datetime.fromisoformat(cleaned_at)
        if cleaned_time.tzinfo is None:
            cleaned_time = cleaned_time.replace(tzinfo=config.TIMEZONE)
        cleaned_day = cleaned_time.astimezone(config.TIMEZONE).date()
        day_offset = (cleaned_day - datetime.strptime(week_start, "%Y-%m-%d").date()).days
    except (TypeError, ValueError):
        logger.warning("Cannot calculate early-cleaning bonus for timestamp %r", cleaned_at)
        return 0
    interval = max(1, min(4, int(interval_weeks or 1)))
    if interval == 1:
        return max(0, 5 - day_offset) if 0 <= day_offset <= 4 else 0
    cycle_days = interval * 7 - 3  # Monday to final Friday inclusive span (0..cycle_days)
    if not (0 <= day_offset <= cycle_days):
        return 0
    return max(0, min(5, ((cycle_days - day_offset) * 5) // cycle_days))

def _approve_week_and_award_tokens_sync(
    week_start: str,
    dorm_id: int,
    rating: int,
    review_text: str,
    award_approver_bonus: bool = True
) -> Optional[Dict[str, int]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    now_iso = config.get_current_time().isoformat()
    stars = max(1, min(5, rating))
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM weeks
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (week_start, target_id, target_id, default_gid))
        week = cursor.fetchone()
        if not week or week["final_status"] != "pending" or week["photo_status"] != "submitted":
            return None

        cursor.execute("SELECT cycle_interval_weeks FROM dorms WHERE dorm_id = ?", (target_id,))
        d_row = cursor.fetchone()
        interval_weeks = int((d_row["cycle_interval_weeks"] if d_row and d_row["cycle_interval_weeks"] else 1))

        early_bonus = _early_cleaning_bonus(
            week_start,
            week["done_reported_at"] or week["photo_submitted_at"],
            interval_weeks=interval_weeks,
        )
        tokens_each = stars * 5 + early_bonus
        cursor.execute("""
            UPDATE weeks
            SET photo_status = 'approved',
                final_status = 'completed',
                rating = ?,
                review_text = ?,
                early_bonus = ?,
                approver_final_decision = 'cleaned',
                approver_decided_at = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status = 'submitted';
        """, (
            stars, review_text, early_bonus, now_iso, week_start,
            target_id, target_id, default_gid
        ))
        if cursor.rowcount != 1:
            return None

        cleaner_ids = [
            week["cleaner1_id"],
            week["cleaner2_id"],
            week["cleaner3_id"] if "cleaner3_id" in week.keys() else 0,
        ]
        for cleaner_id in cleaner_ids:
            if not cleaner_id:
                continue
            cursor.execute("""
                UPDATE dorm_members
                SET tsidat_balance = COALESCE(tsidat_balance, 0) + ?
                WHERE user_id = ?
                  AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
            """, (tokens_each, cleaner_id, target_id, target_id, default_gid))
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Cannot award cleaning tokens: member {cleaner_id} is missing from dorm {target_id}"
                )

        approver_id = week["approver_id"]
        approver_bonus = 5 if approver_id and award_approver_bonus else 0
        if approver_bonus:
            cursor.execute("""
                UPDATE dorm_members
                SET tsidat_balance = COALESCE(tsidat_balance, 0) + 5
                WHERE user_id = ?
                  AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
            """, (approver_id, target_id, target_id, default_gid))
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Cannot award approval tokens: member {approver_id} is missing from dorm {target_id}"
                )

        conn.commit()
        return {
            "tokens_each": tokens_each,
            "early_bonus": early_bonus,
            "approver_bonus": approver_bonus
        }

async def approve_week_and_award_tokens(
    week_start: str,
    dorm_id: int,
    rating: int,
    review_text: str,
    award_approver_bonus: bool = True
) -> Optional[Dict[str, int]]:
    """Approve a submitted photo and award rewards exactly once in one transaction."""
    resolved_id = _resolve_dorm_id(dorm_id)
    reward = await asyncio.to_thread(
        _approve_week_and_award_tokens_sync,
        week_start,
        resolved_id,
        rating,
        review_text,
        award_approver_bonus
    )
    if reward is not None:
        notify_dorm_change(resolved_id)
    return reward


def _revert_erroneous_auto_approval_sync(dorm_id: int, week_start: str) -> Optional[Dict[str, Any]]:
    """
    Revert a premature fallback auto-approval for a specific dorm/week once.
    Only acts when final_status='completed', photo_status='approved', and review_text
    matches the automated 3-star fallback text.
    """
    setting_key = f"reverted_auto_approve_{dorm_id}_{week_start}"
    auto_text = "Auto-approved at 3 stars after 24 hours without an approver decision."
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (setting_key,))
        flag_row = cursor.fetchone()
        if flag_row and flag_row["value"] == "1":
            return None

        cursor.execute(
            """
            SELECT * FROM weeks
            WHERE dorm_id = ?
              AND week_start = ?
              AND final_status = 'completed'
              AND photo_status = 'approved'
              AND review_text = ?;
            """,
            (dorm_id, week_start, auto_text),
        )
        week = cursor.fetchone()
        if not week:
            return None

        stars = int(week["rating"] or 3)
        early_bonus = int(week["early_bonus"] or 0)
        tokens_to_revert = stars * 5 + early_bonus

        cleaner_ids = [
            int(cid)
            for cid in (
                week["cleaner1_id"],
                week["cleaner2_id"],
                week["cleaner3_id"] if "cleaner3_id" in week.keys() else 0,
            )
            if cid
        ]
        cleaner_names: List[str] = []
        for cid in cleaner_ids:
            cursor.execute(
                "SELECT name, tsidat_balance FROM dorm_members WHERE dorm_id = ? AND user_id = ?",
                (dorm_id, cid),
            )
            m_row = cursor.fetchone()
            if m_row:
                cleaner_names.append(m_row["name"])
                new_bal = max(0, int(m_row["tsidat_balance"] or 0) - tokens_to_revert)
                cursor.execute(
                    "UPDATE dorm_members SET tsidat_balance = ? WHERE dorm_id = ? AND user_id = ?",
                    (new_bal, dorm_id, cid),
                )

        approver_name = "the approver"
        if week["approver_id"]:
            cursor.execute(
                "SELECT name FROM dorm_members WHERE dorm_id = ? AND user_id = ?",
                (dorm_id, week["approver_id"]),
            )
            a_row = cursor.fetchone()
            if a_row:
                approver_name = a_row["name"]

        cursor.execute("SELECT topic_id, dorm_name FROM dorms WHERE dorm_id = ?", (dorm_id,))
        d_row = cursor.fetchone()

        cursor.execute(
            """
            UPDATE weeks
            SET final_status = 'pending',
                photo_status = 'none',
                photo_file_id = NULL,
                photo_submitted_at = NULL,
                photo_submitted_by = NULL,
                done_reported = 0,
                done_reported_at = NULL,
                early_bonus = 0,
                rating = 5,
                review_text = NULL,
                approver_final_decision = NULL,
                approver_decided_at = NULL,
                timeout_deadline = NULL
            WHERE dorm_id = ? AND week_start = ? AND final_status = 'completed';
            """,
            (dorm_id, week_start),
        )
        cursor.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, '1', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
            """,
            (setting_key,),
        )
        conn.commit()
        return {
            "dorm_id": dorm_id,
            "dorm_name": (d_row["dorm_name"] if d_row else "Dorm"),
            "topic_id": (d_row["topic_id"] if d_row else None),
            "week_number": int(week["week_number"] or 0),
            "week_start": week_start,
            "cleaner_names": cleaner_names,
            "approver_name": approver_name,
            "tokens_reverted": tokens_to_revert,
        }


async def revert_erroneous_auto_approval(dorm_id: int, week_start: str) -> Optional[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    res = await asyncio.to_thread(_revert_erroneous_auto_approval_sync, resolved_id, week_start)
    if res is not None:
        notify_dorm_change(resolved_id)
    return res

def _reject_week_photo_sync(week_start: str, dorm_id: int) -> bool:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.execute("""
            UPDATE weeks
            SET photo_status = 'rejected',
                done_reported = 0,
                done_reported_at = NULL
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status = 'submitted';
        """, (week_start, target_id, target_id, default_gid))
        conn.commit()
        return cursor.rowcount == 1

async def reject_week_photo(week_start: str, dorm_id: int) -> bool:
    """Reject a currently submitted photo once, only while the week remains open."""
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(_reject_week_photo_sync, week_start, resolved_id)
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _set_check_sent_sync(week_start: str, timeout_deadline_iso: str, dorm_id: int = 0) -> None:
    with _get_connection() as conn:
        conn.execute("""
            UPDATE weeks
            SET check_sent = 1,
                timeout_deadline = ?
            WHERE dorm_id = ? AND week_start = ?;
        """, (timeout_deadline_iso, dorm_id, week_start))
        conn.commit()

async def set_check_sent(week_start: str, timeout_deadline_iso: str, dorm_id: Optional[int] = None) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_set_check_sent_sync, week_start, timeout_deadline_iso, resolved_id)

def _record_cleaner_response_sync(week_start: str, cleaner_id: int, answer: str, dorm_id: int = 0) -> None:
    now_iso = config.get_current_time().isoformat()
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT cleaner1_id, cleaner2_id, cleaner3_id FROM weeks WHERE dorm_id = ? AND week_start = ?", (dorm_id, week_start))
        row = cursor.fetchone()
        if not row:
            return

        if cleaner_id == row["cleaner1_id"]:
            col = "cleaner1_response"
        elif cleaner_id == row["cleaner2_id"]:
            col = "cleaner2_response"
        elif "cleaner3_id" in row.keys() and row["cleaner3_id"] and cleaner_id == row["cleaner3_id"]:
            col = "cleaner3_response"
        else:
            return

        conn.execute(f"""
            UPDATE weeks
            SET {col} = ?, cleaners_answered_at = ?
            WHERE dorm_id = ? AND week_start = ?;
        """, (answer, now_iso, dorm_id, week_start))
        conn.commit()

async def record_cleaner_response(week_start: str, cleaner_id: int, answer: str, dorm_id: Optional[int] = None) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_record_cleaner_response_sync, week_start, cleaner_id, answer, resolved_id)

def _record_approver_decision_sync(
    week_start: str,
    decision: str,
    final_status: str,
    dorm_id: int = 0,
    rating: Optional[int] = None,
    review_text: Optional[str] = None
) -> None:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        conn.execute("""
            UPDATE weeks
            SET approver_final_decision = ?,
                approver_decided_at = ?,
                final_status = ?,
                rating = COALESCE(?, rating, 5),
                review_text = COALESCE(?, review_text)
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (
            decision, now_iso, final_status, rating, review_text,
            week_start, target_id, target_id, default_gid
        ))
        conn.commit()

async def record_approver_decision(
    week_start: str,
    decision: str,
    final_status: str,
    dorm_id: Optional[int] = None,
    rating: Optional[int] = None,
    review_text: Optional[str] = None
) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_record_approver_decision_sync, week_start, decision, final_status, resolved_id, rating, review_text)
    notify_dorm_change(resolved_id)

def _mark_timeout_processed_sync(week_start: str, decision: str, final_status: str, dorm_id: int = 0) -> None:
    now_iso = config.get_current_time().isoformat()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        conn.execute("""
            UPDATE weeks
            SET timeout_processed = 1,
                approver_final_decision = ?,
                approver_decided_at = ?,
                final_status = ?
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (decision, now_iso, final_status, week_start, target_id, target_id, default_gid))
        conn.commit()

async def mark_timeout_processed(week_start: str, decision: str, final_status: str, dorm_id: Optional[int] = None) -> None:
    resolved_id = _resolve_dorm_id(dorm_id)
    await asyncio.to_thread(_mark_timeout_processed_sync, week_start, decision, final_status, resolved_id)

def _get_history_sync(limit: int = 8, dorm_id: int = 0) -> List[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM weeks
            WHERE dorm_id = ? OR (dorm_id = 0 AND ? = ?)
            ORDER BY week_start DESC
            LIMIT ?;
        """, (target_id, target_id, default_gid, limit))
        return [dict(r) for r in cursor.fetchall()]

async def get_history(limit: int = 8, dorm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_history_sync, limit, resolved_id)

# ---------------------------------------------------------------------------
# Fines Ledger Operations (Scoped to dorm_id)
# ---------------------------------------------------------------------------
def _create_fines_sync(
    week_start: str,
    cleaner1_id: int,
    cleaner1_name: str,
    cleaner2_id: int,
    cleaner2_name: str,
    fine_each: int,
    dorm_id: int = 0,
    cleaner3_id: int = 0,
    cleaner3_name: str = ""
) -> bool:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cleaners = [(cleaner1_id, cleaner1_name)]
        if cleaner2_id:
            cleaners.append((cleaner2_id, cleaner2_name))
        if cleaner3_id:
            cleaners.append((cleaner3_id, cleaner3_name))

        for cid, cname in cleaners:
            if cid:
                cursor.execute("""
                    INSERT INTO fines (dorm_id, week_start, user_id, user_name, amount, status)
                    VALUES (?, ?, ?, ?, ?, 'unpaid')
                    ON CONFLICT (dorm_id, week_start, user_id) DO NOTHING;
                """, (dorm_id, week_start, cid, cname, fine_each))

        conn.commit()
    names_str = " & ".join(c[1] for c in cleaners if c[0])
    logger.info("Fines recorded for dorm %s, week %s: %s (%d ETB each)", dorm_id, week_start, names_str, fine_each)
    return True

def _finalize_week_fined_sync(
    week_start: str,
    dorm_id: int,
    fine_total: int
) -> Optional[Dict[str, Any]]:
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM weeks
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (week_start, target_id, target_id, default_gid))
        week = cursor.fetchone()
        if (
            not week
            or week["final_status"] != "pending"
            or week["photo_status"] in ("approved", "submitted")
        ):
            return None

        cleaner_ids = [
            week["cleaner1_id"],
            week["cleaner2_id"],
            week["cleaner3_id"] if "cleaner3_id" in week.keys() else 0,
        ]
        cleaner_ids = [cleaner_id for cleaner_id in cleaner_ids if cleaner_id]
        if not cleaner_ids:
            logger.error("Cannot fine dorm %s week %s: no cleaners assigned", target_id, week_start)
            return None

        cursor.execute("""
            UPDATE weeks
            SET final_status = 'fined',
                approver_final_decision = 'deadline',
                approver_decided_at = ?,
                timeout_processed = 1,
                check_sent = 1
            WHERE week_start = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?))
              AND final_status = 'pending'
              AND photo_status != 'approved';
        """, (
            config.get_current_time().isoformat(),
            week_start, target_id, target_id, default_gid
        ))
        if cursor.rowcount != 1:
            return None

        total_fine = max(0, fine_total)
        fine_each, remainder = divmod(total_fine, len(cleaner_ids))
        cleaner_names = []
        fine_amounts = []
        for index, cleaner_id in enumerate(cleaner_ids):
            fine_amount = fine_each + (1 if index < remainder else 0)
            cursor.execute("""
                SELECT name FROM dorm_members
                WHERE user_id = ?
                  AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
            """, (cleaner_id, target_id, target_id, default_gid))
            member = cursor.fetchone()
            cleaner_name = member["name"] if member else f"ID {cleaner_id}"
            cleaner_names.append(cleaner_name)
            fine_amounts.append(fine_amount)
            cursor.execute("""
                INSERT INTO fines (dorm_id, week_start, user_id, user_name, amount, status)
                VALUES (?, ?, ?, ?, ?, 'unpaid')
                ON CONFLICT (dorm_id, week_start, user_id) DO NOTHING;
            """, (target_id, week_start, cleaner_id, cleaner_name, fine_amount))

        conn.commit()
        return {
            "cleaner_ids": cleaner_ids,
            "cleaner_names": cleaner_names,
            "fine_each": fine_each,
            "fine_amounts": fine_amounts,
            "fine_total": total_fine,
            "approver_id": week["approver_id"],
        }

async def finalize_week_fined(
    week_start: str,
    dorm_id: int,
    fine_total: int
) -> Optional[Dict[str, Any]]:
    """Atomically close an unapproved week and record its fines once."""
    resolved_id = _resolve_dorm_id(dorm_id)
    outcome = await asyncio.to_thread(_finalize_week_fined_sync, week_start, resolved_id, fine_total)
    if outcome is not None:
        notify_dorm_change(resolved_id)
    return outcome

async def create_fines_for_week(
    week_start: str,
    cleaner1_id: int,
    cleaner1_name: str,
    cleaner2_id: int,
    cleaner2_name: str,
    fine_each: int,
    dorm_id: Optional[int] = None,
    cleaner3_id: int = 0,
    cleaner3_name: str = ""
) -> bool:
    resolved_id = _resolve_dorm_id(dorm_id)
    ok = await asyncio.to_thread(
        _create_fines_sync, week_start, cleaner1_id, cleaner1_name, cleaner2_id, cleaner2_name, fine_each, resolved_id, cleaner3_id, cleaner3_name
    )
    if ok:
        notify_dorm_change(resolved_id)
    return ok

def _get_unpaid_fines_summary_sync(dorm_id: int = 0) -> List[Dict[str, Any]]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        default_gid = getattr(config, "GROUP_ID", 0)
        if dorm_id in (0, default_gid):
            cursor.execute("""
                SELECT user_id, user_name, SUM(amount) AS total_unpaid, COUNT(*) AS unpaid_count
                FROM fines
                WHERE (dorm_id = ? OR dorm_id = 0) AND status = 'unpaid'
                GROUP BY user_id, user_name
                ORDER BY total_unpaid DESC;
            """, (default_gid,))
        else:
            cursor.execute("""
                SELECT user_id, user_name, SUM(amount) AS total_unpaid, COUNT(*) AS unpaid_count
                FROM fines
                WHERE dorm_id = ? AND status = 'unpaid'
                GROUP BY user_id, user_name
                ORDER BY total_unpaid DESC;
            """, (dorm_id,))
        return [dict(r) for r in cursor.fetchall()]

async def get_unpaid_fines_summary(dorm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_unpaid_fines_summary_sync, resolved_id)

def _mark_fines_paid_sync(user_id: int, admin_id: int, dorm_id: int = 0) -> int:
    now_iso = config.get_current_time().isoformat()
    with _get_connection() as conn:
        cursor = conn.cursor()
        default_gid = getattr(config, "GROUP_ID", 0)
        if dorm_id in (0, default_gid):
            cursor.execute("""
                UPDATE fines
                SET status = 'paid',
                    paid_at = ?,
                    marked_paid_by = ?
                WHERE (dorm_id = ? OR dorm_id = 0) AND user_id = ? AND status = 'unpaid';
            """, (now_iso, admin_id, default_gid, user_id))
        else:
            cursor.execute("""
                UPDATE fines
                SET status = 'paid',
                    paid_at = ?,
                    marked_paid_by = ?
                WHERE dorm_id = ? AND user_id = ? AND status = 'unpaid';
            """, (now_iso, admin_id, dorm_id, user_id))
        count = cursor.rowcount
        conn.commit()
        return count

async def mark_fines_paid(user_id: int, admin_id: int, dorm_id: Optional[int] = None) -> int:
    resolved_id = _resolve_dorm_id(dorm_id)
    count = await asyncio.to_thread(_mark_fines_paid_sync, user_id, admin_id, resolved_id)
    if count:
        notify_dorm_change(resolved_id)
    return count

def _get_user_unpaid_total_sync(user_id: int, dorm_id: int = 0) -> int:
    with _get_connection() as conn:
        cursor = conn.cursor()
        default_gid = getattr(config, "GROUP_ID", 0)
        if dorm_id in (0, default_gid):
            cursor.execute("""
                SELECT COALESCE(SUM(amount), 0) AS total
                FROM fines
                WHERE (dorm_id = ? OR dorm_id = 0) AND user_id = ? AND status = 'unpaid';
            """, (default_gid, user_id))
        else:
            cursor.execute("""
                SELECT COALESCE(SUM(amount), 0) AS total
                FROM fines
                WHERE dorm_id = ? AND user_id = ? AND status = 'unpaid';
            """, (dorm_id, user_id))
        row = cursor.fetchone()
        return int(row["total"]) if row else 0

async def get_user_unpaid_total(user_id: int, dorm_id: Optional[int] = None) -> int:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_user_unpaid_total_sync, user_id, resolved_id)

# ---------------------------------------------------------------------------
# Key-Value Settings & Milestone Operations
# ---------------------------------------------------------------------------
def _get_connected_user_ids_sync() -> List[int]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users WHERE chat_id IS NOT NULL")
        return [int(row["user_id"]) for row in cursor.fetchall()]

async def get_connected_user_ids() -> List[int]:
    return await asyncio.to_thread(_get_connected_user_ids_sync)


def _get_broadcast_dm_chat_ids_sync() -> List[int]:
    """Return distinct valid private Telegram DM chat IDs across users and active dorm members."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT DISTINCT chat_id FROM users WHERE chat_id IS NOT NULL AND chat_id > 0
            UNION
            SELECT DISTINCT dm.chat_id
            FROM dorm_members dm
            JOIN dorms d ON d.dorm_id = dm.dorm_id
            WHERE d.status = 'active' AND dm.chat_id IS NOT NULL AND dm.chat_id > 0
        """)
        return [int(row["chat_id"]) for row in cursor.fetchall() if row["chat_id"]]


async def get_broadcast_dm_chat_ids() -> List[int]:
    return await asyncio.to_thread(_get_broadcast_dm_chat_ids_sync)

def _get_setting_sync(key: str) -> Optional[str]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row["value"] if row else None

async def get_setting(key: str) -> Optional[str]:
    return await asyncio.to_thread(_get_setting_sync, key)

def _set_setting_sync(key: str, value: str) -> None:
    with _get_connection() as conn:
        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP;
        """, (key, value))
        conn.commit()

async def set_setting(key: str, value: str) -> None:
    await asyncio.to_thread(_set_setting_sync, key, value)

# ---------------------------------------------------------------------------
# Tsidat Token Operations
# ---------------------------------------------------------------------------
def _add_tsidat_tokens_sync(dorm_id: int, user_id: int, amount: int) -> int:
    """Award Tsidat tokens to a dorm member and return their new balance."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        conn.execute("""
            UPDATE dorm_members
            SET tsidat_balance = COALESCE(tsidat_balance, 0) + ?
            WHERE user_id = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (amount, user_id, target_id, target_id, default_gid))
        conn.commit()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT tsidat_balance FROM dorm_members
            WHERE user_id = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (user_id, target_id, target_id, default_gid))
        row = cursor.fetchone()
        if not row:
            raise ValueError(f"Cannot award Tsidat tokens: member {user_id} is missing from dorm {target_id}.")
        return row["tsidat_balance"] if row["tsidat_balance"] is not None else 0

async def add_tsidat_tokens(dorm_id: int, user_id: int, amount: int) -> int:
    resolved_id = _resolve_dorm_id(dorm_id)
    bal = await asyncio.to_thread(_add_tsidat_tokens_sync, resolved_id, user_id, amount)
    notify_dorm_change(resolved_id)
    return bal

def _get_tsidat_balance_sync(dorm_id: int, user_id: int) -> int:
    """Get the current Tsidat token balance for a member."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT tsidat_balance FROM dorm_members
            WHERE user_id = ?
              AND (dorm_id = ? OR (dorm_id = 0 AND ? = ?));
        """, (user_id, target_id, target_id, default_gid))
        row = cursor.fetchone()
        return row["tsidat_balance"] if row and row["tsidat_balance"] is not None else 0

async def get_tsidat_balance(dorm_id: int, user_id: int) -> int:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_tsidat_balance_sync, resolved_id, user_id)

def _get_tsidat_leaderboard_sync(dorm_id: int) -> List[Dict[str, Any]]:
    """Return all members in a dorm sorted by highest Tsidat token balance."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_id = dorm_id if dorm_id not in (0, None) else default_gid
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT user_id, name, COALESCE(tsidat_balance, 0) AS tsidat_balance
            FROM dorm_members
            WHERE dorm_id = ? OR (dorm_id = 0 AND ? = ?)
            ORDER BY tsidat_balance DESC, name ASC;
        """, (target_id, target_id, default_gid))
        rows = cursor.fetchall()
        if rows:
            return [dict(r) for r in rows]
        if target_id in (default_gid, getattr(config, "GROUP_ID", 0), 0):
            _seed_default_dorm_sync()
            cursor.execute("""
                SELECT user_id, name, COALESCE(tsidat_balance, 0) AS tsidat_balance
                FROM dorm_members
                WHERE dorm_id = ? OR (dorm_id = 0 AND ? = ?)
                ORDER BY tsidat_balance DESC, name ASC;
            """, (target_id, target_id, default_gid))
            return [dict(r) for r in cursor.fetchall()]
        return []

async def get_tsidat_leaderboard(dorm_id: int) -> List[Dict[str, Any]]:
    resolved_id = _resolve_dorm_id(dorm_id)
    return await asyncio.to_thread(_get_tsidat_leaderboard_sync, resolved_id)

class MemberItem(dict):
    """Dictionary supporting both dict item lookup (m['user_id']) and attribute lookup (m.user_id)."""
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"'MemberItem' object has no attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

async def get_connection_status(dorm_id: Optional[int] = None) -> tuple:
    """Return (connected_count, total_count, connected_members, pending_members)."""
    resolved_id = _resolve_dorm_id(dorm_id)
    members = await get_dorm_members(resolved_id)
    if not members:
        if resolved_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774):
            connected_ids = set(await get_connected_user_ids())
            connected = [MemberItem(m) if isinstance(m, dict) else m for m in config.MEMBERS if m.user_id in connected_ids]
            pending = [MemberItem(m) if isinstance(m, dict) else m for m in config.MEMBERS if m.user_id not in connected_ids]
            return len(connected), len(config.MEMBERS), connected, pending
        return 0, 0, [], []

    connected_ids = set(await get_connected_user_ids())
    connected_list = [MemberItem(m) if isinstance(m, dict) else m for m in members if (m["user_id"] if isinstance(m, dict) else m.user_id) in connected_ids]
    pending_list = [MemberItem(m) if isinstance(m, dict) else m for m in members if (m["user_id"] if isinstance(m, dict) else m.user_id) not in connected_ids]
    return len(connected_list), len(members), connected_list, pending_list

def _update_member_id_sync(old_id: int, new_id: int, dorm_id: Optional[int] = None) -> None:
    if old_id == new_id:
        return
    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_id is not None:
            cursor.execute("SELECT 1 FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, new_id))
            new_in_members = cursor.fetchone()
            cursor.execute("SELECT 1 FROM dorm_members WHERE dorm_id = ? AND user_id = ?", (dorm_id, old_id))
            old_in_members = cursor.fetchone()
            if old_in_members and not new_in_members:
                conn.execute("UPDATE dorm_members SET user_id = ? WHERE dorm_id = ? AND user_id = ?;", (new_id, dorm_id, old_id))
            elif old_in_members and new_in_members:
                conn.execute("DELETE FROM dorm_members WHERE dorm_id = ? AND user_id = ?;", (dorm_id, old_id))
            conn.execute("UPDATE dorm_pairs SET cleaner1_id = ? WHERE dorm_id = ? AND cleaner1_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE dorm_pairs SET cleaner2_id = ? WHERE dorm_id = ? AND cleaner2_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE dorm_pairs SET cleaner3_id = ? WHERE dorm_id = ? AND cleaner3_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE weeks SET cleaner1_id = ? WHERE dorm_id = ? AND cleaner1_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE weeks SET cleaner2_id = ? WHERE dorm_id = ? AND cleaner2_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE weeks SET cleaner3_id = ? WHERE dorm_id = ? AND cleaner3_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE weeks SET approver_id = ? WHERE dorm_id = ? AND approver_id = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE weeks SET photo_submitted_by = ? WHERE dorm_id = ? AND photo_submitted_by = ?;", (new_id, dorm_id, old_id))
            conn.execute("UPDATE fines SET user_id = ? WHERE dorm_id = ? AND user_id = ?;", (new_id, dorm_id, old_id))
        else:
            cursor.execute("SELECT 1 FROM dorm_members WHERE user_id = ?", (new_id,))
            new_in_members = cursor.fetchone()
            cursor.execute("SELECT 1 FROM dorm_members WHERE user_id = ?", (old_id,))
            old_in_members = cursor.fetchone()

            if old_in_members and not new_in_members:
                conn.execute("UPDATE dorm_members SET user_id = ? WHERE user_id = ?;", (new_id, old_id))
            elif old_in_members and new_in_members:
                conn.execute("DELETE FROM dorm_members WHERE user_id = ?;", (old_id,))

            conn.execute("UPDATE dorm_pairs SET cleaner1_id = ? WHERE cleaner1_id = ?;", (new_id, old_id))
            conn.execute("UPDATE dorm_pairs SET cleaner2_id = ? WHERE cleaner2_id = ?;", (new_id, old_id))
            conn.execute("UPDATE weeks SET cleaner1_id = ? WHERE cleaner1_id = ?;", (new_id, old_id))
            conn.execute("UPDATE weeks SET cleaner2_id = ? WHERE cleaner2_id = ?;", (new_id, old_id))
            conn.execute("UPDATE weeks SET approver_id = ? WHERE approver_id = ?;", (new_id, old_id))
            conn.execute("UPDATE weeks SET photo_submitted_by = ? WHERE photo_submitted_by = ?;", (new_id, old_id))
            conn.execute("UPDATE fines SET user_id = ? WHERE user_id = ?;", (new_id, old_id))

        cursor.execute("SELECT 1 FROM users WHERE user_id = ?", (new_id,))
        new_in_users = cursor.fetchone()
        cursor.execute("SELECT 1 FROM users WHERE user_id = ?", (old_id,))
        old_in_users = cursor.fetchone()

        if old_in_users and not new_in_users:
            conn.execute("UPDATE users SET user_id = ? WHERE user_id = ?;", (new_id, old_id))
        elif old_in_users and new_in_users:
            conn.execute("DELETE FROM users WHERE user_id = ?;", (old_id,))

        conn.commit()

async def update_member_id_in_db(old_id: int, new_id: int, dorm_id: Optional[int] = None) -> None:
    await asyncio.to_thread(_update_member_id_sync, old_id, new_id, dorm_id)
    if dorm_id is not None:
        notify_dorm_change(dorm_id)
    else:
        for d in await get_user_dorms(new_id):
            notify_dorm_change(d.get("dorm_id"))

# ---------------------------------------------------------------------------
# Initial Dorm Seeding (Smooth Migration of Existing Setup)
# ---------------------------------------------------------------------------
def _seed_pairs_if_missing(conn: Any, dorm_id: int, pairs: List[Tuple[int, int]]) -> None:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM dorm_pairs WHERE dorm_id = ? LIMIT 1",
        (dorm_id,)
    )
    if cursor.fetchone():
        return

    for pair_number, (cleaner1_id, cleaner2_id) in enumerate(pairs, start=1):
        conn.execute("""
            INSERT INTO dorm_pairs (dorm_id, pair_number, cleaner1_id, cleaner2_id)
            VALUES (?, ?, ?, ?);
        """, (dorm_id, pair_number, cleaner1_id, cleaner2_id))
        conn.execute(
            "UPDATE dorm_members SET pair_number = ? WHERE dorm_id = ? AND user_id IN (?, ?)",
            (pair_number, dorm_id, cleaner1_id, cleaner2_id)
        )

def _seed_default_dorm_sync() -> None:
    """Seed the default dorm from config/members.json into dorms and dorm_members tables."""
    group_id = getattr(config, "GROUP_ID", -1002378440774)
    admin_id = getattr(config, "ADMIN_ID", 0)
    topic_id = getattr(config, "TOPIC_ID", 2031)
    start_date = getattr(config, "START_DATE_STR", "2026-11-23")
    fine_amount = getattr(config, "FINE_TOTAL", 100)

    if not group_id or not admin_id:
        return

    with _get_connection() as conn:
        # Tenant IDs are never migrated or reassigned automatically.

        cursor = conn.cursor()
        cursor.execute("SELECT dorm_code FROM dorms WHERE dorm_id = ?", (group_id,))
        row = cursor.fetchone()
        existing_code = row["dorm_code"] if row else None
        if not existing_code or is_weak_dorm_code(existing_code):
            default_code = _generate_unique_dorm_code_sync(cursor, group_id)
        else:
            default_code = existing_code

        # Upsert dorm so topic_id, dorm_code, and status are always correct and active
        conn.execute("""
            INSERT INTO dorms (dorm_id, topic_id, admin_id, dorm_name, fine_amount, start_date, status, dorm_code, updated_at)
            VALUES (?, ?, ?, 'Dorm Cleaning Schedule', ?, ?, 'active', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(dorm_id) DO UPDATE SET
                topic_id = COALESCE(excluded.topic_id, dorms.topic_id),
                dorm_code = CASE WHEN dorms.dorm_code IS NULL OR dorms.dorm_code = '' OR dorms.dorm_code = 'DORM-101' THEN excluded.dorm_code ELSE dorms.dorm_code END,
                status = 'active',
                updated_at = CURRENT_TIMESTAMP;
        """, (group_id, topic_id, admin_id, fine_amount, start_date, default_code))

        # Seed pre-configured members from config.MEMBERS as already connected (preserve user-customized names)
        for m in getattr(config, "MEMBERS", []):
            is_adm = 1 if m.user_id == admin_id else 0
            conn.execute("""
                INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, is_admin)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(dorm_id, user_id) DO UPDATE SET
                    name = COALESCE(NULLIF(dorm_members.name, ''), excluded.name),
                    chat_id = COALESCE(dorm_members.chat_id, excluded.chat_id, excluded.user_id),
                    is_admin = CASE WHEN excluded.is_admin = 1 THEN 1 ELSE dorm_members.is_admin END;
            """, (group_id, m.user_id, m.name, m.user_id, is_adm))

            # Ensure users table has each member tracked as connected
            conn.execute("""
                INSERT INTO users (user_id, name, chat_id, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    name = COALESCE(NULLIF(users.name, ''), excluded.name),
                    chat_id = COALESCE(users.chat_id, excluded.chat_id, excluded.user_id),
                    updated_at = CURRENT_TIMESTAMP;
            """, (m.user_id, m.name, m.user_id))

            conn.execute("UPDATE dorm_members SET chat_id = ? WHERE dorm_id = ? AND user_id = ? AND chat_id IS NULL", (m.user_id, group_id, m.user_id))
            conn.execute("UPDATE users SET chat_id = ? WHERE user_id = ? AND chat_id IS NULL", (m.user_id, m.user_id))

        # Mark all_connected milestone as achieved for default dorm so it never starts over
        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, '1', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
        """, (f"all_connected_{group_id}",))

        for m in getattr(config, "MEMBERS", []):
            conn.execute("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, '1', CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
            """, (f"name_confirmed_{m.user_id}",))

        # Seed the configured rotation only for a new dorm; never replace saved pairings.
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, name FROM dorm_members WHERE dorm_id = ?", (group_id,))
        name_to_id = {r["name"].strip().lower(): r["user_id"] for r in cursor.fetchall()}

        configured_pairs = [
            (
                name_to_id.get(p1.name.strip().lower(), p1.user_id),
                name_to_id.get(p2.name.strip().lower(), p2.user_id),
            )
            for p1, p2 in getattr(config, "PAIRS", [])
        ]
        _seed_pairs_if_missing(conn, group_id, configured_pairs)

        # Weekly records are created dynamically; do not seed tenant-specific identities or results.

        # Update legacy records in weeks and fines to have group_id (skip duplicates safely)
        conn.execute(
            "DELETE FROM weeks WHERE dorm_id = 0 AND week_start IN (SELECT week_start FROM weeks WHERE dorm_id = ?)",
            (group_id,),
        )
        conn.execute("UPDATE weeks SET dorm_id = ? WHERE dorm_id = 0", (group_id,))
        conn.execute(
            """
            DELETE FROM fines
            WHERE dorm_id = 0
              AND EXISTS (
                  SELECT 1 FROM fines f2
                  WHERE f2.dorm_id = ? AND f2.week_start = fines.week_start AND f2.user_id = fines.user_id
              )
            """,
            (group_id,),
        )
        conn.execute("UPDATE fines SET dorm_id = ? WHERE dorm_id = 0", (group_id,))

        conn.commit()
    logger.info("Default dorm %s automatically seeded into multi-tenant tables.", group_id)

async def seed_default_dorm() -> None:
    await asyncio.to_thread(_seed_default_dorm_sync)

def _seed_default_dorm_for_group_sync(group_id: int) -> Dict[str, Any]:
    """Seed the saved default dorm members, pairs, and settings to a specific group chat ID."""
    _seed_default_dorm_sync()
    admin_id = getattr(config, "ADMIN_ID", 0)
    topic_id = getattr(config, "TOPIC_ID", 2031)
    start_date = getattr(config, "START_DATE_STR", "2026-11-23")
    fine_amount = getattr(config, "FINE_TOTAL", 100)

    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT dorm_code FROM dorms WHERE dorm_id = ?", (group_id,))
        row = cursor.fetchone()
        existing_code = row["dorm_code"] if row else None
        if not existing_code or is_weak_dorm_code(existing_code):
            default_code = _generate_unique_dorm_code_sync(cursor, group_id)
        else:
            default_code = existing_code

        conn.execute("""
            INSERT INTO dorms (dorm_id, topic_id, admin_id, dorm_name, fine_amount, start_date, status, dorm_code, updated_at)
            VALUES (?, ?, ?, 'Dorm Cleaning Schedule', ?, ?, 'active', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(dorm_id) DO UPDATE SET
                topic_id = COALESCE(excluded.topic_id, dorms.topic_id),
                dorm_code = CASE WHEN dorms.dorm_code IS NULL OR dorms.dorm_code = '' OR dorms.dorm_code = 'DORM-101' THEN excluded.dorm_code ELSE dorms.dorm_code END,
                status = 'active',
                updated_at = CURRENT_TIMESTAMP;
        """, (group_id, topic_id, admin_id, fine_amount, start_date, default_code))

        for m in getattr(config, "MEMBERS", []):
            is_adm = 1 if m.user_id == admin_id else 0
            conn.execute("""
                INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, is_admin)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(dorm_id, user_id) DO UPDATE SET
                    name = excluded.name,
                    chat_id = COALESCE(dorm_members.chat_id, excluded.chat_id, excluded.user_id),
                    is_admin = CASE WHEN excluded.is_admin = 1 THEN 1 ELSE dorm_members.is_admin END;
            """, (group_id, m.user_id, m.name, m.user_id, is_adm))

            conn.execute("""
                INSERT INTO users (user_id, name, chat_id, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    name = excluded.name,
                    chat_id = COALESCE(users.chat_id, excluded.chat_id, excluded.user_id),
                    updated_at = CURRENT_TIMESTAMP;
            """, (m.user_id, m.name, m.user_id))

        configured_pairs = [
            (p1.user_id, p2.user_id)
            for p1, p2 in getattr(config, "PAIRS", [])
        ]
        _seed_pairs_if_missing(conn, group_id, configured_pairs)

        cursor = conn.cursor()

        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, '1', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
        """, (f"all_connected_{group_id}",))

        for m in getattr(config, "MEMBERS", []):
            conn.execute("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, '1', CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP;
            """, (f"name_confirmed_{m.user_id}",))

        conn.commit()

        cursor.execute("SELECT * FROM dorms WHERE dorm_id = ?", (group_id,))
        return dict(cursor.fetchone())

async def seed_default_dorm_for_group(group_id: int) -> Dict[str, Any]:
    return await asyncio.to_thread(_seed_default_dorm_for_group_sync, group_id)

# ---------------------------------------------------------------------------
# Peer Duty Swap Operations (One-Week Temporary Overrides)
# ---------------------------------------------------------------------------
def _create_swap_request_sync(dorm_id: int, week_start: str, requester_id: int, target_id: int) -> int:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE swap_requests SET status = 'cancelled'
            WHERE dorm_id = ? AND week_start = ? AND requester_id = ? AND status = 'pending';
        """, (dorm_id, week_start, requester_id))
        cursor.execute("""
            INSERT INTO swap_requests (dorm_id, week_start, requester_id, target_id, status)
            VALUES (?, ?, ?, ?, 'pending');
        """, (dorm_id, week_start, requester_id, target_id))
        conn.commit()
        return cursor.lastrowid

async def create_swap_request(dorm_id: int, week_start: str, requester_id: int, target_id: int) -> int:
    return await asyncio.to_thread(_create_swap_request_sync, dorm_id, week_start, requester_id, target_id)

def _get_swap_request_sync(swap_id: int) -> Optional[Dict[str, Any]]:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM swap_requests WHERE id = ?", (swap_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

async def get_swap_request(swap_id: int) -> Optional[Dict[str, Any]]:
    return await asyncio.to_thread(_get_swap_request_sync, swap_id)

def _execute_swap_sync(swap_id: int) -> Tuple[bool, str]:
    """Execute swap in weeks table for that specific week ONLY."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM swap_requests WHERE id = ?", (swap_id,))
        req = cursor.fetchone()
        if not req or req["status"] != "pending":
            return False, "Swap request is no longer pending."

        dorm_id = req["dorm_id"]
        week_start = req["week_start"]
        requester_id = req["requester_id"]
        target_id = req["target_id"]

        cursor.execute("SELECT * FROM weeks WHERE dorm_id = ? AND week_start = ?", (dorm_id, week_start))
        w = cursor.fetchone()
        if not w:
            return False, "Week record not found."
        if (
            w["final_status"] != "pending"
            or w["photo_status"] != "none"
            or w["done_reported"]
        ):
            return False, "A swap is only available before anyone reports or submits this week's cleaning."
        current_cleaner_ids = {
            cleaner_id for cleaner_id in (
                w["cleaner1_id"], w["cleaner2_id"], w["cleaner3_id"]
            ) if cleaner_id
        }
        if requester_id not in current_cleaner_ids:
            return False, "Requester is not currently assigned to clean this week."
        if target_id in current_cleaner_ids or target_id == w["approver_id"]:
            return False, "The target is already assigned or is this week's approver."

        # Replace requester with target in cleaner1, cleaner2, or cleaner3 for this single week only
        if w["cleaner1_id"] == requester_id:
            cursor.execute("UPDATE weeks SET cleaner1_id = ? WHERE dorm_id = ? AND week_start = ?", (target_id, dorm_id, week_start))
        elif w["cleaner2_id"] == requester_id:
            cursor.execute("UPDATE weeks SET cleaner2_id = ? WHERE dorm_id = ? AND week_start = ?", (target_id, dorm_id, week_start))
        elif "cleaner3_id" in w.keys() and w["cleaner3_id"] == requester_id:
            cursor.execute("UPDATE weeks SET cleaner3_id = ? WHERE dorm_id = ? AND week_start = ?", (target_id, dorm_id, week_start))

        cursor.execute("UPDATE swap_requests SET status = 'accepted' WHERE id = ?", (swap_id,))
        conn.commit()
        return True, "Swap completed successfully."

async def execute_swap(swap_id: int) -> Tuple[bool, str]:
    ok, msg = await asyncio.to_thread(_execute_swap_sync, swap_id)
    if ok:
        req = await get_swap_request(swap_id)
        if req:
            notify_dorm_change(req.get("dorm_id"))
    return ok, msg

def _decline_swap_sync(swap_id: int) -> bool:
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE swap_requests SET status = 'declined' WHERE id = ? AND status = 'pending'", (swap_id,))
        conn.commit()
        return cursor.rowcount > 0

async def decline_swap(swap_id: int) -> bool:
    return await asyncio.to_thread(_decline_swap_sync, swap_id)

# ---------------------------------------------------------------------------
# AI Chat History & Conversational Memory Operations
# ---------------------------------------------------------------------------
def _add_ai_chat_message_sync(
    dorm_id: int,
    chat_id: int,
    user_id: int,
    user_name: str,
    role: str,
    content: str
) -> None:
    """Insert a chat message into history and prune old messages past retention limit."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO ai_chat_history (dorm_id, chat_id, user_id, user_name, role, content)
            VALUES (?, ?, ?, ?, ?, ?);
        """, (dorm_id, chat_id, user_id, user_name, role, content.strip()))

        # Keep history per chat lean (max 40 messages, prune oldest)
        cursor.execute("SELECT COUNT(*) as cnt FROM ai_chat_history WHERE chat_id = ?", (chat_id,))
        row = cursor.fetchone()
        if row and row["cnt"] > 40:
            cursor.execute("""
                DELETE FROM ai_chat_history WHERE id IN (
                    SELECT id FROM ai_chat_history WHERE chat_id = ? ORDER BY id ASC LIMIT ?
                )
            """, (chat_id, row["cnt"] - 30))
        conn.commit()

async def add_ai_chat_message(
    dorm_id: int,
    chat_id: int,
    user_id: int,
    user_name: str,
    role: str,
    content: str
) -> None:
    await asyncio.to_thread(_add_ai_chat_message_sync, dorm_id, chat_id, user_id, user_name, role, content)

def _get_recent_ai_chat_history_sync(
    chat_id: int,
    limit: int = 8,
    dorm_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Retrieve recent chat history for a chat strictly scoped to dorm_id when provided."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_id is not None:
            cursor.execute("""
                SELECT id, dorm_id, chat_id, user_id, user_name, role, content, created_at
                FROM ai_chat_history
                WHERE chat_id = ? AND dorm_id = ?
                ORDER BY id DESC
                LIMIT ?
            """, (chat_id, dorm_id, limit))
        else:
            cursor.execute("""
                SELECT id, dorm_id, chat_id, user_id, user_name, role, content, created_at
                FROM ai_chat_history
                WHERE chat_id = ?
                ORDER BY id DESC
                LIMIT ?
            """, (chat_id, limit))
        rows = cursor.fetchall()
        # Return in ascending chronological order
        return [dict(r) for r in reversed(rows)]

async def get_recent_ai_chat_history(
    chat_id: int,
    limit: int = 8,
    dorm_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_recent_ai_chat_history_sync, chat_id, limit, dorm_id)

def _clear_ai_chat_history_sync(chat_id: int, dorm_id: Optional[int] = None) -> int:
    """Clear conversational memory for a specific chat (and dorm if scoped)."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_id is not None:
            cursor.execute("DELETE FROM ai_chat_history WHERE chat_id = ? AND dorm_id = ?", (chat_id, dorm_id))
        else:
            cursor.execute("DELETE FROM ai_chat_history WHERE chat_id = ?", (chat_id,))
        conn.commit()
        return cursor.rowcount

async def clear_ai_chat_history(chat_id: int, dorm_id: Optional[int] = None) -> int:
    return await asyncio.to_thread(_clear_ai_chat_history_sync, chat_id, dorm_id)

def _get_user_recent_chat_history_sync(
    user_id: int,
    limit: int = 5,
    dorm_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Retrieve recent queries from a specific user, strictly scoped to dorm_id when provided."""
    with _get_connection() as conn:
        cursor = conn.cursor()
        if dorm_id is not None:
            cursor.execute("""
                SELECT id, dorm_id, chat_id, user_name, content, created_at
                FROM ai_chat_history
                WHERE user_id = ? AND dorm_id = ? AND role = 'user'
                ORDER BY id DESC
                LIMIT ?
            """, (user_id, dorm_id, limit))
        else:
            cursor.execute("""
                SELECT id, dorm_id, chat_id, user_name, content, created_at
                FROM ai_chat_history
                WHERE user_id = ? AND role = 'user'
                ORDER BY id DESC
                LIMIT ?
            """, (user_id, limit))
        rows = cursor.fetchall()
        return [dict(r) for r in reversed(rows)]

async def get_user_recent_chat_history(
    user_id: int,
    limit: int = 5,
    dorm_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_user_recent_chat_history_sync, user_id, limit, dorm_id)

