"""Persistenza SQLite (WAL mode) per scuole, avvisi, deduplica e preferenze Telegram."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from autointerpelli.matching import is_notice_open
from autointerpelli.models import EnrichedNotice, School

ROME_TZ = ZoneInfo("Europe/Rome")


def utc_now_iso() -> str:
    """Timestamp UTC ISO-8601 compatto."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    """Wrapper thread-safe per SQLite."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS schools (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    provincia TEXT NOT NULL,
                    comune TEXT NOT NULL,
                    zone_key TEXT NOT NULL,
                    school_types TEXT NOT NULL DEFAULT '[]',
                    website_url TEXT NOT NULL DEFAULT '',
                    argo_cod_cli TEXT NOT NULL DEFAULT '',
                    spaggiari_albo_url TEXT NOT NULL DEFAULT '',
                    nuvola_url TEXT NOT NULL DEFAULT '',
                    wp_api_url TEXT NOT NULL DEFAULT '',
                    interpelli_url TEXT NOT NULL DEFAULT '',
                    extra_urls TEXT NOT NULL DEFAULT '[]',
                    connectors TEXT NOT NULL DEFAULT '[]',
                    last_discovered_at TEXT NOT NULL DEFAULT '',
                    last_ok_at TEXT NOT NULL DEFAULT '',
                    consecutive_errors INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS notices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL DEFAULT '',
                    school_code TEXT NOT NULL DEFAULT '',
                    school_name TEXT NOT NULL DEFAULT '',
                    comune TEXT NOT NULL DEFAULT '',
                    provincia TEXT NOT NULL DEFAULT '',
                    zone_key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    dedup_key TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    published_date TEXT NOT NULL DEFAULT '',
                    deadline TEXT NOT NULL DEFAULT '',
                    deadline_dt TEXT NOT NULL DEFAULT '',
                    hours_info TEXT NOT NULL DEFAULT '',
                    apply_url TEXT NOT NULL DEFAULT '',
                    matched_classes TEXT NOT NULL DEFAULT '[]',
                    snippet TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    notified_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_notices_dedup ON notices(dedup_key, first_seen_at);
                CREATE INDEX IF NOT EXISTS idx_notices_zone ON notices(zone_key, first_seen_at);

                CREATE TABLE IF NOT EXISTS muted_schools (
                    chat_id INTEGER NOT NULL,
                    school_key TEXT NOT NULL,
                    school_name TEXT NOT NULL,
                    muted_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, school_key)
                );

                CREATE TABLE IF NOT EXISTS chat_prefs (
                    chat_id INTEGER PRIMARY KEY,
                    enabled_classes TEXT,
                    enabled_zones TEXT
                );

                CREATE TABLE IF NOT EXISTS notice_status (
                    chat_id INTEGER NOT NULL,
                    notice_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reminded_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (chat_id, notice_id)
                );

                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Migrazioni idempotenti per DB esistenti
            notice_cols = {
                row["name"] for row in cur.execute("PRAGMA table_info(notices)").fetchall()
            }
            if "published_date" not in notice_cols:
                cur.execute("ALTER TABLE notices ADD COLUMN published_date TEXT NOT NULL DEFAULT ''")
            if "deadline_dt" not in notice_cols:
                cur.execute("ALTER TABLE notices ADD COLUMN deadline_dt TEXT NOT NULL DEFAULT ''")

            status_cols = {
                row["name"] for row in cur.execute("PRAGMA table_info(notice_status)").fetchall()
            }
            if "reminded_at" not in status_cols:
                cur.execute("ALTER TABLE notice_status ADD COLUMN reminded_at TEXT NOT NULL DEFAULT ''")

            self._conn.commit()

    # --- Meta ---

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    def is_seeded(self) -> bool:
        return self.get_meta("seeded") == "1"

    def mark_seeded(self) -> None:
        self.set_meta("seeded", "1")

    # --- Schools ---

    def upsert_school(self, school: School) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO schools (
                    code, name, provincia, comune, zone_key, school_types,
                    website_url, argo_cod_cli, spaggiari_albo_url, nuvola_url,
                    wp_api_url, interpelli_url, extra_urls, connectors, last_discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    provincia = excluded.provincia,
                    comune = excluded.comune,
                    zone_key = excluded.zone_key,
                    school_types = excluded.school_types,
                    website_url = excluded.website_url,
                    argo_cod_cli = excluded.argo_cod_cli,
                    spaggiari_albo_url = excluded.spaggiari_albo_url,
                    nuvola_url = excluded.nuvola_url,
                    wp_api_url = excluded.wp_api_url,
                    interpelli_url = excluded.interpelli_url,
                    extra_urls = excluded.extra_urls,
                    connectors = excluded.connectors,
                    last_discovered_at = excluded.last_discovered_at
                """,
                (
                    school.code,
                    school.name,
                    school.provincia,
                    school.comune,
                    school.zone_key,
                    json.dumps(school.school_types),
                    school.website_url,
                    school.argo_cod_cli,
                    school.spaggiari_albo_url,
                    school.nuvola_url,
                    school.wp_api_url,
                    school.interpelli_url,
                    json.dumps(school.extra_urls),
                    json.dumps(school.connectors),
                    school.last_discovered_at or utc_now_iso(),
                ),
            )
            self._conn.commit()

    def _row_to_school(self, row: sqlite3.Row) -> School:
        return School(
            code=row["code"],
            name=row["name"],
            provincia=row["provincia"],
            comune=row["comune"],
            zone_key=row["zone_key"],
            school_types=json.loads(row["school_types"] or "[]"),
            website_url=row["website_url"],
            argo_cod_cli=row["argo_cod_cli"],
            spaggiari_albo_url=row["spaggiari_albo_url"],
            nuvola_url=row["nuvola_url"],
            wp_api_url=row["wp_api_url"],
            interpelli_url=row["interpelli_url"],
            extra_urls=json.loads(row["extra_urls"] or "[]"),
            connectors=json.loads(row["connectors"] or "[]"),
            last_discovered_at=row["last_discovered_at"],
            last_ok_at=row["last_ok_at"],
            consecutive_errors=row["consecutive_errors"],
            last_error=row["last_error"],
        )

    def get_schools(self, zone_keys: list[str] | None = None) -> list[School]:
        with self._lock:
            if zone_keys:
                placeholders = ",".join("?" for _ in zone_keys)
                rows = self._conn.execute(
                    f"SELECT * FROM schools WHERE zone_key IN ({placeholders}) ORDER BY zone_key, name",
                    zone_keys,
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM schools ORDER BY zone_key, name"
                ).fetchall()
            return [self._row_to_school(r) for r in rows]

    def record_school_health(self, code: str, ok: bool, error: str = "") -> None:
        with self._lock:
            if ok:
                self._conn.execute(
                    "UPDATE schools SET last_ok_at = ?, consecutive_errors = 0, last_error = '' WHERE code = ?",
                    (utc_now_iso(), code),
                )
            else:
                self._conn.execute(
                    "UPDATE schools SET consecutive_errors = consecutive_errors + 1, last_error = ? WHERE code = ?",
                    (error[:400], code),
                )
            self._conn.commit()

    # --- Notices ---

    def notice_exists_by_url(self, url: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM notices WHERE url = ? LIMIT 1", (url,)).fetchone()
            return row is not None

    def has_recent_dedup_key(self, dedup_key: str, hours: int = 72) -> bool:
        if not dedup_key:
            return False
        cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM notices WHERE dedup_key = ? AND first_seen_at >= ? AND matched_classes != '[]' LIMIT 1",
                (dedup_key, cutoff),
            ).fetchone()
            return row is not None

    def insert_notice(self, notice: EnrichedNotice, mark_notified: bool = False) -> int | None:
        now = notice.first_seen_at or utc_now_iso()
        notified_at = now if mark_notified else notice.notified_at
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO notices (
                        source_type, source_id, school_code, school_name, comune,
                        provincia, zone_key, title, url, dedup_key, published_at,
                        published_date, deadline, deadline_dt, hours_info, apply_url,
                        matched_classes, snippet, first_seen_at, notified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        notice.source_type,
                        notice.source_id,
                        notice.school_code,
                        notice.school_name,
                        notice.comune,
                        notice.provincia,
                        notice.zone_key,
                        notice.title,
                        notice.url,
                        notice.dedup_key,
                        notice.published_at,
                        notice.published_date,
                        notice.deadline,
                        notice.deadline_dt,
                        notice.hours_info,
                        notice.apply_url,
                        json.dumps(notice.matched_classes),
                        notice.snippet[:600],
                        now,
                        notified_at,
                    ),
                )
                self._conn.commit()
                notice.db_id = cur.lastrowid
                notice.first_seen_at = now
                notice.notified_at = notified_at
                return notice.db_id
            except sqlite3.IntegrityError:
                return None

    def mark_notified(self, notice_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE notices SET notified_at = ? WHERE id = ?",
                (utc_now_iso(), notice_id),
            )
            self._conn.commit()

    def _row_to_notice(self, row: sqlite3.Row) -> EnrichedNotice:
        return EnrichedNotice(
            db_id=row["id"],
            source_type=row["source_type"],
            source_id=row["source_id"],
            school_code=row["school_code"],
            school_name=row["school_name"],
            comune=row["comune"],
            provincia=row["provincia"],
            zone_key=row["zone_key"],
            title=row["title"],
            url=row["url"],
            dedup_key=row["dedup_key"],
            published_at=row["published_at"],
            published_date=row["published_date"],
            deadline=row["deadline"],
            deadline_dt=row["deadline_dt"],
            hours_info=row["hours_info"],
            apply_url=row["apply_url"],
            matched_classes=json.loads(row["matched_classes"] or "[]"),
            snippet=row["snippet"],
            first_seen_at=row["first_seen_at"],
            notified_at=row["notified_at"],
        )

    def get_recent_notices(
        self,
        limit: int = 10,
        classes: list[str] | None = None,
        zones: list[str] | None = None,
    ) -> list[EnrichedNotice]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM notices
                WHERE matched_classes != '[]'
                ORDER BY COALESCE(NULLIF(published_date, ''), substr(first_seen_at, 1, 10)) DESC, id DESC
                LIMIT ?
                """,
                (max(limit * 10, 120),),
            ).fetchall()
            out: list[EnrichedNotice] = []
            for r in rows:
                notice = self._row_to_notice(r)
                if zones is not None and notice.zone_key not in zones:
                    continue
                if classes is not None and not any(c in classes for c in notice.matched_classes):
                    continue
                out.append(notice)
                if len(out) >= limit:
                    break
            return out

    def get_open_notices(
        self,
        limit: int = 25,
        classes: list[str] | None = None,
        zones: list[str] | None = None,
        now_local: datetime | None = None,
    ) -> list[EnrichedNotice]:
        now = now_local or datetime.now(ROME_TZ)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notices WHERE matched_classes != '[]' ORDER BY id DESC"
            ).fetchall()
            open_list: list[EnrichedNotice] = []
            for r in rows:
                notice = self._row_to_notice(r)
                if zones is not None and notice.zone_key not in zones:
                    continue
                if classes is not None and not any(c in classes for c in notice.matched_classes):
                    continue
                if is_notice_open(notice.published_date, notice.deadline_dt, now):
                    open_list.append(notice)

            def _sort_key(n: EnrichedNotice) -> tuple[int, str, int, int]:
                pub_num = 0
                if n.published_date:
                    try:
                        pub_num = int(n.published_date[:10].replace("-", ""))
                    except ValueError:
                        pub_num = 0
                return (
                    0 if n.deadline_dt else 1,
                    n.deadline_dt or "9999-99-99T99:99",
                    -pub_num,
                    -(n.db_id or 0),
                )

            open_list.sort(key=_sort_key)
            return open_list[:limit]

    def get_due_reminders(
        self,
        now_rome_iso: str,
        window_end_iso: str,
    ) -> list[tuple[int, EnrichedNotice]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.chat_id, n.* FROM notices n
                JOIN notice_status s ON s.notice_id = n.id
                WHERE s.status = 'saved'
                  AND s.reminded_at = ''
                  AND n.deadline_dt != ''
                  AND n.deadline_dt >= ?
                  AND n.deadline_dt <= ?
                ORDER BY n.deadline_dt ASC
                """,
                (now_rome_iso, window_end_iso),
            ).fetchall()
            return [(int(r["chat_id"]), self._row_to_notice(r)) for r in rows]

    def mark_reminded(self, chat_id: int, notice_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE notice_status SET reminded_at = ? WHERE chat_id = ? AND notice_id = ?",
                (utc_now_iso(), chat_id, notice_id),
            )
            self._conn.commit()

    def get_notice_by_id(self, notice_id: int) -> EnrichedNotice | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
            return self._row_to_notice(row) if row else None

    def get_notice_status(self, chat_id: int, notice_id: int) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM notice_status WHERE chat_id = ? AND notice_id = ?",
                (chat_id, notice_id),
            ).fetchone()
            return str(row["status"]) if row else ""

    def set_notice_status(self, chat_id: int, notice_id: int, status: str) -> None:
        with self._lock:
            if not status:
                self._conn.execute(
                    "DELETE FROM notice_status WHERE chat_id = ? AND notice_id = ?",
                    (chat_id, notice_id),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO notice_status(chat_id, notice_id, status, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(chat_id, notice_id) DO UPDATE SET
                        status = excluded.status,
                        updated_at = excluded.updated_at
                    """,
                    (chat_id, notice_id, status, utc_now_iso()),
                )
            self._conn.commit()

    def get_notices_by_status(
        self,
        chat_id: int,
        status: str,
        limit: int = 15,
    ) -> list[EnrichedNotice]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT n.* FROM notices n
                JOIN notice_status s ON s.notice_id = n.id
                WHERE s.chat_id = ? AND s.status = ?
                ORDER BY s.updated_at DESC
                LIMIT ?
                """,
                (chat_id, status, limit),
            ).fetchall()
            return [self._row_to_notice(r) for r in rows]

    def count_notices(self, only_matched: bool = True) -> int:
        with self._lock:
            if only_matched:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM notices WHERE matched_classes != '[]'"
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM notices").fetchone()
            return int(row["cnt"]) if row else 0

    # --- Muting & Per-Chat Preferences ---

    def mute_school(self, chat_id: int, school_key: str, school_name: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO muted_schools(chat_id, school_key, school_name, muted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, school_key) DO UPDATE SET school_name = excluded.school_name
                """,
                (chat_id, school_key, school_name, utc_now_iso()),
            )
            self._conn.commit()

    def unmute_school(self, chat_id: int, school_key: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM muted_schools WHERE chat_id = ? AND school_key = ?",
                (chat_id, school_key),
            )
            self._conn.commit()

    def get_muted_schools(self, chat_id: int) -> list[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT school_key, school_name FROM muted_schools WHERE chat_id = ? ORDER BY school_name",
                (chat_id,),
            ).fetchall()
            return [(r["school_key"], r["school_name"]) for r in rows]

    def is_school_muted(self, chat_id: int, school_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM muted_schools WHERE chat_id = ? AND school_key = ? LIMIT 1",
                (chat_id, school_key),
            ).fetchone()
            return row is not None

    def get_chat_prefs(
        self,
        chat_id: int,
        default_classes: list[str],
        default_zones: list[str],
    ) -> tuple[list[str], list[str]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT enabled_classes, enabled_zones FROM chat_prefs WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if not row:
                return list(default_classes), list(default_zones)
            classes = (
                json.loads(row["enabled_classes"])
                if row["enabled_classes"] is not None
                else list(default_classes)
            )
            zones = (
                json.loads(row["enabled_zones"])
                if row["enabled_zones"] is not None
                else list(default_zones)
            )
            return classes, zones

    def set_chat_prefs(
        self,
        chat_id: int,
        enabled_classes: list[str] | None = None,
        enabled_zones: list[str] | None = None,
    ) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT enabled_classes, enabled_zones FROM chat_prefs WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            cur_classes = row["enabled_classes"] if row else None
            cur_zones = row["enabled_zones"] if row else None
            new_classes = json.dumps(enabled_classes) if enabled_classes is not None else cur_classes
            new_zones = json.dumps(enabled_zones) if enabled_zones is not None else cur_zones
            self._conn.execute(
                """
                INSERT INTO chat_prefs(chat_id, enabled_classes, enabled_zones)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    enabled_classes = excluded.enabled_classes,
                    enabled_zones = excluded.enabled_zones
                """,
                (chat_id, new_classes, new_zones),
            )
            self._conn.commit()

    # --- Feedback / Richieste in chat ---

    def save_feedback(self, chat_id: int, sender_name: str, text: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO feedback(chat_id, sender_name, text, created_at) VALUES (?, ?, ?, ?)",
                (chat_id, sender_name, text, utc_now_iso()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_feedback(self, limit: int = 20) -> list[tuple[int, str, str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id, sender_name, text, created_at FROM feedback ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [(int(r["chat_id"]), str(r["sender_name"]), str(r["text"]), str(r["created_at"])) for r in rows]
