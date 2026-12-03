"""Test unitari P0 per telemetria connettori, silent parser drift e CLI doctor."""

from datetime import UTC, datetime, timedelta

from autointerpelli.__main__ import main
from autointerpelli.db import Database
from autointerpelli.models import ConnectorRunStat, School


def _seed_runs(db: Database, connector: str, item_counts: list[int]) -> None:
    base = datetime.now(UTC) - timedelta(hours=len(item_counts))
    for idx, cnt in enumerate(item_counts):
        ts = (base + timedelta(hours=idx)).isoformat(timespec="seconds")
        stat = ConnectorRunStat(
            connector=connector,
            sources_attempted=10,
            sources_ok=10,
            sources_empty=10 if cnt == 0 else 1,
            items_fetched=cnt,
            error_count=0,
        )
        db.record_connector_run(stat, run_at=ts)


def test_school_consecutive_empty_scans_tracking():
    db = Database(":memory:")
    db.upsert_school(
        School(
            code="TOIC8CD00E",
            name="I.C. TEST",
            provincia="TORINO",
            comune="TORINO",
            zone_key="torino_city",
            connectors=["argo_albo"],
        )
    )

    db.record_school_health("TOIC8CD00E", True, items_count=0)
    db.record_school_health("TOIC8CD00E", True, items_count=0)
    loaded = db.get_schools()[0]
    assert loaded.consecutive_empty_scans == 2
    assert loaded.last_non_empty_at == ""
    assert len(db.get_stale_empty_schools(min_empty_scans=2)) == 1

    db.record_school_health("TOIC8CD00E", True, items_count=4)
    loaded2 = db.get_schools()[0]
    assert loaded2.consecutive_empty_scans == 0
    assert loaded2.last_non_empty_at != ""
    assert db.get_stale_empty_schools(min_empty_scans=2) == []
    db.close()


def test_detect_connector_drift_cold_start_and_transient():
    db = Database(":memory:")
    # Cold start (< 7 runs totali): nessun falso allarme
    _seed_runs(db, "argo_albo", [100, 110, 0, 0])
    cur = {
        "argo_albo": ConnectorRunStat(
            connector="argo_albo", sources_attempted=10, sources_ok=10, sources_empty=10, items_fetched=0
        )
    }
    assert db.detect_connector_drift(cur) == []

    # Singolo calo transitorio (solo 1 run a 0): nessun allarme
    db2 = Database(":memory:")
    _seed_runs(db2, "argo_albo", [120, 115, 118, 122, 110, 125, 0])
    assert db2.detect_connector_drift(cur) == []

    db.close()
    db2.close()


def test_detect_connector_drift_zero_items_sharp_drop_and_recovery():
    db = Database(":memory:")
    _seed_runs(db, "spaggiari_albo", [80, 85, 82, 78, 90, 0, 0])
    cur_zero = {
        "spaggiari_albo": ConnectorRunStat(
            connector="spaggiari_albo", sources_attempted=10, sources_ok=10, sources_empty=10, items_fetched=0
        )
    }
    alerts = db.detect_connector_drift(cur_zero)
    assert len(alerts) == 1
    assert alerts[0].connector == "spaggiari_albo"
    assert alerts[0].reason == "zero_items"
    assert alerts[0].baseline_median == 82.0

    # Sharp drop (< 20% della mediana) per 2 cicli consecutivi
    db2 = Database(":memory:")
    _seed_runs(db2, "argo_albo", [200, 210, 195, 205, 220, 10, 12])
    cur_drop = {
        "argo_albo": ConnectorRunStat(
            connector="argo_albo", sources_attempted=10, sources_ok=10, sources_empty=8, items_fetched=12
        )
    }
    alerts2 = db2.detect_connector_drift(cur_drop)
    assert len(alerts2) == 1
    assert alerts2[0].reason == "sharp_drop"

    # Recovery: appena torna vicino alla baseline l'alert sparisce
    db2.record_connector_run(
        ConnectorRunStat(connector="argo_albo", sources_attempted=10, sources_ok=10, sources_empty=1, items_fetched=190),
    )
    cur_ok = {
        "argo_albo": ConnectorRunStat(
            connector="argo_albo", sources_attempted=10, sources_ok=10, sources_empty=1, items_fetched=190
        )
    }
    assert db2.detect_connector_drift(cur_ok) == []

    db.close()
    db2.close()


def test_connector_health_summary_and_doctor_cli(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "test.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
target_classes: ["EEEE"]
zones:
  torino_city:
    enabled: true
    label: "Torino"
    provincia: "TORINO"
    comune: "TORINO"
mim_dataset_url: "https://example.invalid/csv"
mim_catalog_url: "https://example.invalid/cat"
""",
        encoding="utf-8",
    )

    db = Database(db_path)
    _seed_runs(db, "argo_albo", [100, 102, 98, 105, 99, 101, 0])
    db.close()

    monkeypatch.setenv("DB_PATH", str(db_path))
    rc = main(["--config", str(cfg_path), "doctor"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "AutoInterpelli Doctor" in out
    assert "argo_albo" in out
    assert "DRIFT" in out


def test_dynamic_connector_ust_torino_servizi_skips_drift():
    db = Database(":memory:")
    _seed_runs(db, "ust_torino_servizi", [350, 360, 340, 355, 345, 0, 0])
    _seed_runs(db, "ust_torino_wp", [60, 62, 58, 63, 61, 0, 0])

    cur = {
        "ust_torino_servizi": ConnectorRunStat(
            connector="ust_torino_servizi", sources_attempted=1, sources_ok=1, sources_empty=1, items_fetched=0
        ),
        "ust_torino_wp": ConnectorRunStat(
            connector="ust_torino_wp", sources_attempted=1, sources_ok=1, sources_empty=1, items_fetched=0
        ),
    }
    alerts = db.detect_connector_drift(cur)
    assert len(alerts) == 1
    assert alerts[0].connector == "ust_torino_wp"

    summary = {row["connector"]: row for row in db.get_connector_health_summary()}
    assert summary["ust_torino_servizi"]["status"] == "OK"
    assert summary["ust_torino_wp"]["status"] == "DRIFT"
    db.close()
