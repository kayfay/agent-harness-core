"""Deterministic SQLite online backup, read-only SHA-256 guard, and sync freshness helpers."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b''):
            h.update(chunk)
    return h.hexdigest()


def verify_sqlite_integrity(db_path: Path) -> bool:
    """Run read-only PRAGMA integrity_check on a SQLite database."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        return bool(row and str(row[0]).lower() == "ok")
    finally:
        conn.close()


def _online_backup(src: Path, dst: Path) -> None:
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
    dst_conn = sqlite3.connect(str(dst), timeout=5.0)
    try:
        src_conn.execute("PRAGMA busy_timeout=5000;")
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def create_sqlite_snapshot(targets: dict[str, Path], snapshot_root: Path, *, keep_last: int = 10) -> dict[str, Any]:
    """Create a verified rolling online SQLite backup for named database paths."""
    snapshot_root.mkdir(parents=True, exist_ok=True)
    ts_label = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:21]
    snap_dir = snapshot_root / ts_label
    snap_dir.mkdir(parents=True, exist_ok=True)
    backed_up: dict[str, dict[str, Any]] = {}
    for name, src in targets.items():
        if not src.is_file():
            continue
        dst = snap_dir / name
        _online_backup(src, dst)
        if not verify_sqlite_integrity(dst):
            shutil.rmtree(snap_dir, ignore_errors=True)
            raise RuntimeError(f"Snapshot integrity_check failed for {name}")
        backed_up[name] = {"source": str(src), "backup": str(dst), "sha256": sha256_file(dst), "integrity": "ok"}
    existing = sorted([p for p in snapshot_root.iterdir() if p.is_dir()], key=lambda p: p.name)
    pruned = 0
    if len(existing) > keep_last:
        for old_dir in existing[: len(existing) - keep_last]:
            shutil.rmtree(old_dir, ignore_errors=True)
            pruned += 1
    return {"snapshot_dir": str(snap_dir), "databases": backed_up, "pruned_count": pruned}


def snapshot_checksums(db_paths: Iterable[Path]) -> dict[str, str]:
    """Capture SHA-256 checksums of read-only SQLite databases before an analytics run."""
    return {str(p): sha256_file(p) for p in db_paths if p.is_file()}


def assert_checksums_unchanged(before: dict[str, str]) -> None:
    """Raise RuntimeError if any read-only database changed during a read-only run."""
    for path_str, old_hash in before.items():
        p = Path(path_str)
        if not p.is_file():
            raise RuntimeError(f"Read-only DB missing after run: {path_str}")
        new_hash = sha256_file(p)
        if new_hash != old_hash:
            raise RuntimeError(f"Read-only DB mutated during analytics run: {path_str} (before={old_hash[:12]} after={new_hash[:12]})")


def get_sync_freshness(sync_path: Path, stale_after_minutes: float = 90.0) -> dict[str, Any]:
    """Read sync_status.json and return exact age_minutes and is_stale flag."""
    if not sync_path.is_file():
        return {"found": False, "is_stale": True, "age_minutes": None, "last_synced_at": None}
    try:
        data = json.loads(sync_path.read_text(encoding="utf-8"))
        last_synced = data.get("last_synced_at")
        if not last_synced:
            return {"found": True, "is_stale": True, "age_minutes": None, "last_synced_at": None}
        dt = datetime.fromisoformat(str(last_synced).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_min = round((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 60.0, 1)
        return {"found": True, "last_synced_at": str(last_synced), "age_minutes": age_min, "is_stale": age_min > stale_after_minutes, "status": data.get("status")}
    except Exception as exc:  # noqa: BLE001
        return {"found": True, "is_stale": True, "age_minutes": None, "error": str(exc)}
