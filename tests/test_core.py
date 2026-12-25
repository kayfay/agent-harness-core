import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from agent_harness_core import (
    AnomalyLifecycleStore,
    AntiRepetitionEngine,
    assert_checksums_unchanged,
    create_sqlite_snapshot,
    snapshot_checksums,
    verify_pal_numbers,
    verify_sqlite_integrity,
)


def test_pal_verifier_catches_ungrounded_number():
    payload = {"shrink_pct": 48.2, "unit_cost": 4.15}
    ok = verify_pal_numbers("Yield shrink is 48.2% at $4.15/lb.", payload)
    assert ok.passed
    bad = verify_pal_numbers("Yield shrink is 48.2% and margin dropped 19.7%.", payload)
    assert not bad.passed
    assert 19.7 in bad.ungrounded_numbers


def test_anomaly_lifecycle_rcg_and_voi(tmp_path: Path):
    store = AnomalyLifecycleStore(tmp_path / "lifecycle.db")
    r1 = store.upsert_anomaly("a1", "yield_variance_pct", state="CONFIRMED", dollar_exposure=120.0, p_actionable=0.5)
    r2 = store.upsert_anomaly("a2", "unit_weight_drift", state="CANDIDATE", dollar_exposure=20.0, p_actionable=0.4)
    assert store.should_dispatch(r1["voi_score"], threshold_usd=25.0)
    assert not store.should_dispatch(r2["voi_score"], threshold_usd=25.0)
    grouped = store.group_active_by_root_cause()
    assert set(grouped["production_yield"]) == {"a1", "a2"}
    store.record_banned_phrase("Everything looks great")
    assert "everything looks great" in store.get_active_banlist(days=7)


def test_anti_repetition_7day_firewall(tmp_path: Path):
    eng = AntiRepetitionEngine(tmp_path / "rep.db", window_days=7)
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    msg = "Margin watch: supplier variance jumped 11% this week on batch A."
    assert eng.check_message(msg, issue_key="vendor_spike_2026-12-01", now=t0).allowed
    eng.record_message(msg, issue_key="vendor_spike_2026-12-01", now=t0)
    blocked = eng.check_message(msg, issue_key="vendor_spike_2026-12-02", now=t0 + timedelta(days=1))
    assert not blocked.allowed
    assert "issue_key" in blocked.colliding_fields
    later = eng.check_message(msg, issue_key="vendor_spike_2026-12-10", now=t0 + timedelta(days=9))
    assert later.allowed


def test_db_safety_snapshot_and_checksum(tmp_path: Path):
    db = tmp_path / "source.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items (val) VALUES ('ok')")
    conn.commit()
    conn.close()
    assert verify_sqlite_integrity(db)
    before = snapshot_checksums([db])
    assert_checksums_unchanged(before)
    snap = create_sqlite_snapshot({"source.db": db}, tmp_path / "snaps", keep_last=3)
    assert snap["databases"]["source.db"]["integrity"] == "ok"
