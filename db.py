from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
from typing import Any

import aiosqlite
import asyncpg

from config import settings
from loader import registry
from privacy import scrub_pii

logger = logging.getLogger("atlas.db")

_pg_pool: asyncpg.Pool | None = None

VALID_PURPOSES = {"study", "tourism", "work", "visit", "other"}
VALID_HOUSING = {"dorm", "hotel", "private", "other"}

# Резервная схема SQLite (для автономного запуска без развёрнутого сервера PostgreSQL)
SQLITE_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS countries (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    flag        TEXT NOT NULL DEFAULT '',
    languages   TEXT NOT NULL DEFAULT '[]',
    cards_count INTEGER NOT NULL DEFAULT 0,
    synced_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS universities (
    id           TEXT PRIMARY KEY,
    country_code TEXT NOT NULL REFERENCES countries(code) ON UPDATE CASCADE ON DELETE RESTRICT,
    name         TEXT NOT NULL,
    short_name   TEXT NOT NULL,
    city         TEXT NOT NULL,
    points_count INTEGER NOT NULL DEFAULT 0,
    synced_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    tg_id         INTEGER PRIMARY KEY,
    consent_given INTEGER NOT NULL DEFAULT 0,
    lang          TEXT NOT NULL DEFAULT 'ru',
    citizenship   TEXT NOT NULL DEFAULT 'UZ',
    destination   TEXT NOT NULL DEFAULT 'BY',
    university_id TEXT REFERENCES universities(id) ON UPDATE CASCADE ON DELETE SET NULL,
    purpose       TEXT NOT NULL DEFAULT 'study',
    housing_type  TEXT NOT NULL DEFAULT 'dorm',
    entry_via_rf  INTEGER NOT NULL DEFAULT 0,
    arrival_date  TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_progress (
    tg_id       INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    step_id     TEXT NOT NULL,
    completed   INTEGER NOT NULL DEFAULT 0,
    reminded_at TEXT,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (tg_id, step_id)
);

CREATE TABLE IF NOT EXISTS tickets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id             INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    university_id     TEXT REFERENCES universities(id) ON UPDATE CASCADE ON DELETE SET NULL,
    question_scrubbed TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'open',
    reply_text        TEXT,
    created_at        TEXT NOT NULL,
    replied_at        TEXT
);

CREATE TABLE IF NOT EXISTS analytics_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type    TEXT NOT NULL,
    university_id TEXT REFERENCES universities(id) ON UPDATE CASCADE ON DELETE SET NULL,
    country_code  TEXT,
    topic         TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nla_snapshots (
    url          TEXT PRIMARY KEY,
    country_code TEXT NOT NULL REFERENCES countries(code) ON UPDATE CASCADE ON DELETE CASCADE,
    name         TEXT NOT NULL,
    content_hash TEXT,
    http_status  INTEGER NOT NULL DEFAULT 0,
    changed      INTEGER NOT NULL DEFAULT 0,
    last_checked TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_active_arrivals ON users (arrival_date);
CREATE INDEX IF NOT EXISTS idx_tickets_status_created ON tickets (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tickets_tg_id ON tickets (tg_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_analytics_event_topic ON analytics_events (event_type, topic);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_optional_date(raw: str | date | None) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _normalize_university_id(uni_id: str | None) -> str | None:
    if not uni_id:
        return None
    cleaned = uni_id.strip()
    if not cleaned:
        return None
    if registry.universities and cleaned not in registry.universities:
        return None
    return cleaned


def _serialize_row(record: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in dict(record).items():
        if isinstance(v, datetime):
            out[k] = v.astimezone(timezone.utc).isoformat(timespec="seconds")
        elif isinstance(v, date):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


async def _sqlite_connect() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(settings.db_path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def _require_pool() -> asyncpg.Pool:
    if _pg_pool is None:
        raise RuntimeError("Пул соединений PostgreSQL не инициализирован. Вызовите await db.init_db().")
    return _pg_pool


def get_backend_info() -> dict[str, Any]:
    """Возвращает диагностическую информацию об активной СУБД."""
    if _pg_pool is not None:
        return {
            "backend": "postgresql",
            "driver": "asyncpg",
            "pool_min": settings.db_pool_min,
            "pool_max": settings.db_pool_max,
        }
    return {
        "backend": "sqlite",
        "driver": "aiosqlite",
        "file": str(settings.db_path.name),
    }


async def init_db() -> None:
    """Инициализирует пул соединений PostgreSQL (или резервный SQLite), создаёт схему и синхронизирует справочники."""
    global _pg_pool
    if settings.use_postgres:
        if _pg_pool is None:
            _pg_pool = await asyncpg.create_pool(
                dsn=settings.database_url.strip(),
                min_size=settings.db_pool_min,
                max_size=settings.db_pool_max,
                command_timeout=30.0,
            )
        schema_sql = settings.sql_schema_path.read_text(encoding="utf-8")
        async with _pg_pool.acquire() as conn:
            await conn.execute(schema_sql)
        logger.info("СУБД PostgreSQL инициализирована (пул asyncpg %d..%d).", settings.db_pool_min, settings.db_pool_max)
    else:
        if _pg_pool is not None:
            await _pg_pool.close()
            _pg_pool = None
        conn = await _sqlite_connect()
        try:
            await conn.executescript(SQLITE_SCHEMA_SQL)
            await conn.commit()
        finally:
            await conn.close()
        logger.info("Используется локальная СУБД SQLite (%s).", settings.db_path)

    await sync_reference_catalogs()


async def close_db() -> None:
    """Корректно закрывает пул соединений PostgreSQL при завершении приложения."""
    global _pg_pool
    if _pg_pool is not None:
        await _pg_pool.close()
        _pg_pool = None
        logger.info("Пул соединений PostgreSQL закрыт.")


async def sync_reference_catalogs() -> dict[str, int]:
    """Синхронизирует справочники стран и вузов из ModuleRegistry в реляционные таблицы БД."""
    countries = list(registry.countries.values())
    universities = list(registry.universities.values())

    if _pg_pool is not None:
        async with _pg_pool.acquire() as conn:
            async with conn.transaction():
                for c in countries:
                    await conn.execute(
                        """
                        INSERT INTO countries (code, name, flag, languages, cards_count, synced_at)
                        VALUES ($1, $2, $3, $4, $5, NOW())
                        ON CONFLICT (code) DO UPDATE SET
                            name = EXCLUDED.name,
                            flag = EXCLUDED.flag,
                            languages = EXCLUDED.languages,
                            cards_count = EXCLUDED.cards_count,
                            synced_at = NOW()
                        """,
                        c.code.upper(),
                        c.name,
                        c.flag,
                        c.languages,
                        len(c.cards),
                    )
                for u in universities:
                    code = u.country_code.upper()
                    await conn.execute(
                        """
                        INSERT INTO countries (code, name)
                        VALUES ($1, $1)
                        ON CONFLICT (code) DO NOTHING
                        """,
                        code,
                    )
                    await conn.execute(
                        """
                        INSERT INTO universities (id, country_code, name, short_name, city, points_count, synced_at)
                        VALUES ($1, $2, $3, $4, $5, $6, NOW())
                        ON CONFLICT (id) DO UPDATE SET
                            country_code = EXCLUDED.country_code,
                            name = EXCLUDED.name,
                            short_name = EXCLUDED.short_name,
                            city = EXCLUDED.city,
                            points_count = EXCLUDED.points_count,
                            synced_at = NOW()
                        """,
                        u.id,
                        code,
                        u.name,
                        u.short_name,
                        u.city,
                        len(u.map_points),
                    )
    else:
        now = _now_iso()
        conn = await _sqlite_connect()
        try:
            for c in countries:
                await conn.execute(
                    """
                    INSERT INTO countries (code, name, flag, languages, cards_count, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = excluded.name,
                        flag = excluded.flag,
                        languages = excluded.languages,
                        cards_count = excluded.cards_count,
                        synced_at = excluded.synced_at
                    """,
                    (
                        c.code.upper(),
                        c.name,
                        c.flag,
                        json.dumps(c.languages, ensure_ascii=False),
                        len(c.cards),
                        now,
                    ),
                )
            for u in universities:
                code = u.country_code.upper()
                await conn.execute(
                    "INSERT INTO countries (code, name, synced_at) VALUES (?, ?, ?) ON CONFLICT(code) DO NOTHING",
                    (code, code, now),
                )
                await conn.execute(
                    """
                    INSERT INTO universities (id, country_code, name, short_name, city, points_count, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        country_code = excluded.country_code,
                        name = excluded.name,
                        short_name = excluded.short_name,
                        city = excluded.city,
                        points_count = excluded.points_count,
                        synced_at = excluded.synced_at
                    """,
                    (u.id, code, u.name, u.short_name, u.city, len(u.map_points), now),
                )
            await conn.commit()
        finally:
            await conn.close()

    return {"countries": len(countries), "universities": len(universities)}


async def get_user(tg_id: int) -> dict | None:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM users WHERE tg_id = $1", tg_id)
            return _serialize_row(row) if row else None

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["consent_given"] = bool(d["consent_given"])
        d["entry_via_rf"] = bool(d["entry_via_rf"])
        return d
    finally:
        await conn.close()


async def upsert_user(tg_id: int, **fields) -> dict:
    existing = await get_user(tg_id)
    data: dict[str, Any] = {
        "consent_given": False,
        "lang": "ru",
        "citizenship": "UZ",
        "destination": "BY",
        "university_id": _normalize_university_id("vsu_vitebsk"),
        "purpose": "study",
        "housing_type": "dorm",
        "entry_via_rf": False,
        "arrival_date": None,
    }
    if existing:
        for k in data:
            if k in existing:
                data[k] = existing[k]
    for k, v in fields.items():
        if k in data:
            data[k] = v

    consent_bool = bool(data["consent_given"])
    via_rf_bool = bool(data["entry_via_rf"])
    lang = str(data["lang"] or "ru").strip()[:8] or "ru"
    citizenship = str(data["citizenship"] or "UZ").strip().upper()[:8] or "UZ"
    destination = str(data["destination"] or "BY").strip().upper()[:8] or "BY"
    uni_id = _normalize_university_id(data["university_id"])
    purpose = str(data["purpose"] or "study").strip().lower()
    if purpose not in VALID_PURPOSES:
        purpose = "other"
    housing = str(data["housing_type"] or "dorm").strip().lower()
    if housing not in VALID_HOUSING:
        housing = "other"
    parsed_arrival = _parse_optional_date(data["arrival_date"])

    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO users (
                    tg_id, consent_given, lang, citizenship, destination,
                    university_id, purpose, housing_type, entry_via_rf, arrival_date
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (tg_id) DO UPDATE SET
                    consent_given = EXCLUDED.consent_given,
                    lang = EXCLUDED.lang,
                    citizenship = EXCLUDED.citizenship,
                    destination = EXCLUDED.destination,
                    university_id = EXCLUDED.university_id,
                    purpose = EXCLUDED.purpose,
                    housing_type = EXCLUDED.housing_type,
                    entry_via_rf = EXCLUDED.entry_via_rf,
                    arrival_date = EXCLUDED.arrival_date
                RETURNING *
                """,
                tg_id,
                consent_bool,
                lang,
                citizenship,
                destination,
                uni_id,
                purpose,
                housing,
                via_rf_bool,
                parsed_arrival,
            )
            return _serialize_row(row) if row else {"tg_id": tg_id, **data}

    now = _now_iso()
    arrival_iso = parsed_arrival.isoformat() if parsed_arrival else None
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            """
            INSERT INTO users (
                tg_id, consent_given, lang, citizenship, destination,
                university_id, purpose, housing_type, entry_via_rf, arrival_date, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                consent_given = excluded.consent_given,
                lang = excluded.lang,
                citizenship = excluded.citizenship,
                destination = excluded.destination,
                university_id = excluded.university_id,
                purpose = excluded.purpose,
                housing_type = excluded.housing_type,
                entry_via_rf = excluded.entry_via_rf,
                arrival_date = excluded.arrival_date,
                updated_at = excluded.updated_at
            """,
            (
                tg_id,
                int(consent_bool),
                lang,
                citizenship,
                destination,
                uni_id,
                purpose,
                housing,
                int(via_rf_bool),
                arrival_iso,
                now,
            ),
        )
        await conn.commit()
    finally:
        await conn.close()
    return await get_user(tg_id) or {"tg_id": tg_id, **data}


async def delete_user_data(tg_id: int) -> None:
    """
    Право на забвение (Закон РБ № 99-З): безвозвратное каскадное удаление профиля.
    Записи в checklist_progress и tickets удаляются автоматически через ON DELETE CASCADE.
    """
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM users WHERE tg_id = $1", tg_id)
        return

    conn = await _sqlite_connect()
    try:
        await conn.execute("DELETE FROM users WHERE tg_id = ?", (tg_id,))
        await conn.commit()
    finally:
        await conn.close()


async def get_checklist_progress(tg_id: int) -> dict[str, bool]:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            rows = await conn.fetch(
                "SELECT step_id, completed FROM checklist_progress WHERE tg_id = $1",
                tg_id,
            )
            return {r["step_id"]: bool(r["completed"]) for r in rows}

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute(
            "SELECT step_id, completed FROM checklist_progress WHERE tg_id = ?",
            (tg_id,),
        )
        rows = await cur.fetchall()
        return {r[0]: bool(r[1]) for r in rows}
    finally:
        await conn.close()


async def toggle_step(tg_id: int, step_id: str, completed: bool) -> None:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO users (tg_id) VALUES ($1) ON CONFLICT (tg_id) DO NOTHING",
                    tg_id,
                )
                await conn.execute(
                    """
                    INSERT INTO checklist_progress (tg_id, step_id, completed)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (tg_id, step_id) DO UPDATE SET completed = EXCLUDED.completed
                    """,
                    tg_id,
                    step_id,
                    bool(completed),
                )
        return

    now = _now_iso()
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            "INSERT INTO users (tg_id, updated_at) VALUES (?, ?) ON CONFLICT(tg_id) DO NOTHING",
            (tg_id, now),
        )
        await conn.execute(
            """
            INSERT INTO checklist_progress (tg_id, step_id, completed, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(tg_id, step_id) DO UPDATE SET
                completed = excluded.completed,
                updated_at = excluded.updated_at
            """,
            (tg_id, step_id, int(bool(completed)), now),
        )
        await conn.commit()
    finally:
        await conn.close()


async def mark_step_reminded(tg_id: int, step_id: str) -> None:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO users (tg_id) VALUES ($1) ON CONFLICT (tg_id) DO NOTHING",
                    tg_id,
                )
                await conn.execute(
                    """
                    INSERT INTO checklist_progress (tg_id, step_id, completed, reminded_at)
                    VALUES ($1, $2, FALSE, NOW())
                    ON CONFLICT (tg_id, step_id) DO UPDATE SET reminded_at = NOW()
                    """,
                    tg_id,
                    step_id,
                )
        return

    now = _now_iso()
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            "INSERT INTO users (tg_id, updated_at) VALUES (?, ?) ON CONFLICT(tg_id) DO NOTHING",
            (tg_id, now),
        )
        await conn.execute(
            """
            INSERT INTO checklist_progress (tg_id, step_id, completed, reminded_at, updated_at)
            VALUES (?, ?, 0, ?, ?)
            ON CONFLICT(tg_id, step_id) DO UPDATE SET
                reminded_at = excluded.reminded_at,
                updated_at = excluded.updated_at
            """,
            (tg_id, step_id, now, now),
        )
        await conn.commit()
    finally:
        await conn.close()


async def get_users_with_arrival() -> list[dict]:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM users WHERE consent_given = TRUE AND arrival_date IS NOT NULL"
            )
            return [_serialize_row(r) for r in rows]

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute(
            "SELECT * FROM users WHERE consent_given = 1 AND arrival_date IS NOT NULL AND arrival_date != ''"
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["consent_given"] = bool(d["consent_given"])
            d["entry_via_rf"] = bool(d["entry_via_rf"])
            out.append(d)
        return out
    finally:
        await conn.close()


async def was_reminded(tg_id: int, step_id: str) -> bool:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            row = await conn.fetchrow(
                "SELECT completed, reminded_at FROM checklist_progress WHERE tg_id = $1 AND step_id = $2",
                tg_id,
                step_id,
            )
            if not row:
                return False
            return bool(row["completed"]) or (row["reminded_at"] is not None)

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute(
            "SELECT completed, reminded_at FROM checklist_progress WHERE tg_id = ? AND step_id = ?",
            (tg_id, step_id),
        )
        row = await cur.fetchone()
        if not row:
            return False
        return bool(row[0]) or bool(row[1])
    finally:
        await conn.close()


async def create_ticket(tg_id: int, university_id: str | None, question_scrubbed: str) -> int:
    clean_question, _ = scrub_pii(question_scrubbed)
    clean_question = clean_question.strip() or "[пустое обращение]"
    uni_id = _normalize_university_id(university_id)

    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO users (tg_id) VALUES ($1) ON CONFLICT (tg_id) DO NOTHING",
                    tg_id,
                )
                ticket_id = await conn.fetchval(
                    """
                    INSERT INTO tickets (tg_id, university_id, question_scrubbed, status)
                    VALUES ($1, $2, $3, 'open')
                    RETURNING id
                    """,
                    tg_id,
                    uni_id,
                    clean_question,
                )
                return int(ticket_id)

    now = _now_iso()
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            "INSERT INTO users (tg_id, updated_at) VALUES (?, ?) ON CONFLICT(tg_id) DO NOTHING",
            (tg_id, now),
        )
        cur = await conn.execute(
            """
            INSERT INTO tickets (tg_id, university_id, question_scrubbed, status, created_at)
            VALUES (?, ?, ?, 'open', ?)
            """,
            (tg_id, uni_id, clean_question, now),
        )
        await conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        await conn.close()


async def list_tickets(limit: int = 50) -> list[dict]:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM tickets ORDER BY id DESC LIMIT $1",
                limit,
            )
            return [_serialize_row(r) for r in rows]

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute("SELECT * FROM tickets ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def list_user_tickets(tg_id: int, limit: int = 20) -> list[dict]:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, university_id, question_scrubbed, status, reply_text, created_at, replied_at
                FROM tickets
                WHERE tg_id = $1
                ORDER BY id DESC
                LIMIT $2
                """,
                tg_id,
                limit,
            )
            return [_serialize_row(r) for r in rows]

    conn = await _sqlite_connect()
    try:
        cur = await conn.execute(
            """
            SELECT id, university_id, question_scrubbed, status, reply_text, created_at, replied_at
            FROM tickets
            WHERE tg_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (tg_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def reply_ticket(ticket_id: int, reply_text: str) -> dict | None:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE tickets
                SET status = 'answered', reply_text = $1, replied_at = NOW()
                WHERE id = $2
                RETURNING *
                """,
                reply_text,
                ticket_id,
            )
            return _serialize_row(row) if row else None

    now = _now_iso()
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            """
            UPDATE tickets
            SET status = 'answered', reply_text = ?, replied_at = ?
            WHERE id = ?
            """,
            (reply_text, now, ticket_id),
        )
        await conn.commit()
        cur = await conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def log_event(
    event_type: str,
    university_id: str | None = None,
    country_code: str | None = None,
    topic: str | None = None,
) -> None:
    """Полностью обезличенная аналитика (без tg_id и ПД) для панели вуза."""
    uni_id = _normalize_university_id(university_id)
    c_code = country_code.strip().upper()[:8] if country_code else None

    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO analytics_events (event_type, university_id, country_code, topic)
                VALUES ($1, $2, $3, $4)
                """,
                event_type,
                uni_id,
                c_code,
                topic,
            )
        return

    conn = await _sqlite_connect()
    try:
        await conn.execute(
            """
            INSERT INTO analytics_events (event_type, university_id, country_code, topic, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_type, uni_id, c_code, topic, _now_iso()),
        )
        await conn.commit()
    finally:
        await conn.close()


async def save_nla_snapshot(
    url: str,
    country_code: str,
    name: str,
    content_hash: str | None,
    http_status: int,
) -> bool:
    """Сохраняет хэш страницы НПА. Возвращает True, если обнаружено изменение контента."""
    code = country_code.strip().upper()[:8] or "BY"

    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO countries (code, name) VALUES ($1, $1) ON CONFLICT (code) DO NOTHING",
                    code,
                )
                prev_hash = await conn.fetchval(
                    "SELECT content_hash FROM nla_snapshots WHERE url = $1",
                    url,
                )
                changed = bool(prev_hash and content_hash and prev_hash != content_hash)
                await conn.execute(
                    """
                    INSERT INTO nla_snapshots (url, country_code, name, content_hash, http_status, changed, last_checked)
                    VALUES ($1, $2, $3, $4, $5, $6, NOW())
                    ON CONFLICT (url) DO UPDATE SET
                        content_hash = COALESCE(EXCLUDED.content_hash, nla_snapshots.content_hash),
                        http_status = EXCLUDED.http_status,
                        changed = EXCLUDED.changed,
                        last_checked = NOW()
                    """,
                    url,
                    code,
                    name,
                    content_hash,
                    http_status,
                    changed,
                )
                return changed

    now = _now_iso()
    conn = await _sqlite_connect()
    try:
        await conn.execute(
            "INSERT INTO countries (code, name, synced_at) VALUES (?, ?, ?) ON CONFLICT(code) DO NOTHING",
            (code, code, now),
        )
        cur = await conn.execute("SELECT content_hash FROM nla_snapshots WHERE url = ?", (url,))
        row = await cur.fetchone()
        changed = bool(row and row[0] and content_hash and row[0] != content_hash)
        await conn.execute(
            """
            INSERT INTO nla_snapshots (url, country_code, name, content_hash, http_status, changed, last_checked)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                content_hash = COALESCE(excluded.content_hash, nla_snapshots.content_hash),
                http_status = excluded.http_status,
                changed = excluded.changed,
                last_checked = excluded.last_checked
            """,
            (url, code, name, content_hash, http_status, int(changed), now),
        )
        await conn.commit()
        return changed
    finally:
        await conn.close()


async def get_admin_stats() -> dict:
    if _pg_pool is not None:
        async with _require_pool().acquire() as conn:
            users_count = await conn.fetchval("SELECT COUNT(*) FROM users") or 0
            open_tickets = (
                await conn.fetchval("SELECT COUNT(*) FROM tickets WHERE status = 'open'") or 0
            )
            total_questions = (
                await conn.fetchval(
                    "SELECT COALESCE(SUM(questions_count), 0) FROM v_topic_popularity"
                )
                or 0
            )
            topic_rows = await conn.fetch(
                """
                SELECT topic, SUM(questions_count)::int AS cnt
                FROM v_topic_popularity
                GROUP BY topic
                ORDER BY cnt DESC
                LIMIT 8
                """
            )
            uni_rows = await conn.fetch(
                "SELECT * FROM v_university_ticket_summary ORDER BY total_tickets DESC, university_id"
            )
            nla_rows = await conn.fetch(
                "SELECT * FROM nla_snapshots ORDER BY country_code, name"
            )
            return {
                "db_backend": "postgresql",
                "users_count": int(users_count),
                "open_tickets": int(open_tickets),
                "total_questions": int(total_questions),
                "top_topics": [dict(r) for r in topic_rows],
                "university_workload": [
                    {
                        **dict(r),
                        "avg_reply_hours": float(r["avg_reply_hours"])
                        if r["avg_reply_hours"] is not None
                        else None,
                    }
                    for r in uni_rows
                ],
                "nla_snapshots": [_serialize_row(r) for r in nla_rows],
            }

    conn = await _sqlite_connect()
    try:
        users_count = (await (await conn.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        open_tickets = (
            await (await conn.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open'")).fetchone()
        )[0]
        total_questions = (
            await (
                await conn.execute("SELECT COUNT(*) FROM analytics_events WHERE event_type = 'ask'")
            ).fetchone()
        )[0]

        cur = await conn.execute(
            """
            SELECT COALESCE(topic, 'general') AS topic, COUNT(*) AS cnt
            FROM analytics_events
            WHERE event_type = 'ask'
            GROUP BY topic
            ORDER BY cnt DESC
            LIMIT 8
            """
        )
        top_topics = [dict(r) for r in await cur.fetchall()]

        cur = await conn.execute("SELECT * FROM nla_snapshots ORDER BY country_code, name")
        nla_snapshots = []
        for r in await cur.fetchall():
            d = dict(r)
            d["changed"] = bool(d["changed"])
            nla_snapshots.append(d)
    finally:
        await conn.close()

    return {
        "db_backend": "sqlite",
        "users_count": users_count,
        "open_tickets": open_tickets,
        "total_questions": total_questions,
        "top_topics": top_topics,
        "university_workload": [],
        "nla_snapshots": nla_snapshots,
    }
