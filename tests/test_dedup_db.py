"""Test unitari per persistenza SQLite, deduplica 72h, silent first run e preferenze chat."""

from datetime import datetime

from autointerpelli.config import AppConfig, EnvSettings, ZoneConfig
from autointerpelli.db import Database
from autointerpelli.models import EnrichedNotice, School
from autointerpelli.telegram_bot import InterpelliBot


def _make_notice(url: str, dedup_key: str = "k1", school_code: str = "TOIC8CD00E") -> EnrichedNotice:
    return EnrichedNotice(
        source_type="argo_albo",
        source_id=url,
        school_code=school_code,
        school_name="I.C. BARICCO",
        comune="TORINO",
        provincia="TORINO",
        zone_key="torino_city",
        title="Interpello ADEE",
        url=url,
        dedup_key=dedup_key,
        matched_classes=["ADEE"],
    )


def test_db_schools_and_health():
    db = Database(":memory:")
    s = School(
        code="TOIC8CD00E",
        name="I.C. BARICCO",
        provincia="TORINO",
        comune="TORINO",
        zone_key="torino_city",
        connectors=["argo_albo"],
        argo_cod_cli="SC12345",
    )
    db.upsert_school(s)
    loaded = db.get_schools(["torino_city"])
    assert len(loaded) == 1
    assert loaded[0].argo_cod_cli == "SC12345"

    db.record_school_health("TOIC8CD00E", False, "timeout")
    db.record_school_health("TOIC8CD00E", False, "timeout")
    assert db.get_schools()[0].consecutive_errors == 2
    db.record_school_health("TOIC8CD00E", True)
    assert db.get_schools()[0].consecutive_errors == 0
    db.close()


def test_db_dedup_and_seeding():
    db = Database(":memory:")
    assert not db.is_seeded()

    n1 = _make_notice("https://example.org/1", dedup_key="abc123")
    nid = db.insert_notice(n1, mark_notified=True)
    assert nid is not None
    assert db.notice_exists_by_url("https://example.org/1")
    assert db.has_recent_dedup_key("abc123", hours=72)
    # Duplicato stesso URL bloccato da UNIQUE
    assert db.insert_notice(n1) is None

    db.mark_seeded()
    assert db.is_seeded()
    db.close()


def test_db_mute_and_chat_prefs():
    db = Database(":memory:")
    cls, zones = db.get_chat_prefs(111, ["EEEE", "ADEE"], ["torino_city", "trapani_prov"])
    assert cls == ["EEEE", "ADEE"]
    assert zones == ["torino_city", "trapani_prov"]

    db.set_chat_prefs(111, enabled_classes=["ADEE"])
    cls2, zones2 = db.get_chat_prefs(111, ["EEEE", "ADEE"], ["torino_city", "trapani_prov"])
    assert cls2 == ["ADEE"]
    assert zones2 == ["torino_city", "trapani_prov"]

    db.mute_school(111, "TOIC8CD00E", "I.C. BARICCO")
    assert db.is_school_muted(111, "TOIC8CD00E")
    assert db.get_muted_schools(111) == [("TOIC8CD00E", "I.C. BARICCO")]
    db.unmute_school(111, "TOIC8CD00E")
    assert not db.is_school_muted(111, "TOIC8CD00E")
    db.close()


def test_db_notice_status_and_telegram_ux():
    db = Database(":memory:")
    notice = _make_notice("https://example.org/2", dedup_key="k2")
    notice.apply_url = "mailto:toic8cd00e@istruzione.it"
    nid = db.insert_notice(notice, mark_notified=True)
    assert nid is not None

    fetched = db.get_notice_by_id(nid)
    assert fetched is not None and fetched.db_id == nid
    assert db.get_notice_status(111, nid) == ""

    db.set_notice_status(111, nid, "saved")
    assert db.get_notice_status(111, nid) == "saved"
    assert len(db.get_notices_by_status(111, "saved")) == 1

    db.set_notice_status(111, nid, "applied")
    assert db.get_notice_status(111, nid) == "applied"
    assert len(db.get_notices_by_status(111, "saved")) == 0
    assert len(db.get_notices_by_status(111, "applied")) == 1

    db.set_notice_status(111, nid, "")
    assert db.get_notice_status(111, nid) == ""

    cfg = AppConfig(
        zones={"torino_city": ZoneConfig(enabled=True, label="Torino città", provincia="TORINO", comune="TORINO")},
        mim_dataset_url="https://example.org/test.csv",
        mim_catalog_url="https://example.org/cat",
    )
    bot = InterpelliBot(cfg, db)

    html_saved = bot.format_notice_html(fetched, status="saved")
    assert "⭐ <b>DA FARE</b>" in html_saved
    assert "<code>toic8cd00e@istruzione.it</code>" in html_saved

    html_applied = bot.format_notice_html(fetched, status="applied")
    assert "✅ <b>CANDIDATA</b>" in html_applied

    kb = bot.build_notice_keyboard(fetched, status="saved")
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    texts = [b.text for b in buttons]
    callbacks = [b.callback_data for b in buttons if b.callback_data]
    urls = [b.url for b in buttons if b.url]
    assert "📍 Mappa" in texts
    assert any("google.com/maps/search/" in u for u in urls)
    assert f"st:{nid}:saved" in callbacks
    assert f"st:{nid}:applied" in callbacks

    fid = db.save_feedback(111, "Sorella", "Vorrei anche /aperti e silenzio notturno")
    assert fid >= 1
    fbs = db.get_feedback()
    assert len(fbs) == 1
    assert fbs[0][0] == 111
    assert fbs[0][1] == "Sorella"
    assert "silenzio notturno" in fbs[0][2]
    db.close()


def test_db_open_notices_recent_order_and_reminders():
    db = Database(":memory:")
    old_n = _make_notice("https://example.org/old", dedup_key="old")
    old_n.published_date = "2025-03-18"
    old_n.deadline_dt = "2025-03-19T12:00"
    db.insert_notice(old_n, mark_notified=True)

    later_n = _make_notice("https://example.org/later", dedup_key="later")
    later_n.published_date = "2026-12-01"
    later_n.deadline_dt = "2026-12-04T12:00"
    id_later = db.insert_notice(later_n, mark_notified=True)
    assert id_later is not None

    soon_n = _make_notice("https://example.org/soon", dedup_key="soon")
    soon_n.published_date = "2026-12-01"
    soon_n.deadline_dt = "2026-12-01T17:00"
    id_soon = db.insert_notice(soon_n, mark_notified=True)
    assert id_soon is not None

    recent = db.get_recent_notices(limit=2)
    assert [n.url for n in recent] == ["https://example.org/soon", "https://example.org/later"]

    now = datetime(2026, 12, 1, 15, 0)
    open_list = db.get_open_notices(now_local=now)
    assert [n.url for n in open_list] == ["https://example.org/soon", "https://example.org/later"]

    db.set_notice_status(111, id_soon, "saved")
    db.set_notice_status(111, id_later, "saved")
    due = db.get_due_reminders("2026-12-01T15:00", "2026-12-01T18:00")
    assert len(due) == 1
    assert due[0][1].db_id == id_soon

    db.mark_reminded(111, id_soon)
    assert db.get_due_reminders("2026-12-01T15:00", "2026-12-01T18:00") == []
    db.close()


def test_admin_auth_and_env_settings(monkeypatch):
    monkeypatch.setenv("ADMIN_CHAT_ID", "")
    monkeypatch.setenv("HEARTBEAT_URL", "")
    env_empty = EnvSettings(_env_file=None)
    assert env_empty.admin_chat_id is None
    assert env_empty.heartbeat_url == ""

    monkeypatch.setenv("ADMIN_CHAT_ID", "778650566")
    monkeypatch.setenv("HEARTBEAT_URL", "https://hc-ping.com/test-uuid/")
    env_set = EnvSettings(_env_file=None)
    assert env_set.admin_chat_id == 778650566
    assert env_set.heartbeat_url == "https://hc-ping.com/test-uuid/"

    db = Database(":memory:")
    cfg = AppConfig(
        mim_dataset_url="https://x",
        mim_catalog_url="https://y",
        telegram_chat_ids=[743102837],
        admin_chat_id=778650566,
        heartbeat_url="https://hc-ping.com/test-uuid",
    )
    bot = InterpelliBot(cfg, db)
    assert bot._is_authorized(743102837) is True
    assert bot._is_authorized(778650566) is True
    assert bot._is_authorized(999999999) is False
    db.close()
