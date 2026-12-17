"""PostgreSQL-backed user store.

Exposes a small collection-style API (`users_collection`) compatible with
the MongoDB-style calls used across the project (find_one/find/insert_one/
update_one/find_one_and_update with $set/$inc/$unset/$push), backed by a
single `app_user` table. Files themselves live in Telegram, not here.
"""
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import psycopg
from psycopg.rows import dict_row

# Mirrors pymongo.ReturnDocument values without a runtime pymongo dependency.
BEFORE = 0
AFTER = 1

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://tdrive:tdrive-dev-pass@localhost:5432/telegram_drive",
)

_pool = None
_pool_lock = threading.Lock()
_schema_ready = False

COLUMNS = [
    "id", "email", "username", "password", "is_verified", "auth_version",
    "disabled", "saved_chat_name", "channel_id", "channel_access_hash",
    "channel_name", "channel_lock", "channel_lock_expires_at",
    "otp_send_timestamps", "api_key_hash", "enc_salt", "wrapped_master_key",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_user (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    is_verified BOOLEAN NOT NULL DEFAULT false,
    auth_version INTEGER NOT NULL DEFAULT 0,
    disabled BOOLEAN NOT NULL DEFAULT false,
    saved_chat_name TEXT,
    channel_id BIGINT,
    channel_access_hash BIGINT,
    channel_name TEXT,
    channel_lock TEXT,
    channel_lock_expires_at TIMESTAMPTZ,
    otp_send_timestamps TIMESTAMPTZ[] NOT NULL DEFAULT '{}',
    api_key_hash TEXT,
    enc_salt TEXT,
    wrapped_master_key TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS app_user_email_unique ON app_user (lower(email));
CREATE UNIQUE INDEX IF NOT EXISTS app_user_api_key_unique ON app_user (api_key_hash) WHERE api_key_hash IS NOT NULL;
"""


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg_pool import ConnectionPool
                _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=10,
                                       kwargs={"row_factory": dict_row})
    return _pool


def _ensure_schema(conn):
    global _schema_ready
    if not _schema_ready:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
        conn.commit()
        _schema_ready = True


def _to_datetime(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _row_to_doc(row):
    if row is None:
        return None
    doc = {
        "_id": row["id"],
        "email": row["email"],
        "username": row["username"],
        "password": row["password"],
        "is_verified": row["is_verified"],
        "auth_version": row["auth_version"],
        "disabled": row["disabled"],
        "saved_chat_name": row["saved_chat_name"],
        "otp_send_timestamps": [dt.timestamp() for dt in (row["otp_send_timestamps"] or [])],
        "api_key_hash": row["api_key_hash"],
        "enc_salt": row["enc_salt"],
        "wrapped_master_key": row["wrapped_master_key"],
    }
    if row["channel_id"] is not None:
        doc["phone_channel"] = {
            "type": "phone_channel",
            "id": row["channel_id"],
            "access_hash": row["channel_access_hash"],
            "name": row["channel_name"],
        }
    else:
        doc["phone_channel"] = None
    if row["channel_lock"]:
        doc["phone_channel_lock"] = row["channel_lock"]
    if row["channel_lock_expires_at"] is not None:
        doc["phone_channel_lock_expires"] = row["channel_lock_expires_at"].timestamp()
    return doc


def _doc_to_row(doc):
    row = {col: doc.get(col) for col in COLUMNS if col != "id"}
    if doc.get("is_verified") is None:
        row["is_verified"] = False
    if doc.get("auth_version") is None:
        row["auth_version"] = 0
    if doc.get("disabled") is None:
        row["disabled"] = False
    channel = doc.get("phone_channel")
    if isinstance(channel, dict):
        row["channel_id"] = channel.get("id")
        row["channel_access_hash"] = channel.get("access_hash")
        row["channel_name"] = channel.get("name")
    row["channel_lock"] = doc.get("phone_channel_lock")
    stamps = doc.get("otp_send_timestamps") or []
    row["otp_send_timestamps"] = [_to_datetime(s) for s in stamps]
    if doc.get("phone_channel_lock_expires") is not None:
        row["channel_lock_expires_at"] = _to_datetime(doc["phone_channel_lock_expires"])
    return row


def _column_for(field):
    return {
        "_id": "id",
        "phone_channel_lock": "channel_lock",
        "phone_channel_lock_expires": "channel_lock_expires_at",
    }.get(field, field)


def _convert_param(field, value):
    if field == "phone_channel_lock_expires":
        return _to_datetime(value)
    return value


def _where(filter_doc, params):
    clauses = []
    for field, value in (filter_doc or {}).items():
        if field == "$or":
            sub = [_where(sub_filter, params) for sub_filter in value]
            clauses.append("(" + " OR ".join(f"({s})" for s in sub) + ")")
            continue
        if field == "phone_channel":
            if value is None:
                clauses.append("channel_id IS NULL")
            else:
                clauses.append("channel_id = %s")
                params.append(value.get("id"))
            continue
        column = _column_for(field)
        if isinstance(value, dict):
            if "$ne" in value:
                clauses.append(f"{column} IS DISTINCT FROM %s")
                params.append(_convert_param(field, value["$ne"]))
            elif "$exists" in value:
                clauses.append(f"{column} IS NULL" if not value["$exists"] else f"{column} IS NOT NULL")
            elif "$lt" in value:
                clauses.append(f"{column} < %s")
                params.append(_convert_param(field, value["$lt"]))
            elif "$gt" in value:
                clauses.append(f"{column} > %s")
                params.append(_convert_param(field, value["$gt"]))
            elif "$in" in value:
                clauses.append(f"{column} = ANY(%s)")
                params.append(list(value["$in"]))
            else:
                clauses.append(f"{column} = %s")
                params.append(_convert_param(field, value))
        elif value is None:
            clauses.append(f"{column} IS NULL")
        else:
            clauses.append(f"{column} = %s")
            params.append(_convert_param(field, value))
    return " AND ".join(clauses) if clauses else "TRUE"


def _apply_update(doc, update):
    for field, value in (update.get("$set") or {}).items():
        doc[field] = value
    for field, value in (update.get("$unset") or {}).items():
        doc.pop(field, None)
        if field == "api_key_hash":
            doc[field] = None
    for field, delta in (update.get("$inc") or {}).items():
        doc[field] = (doc.get(field) or 0) + delta
    for field, spec in (update.get("$push") or {}).items():
        values = spec.get("$each") if isinstance(spec, dict) else [spec]
        merged = list(doc.get(field) or []) + list(values or [])
        slice_spec = spec.get("$slice") if isinstance(spec, dict) else None
        if slice_spec is not None:
            merged = merged[slice_spec:] if slice_spec < 0 else merged[:slice_spec]
        doc[field] = merged
    return doc


class PostgresUsersCollection:
    """Minimal Mongo-style collection API over the app_user table."""

    @contextmanager
    def _connection(self):
        pool = _get_pool()
        conn = pool.getconn()
        try:
            _ensure_schema(conn)
            yield conn
        finally:
            try:
                if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    conn.rollback()
            except Exception:
                pass
            pool.putconn(conn)

    def find_one(self, filter_doc=None, projection=None):
        params = []
        where = _where(filter_doc or {}, params)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM app_user WHERE {where} ORDER BY id LIMIT 1", params)
                row = cur.fetchone()
        return _row_to_doc(row)

    def find(self, filter_doc=None, projection=None):
        params = []
        where = _where(filter_doc or {}, params)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM app_user WHERE {where} ORDER BY id", params)
                rows = cur.fetchall()
        docs = [_row_to_doc(r) for r in rows]
        if projection:
            keep = {k for k, v in projection.items() if v}
            docs = [{k: v for k, v in d.items() if k == "_id" or k in keep} for d in docs]
        return docs

    def count_documents(self, filter_doc=None):
        params = []
        where = _where(filter_doc or {}, params)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS n FROM app_user WHERE {where}", params)
                return cur.fetchone()["n"]

    def insert_one(self, document):
        row = _doc_to_row(document)
        cols = [c for c in COLUMNS if c != "id"]
        placeholders = ", ".join(["%s"] * len(cols))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO app_user ({', '.join(cols)}) VALUES ({placeholders}) RETURNING id",
                    [row[c] for c in cols],
                )
                new_id = cur.fetchone()["id"]
            conn.commit()
        document["_id"] = new_id
        return SimpleNamespace(inserted_id=new_id)

    def _write_doc(self, cur, doc_id, doc):
        row = _doc_to_row(doc)
        cols = [c for c in COLUMNS if c != "id"]
        assignments = ", ".join(f"{c} = %s" for c in cols)
        cur.execute(f"UPDATE app_user SET {assignments} WHERE id = %s", [row[c] for c in cols] + [doc_id])

    def update_one(self, filter_doc, update):
        if "$push" in update:
            result_doc = self.find_one_and_update(filter_doc, update, return_document=AFTER)
            matched = 1 if result_doc is not None else 0
            return SimpleNamespace(matched_count=matched, modified_count=matched)
        set_parts, params = [], []
        for field, value in (update.get("$set") or {}).items():
            if field == "phone_channel":
                channel = value or {}
                set_parts += ["channel_id = %s", "channel_access_hash = %s", "channel_name = %s"]
                params += [channel.get("id"), channel.get("access_hash"), channel.get("name")]
            elif field == "otp_send_timestamps" and not value:
                set_parts.append("otp_send_timestamps = '{}'")
            else:
                set_parts.append(f"{_column_for(field)} = %s")
                params.append(_convert_param(field, value))
        for field in (update.get("$unset") or {}):
            column = _column_for(field)
            if column == "otp_send_timestamps":
                set_parts.append("otp_send_timestamps = '{}'")
            elif column == "is_verified":
                set_parts.append("is_verified = false")
            elif column == "auth_version":
                set_parts.append("auth_version = 0")
            elif column == "disabled":
                set_parts.append("disabled = false")
            else:
                set_parts.append(f"{column} = NULL")
        for field, delta in (update.get("$inc") or {}).items():
            column = _column_for(field)
            set_parts.append(f"{column} = COALESCE({column}, 0) + %s")
            params.append(delta)
        if not set_parts:
            return SimpleNamespace(matched_count=0, modified_count=0)
        where_params = []
        where = _where(filter_doc or {}, where_params)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE app_user SET {', '.join(set_parts)} WHERE {where}", params + where_params)
                matched = cur.rowcount
                modified = matched
            conn.commit()
        return SimpleNamespace(matched_count=matched, modified_count=modified)

    def find_one_and_update(self, filter_doc, update, projection=None, return_document=BEFORE):
        params = []
        where = _where(filter_doc or {}, params)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM app_user WHERE {where} ORDER BY id LIMIT 1 FOR UPDATE", params)
                row = cur.fetchone()
                if not row:
                    conn.rollback()
                    return None
                before = _row_to_doc(row)
                after = _apply_update(dict(before), update)
                # _apply_update may pop phone_channel on $unset of lock fields; keep doc complete.
                self._write_doc(cur, before["_id"], after)
                conn.commit()
        return after if return_document == AFTER else before


users_collection = PostgresUsersCollection()
