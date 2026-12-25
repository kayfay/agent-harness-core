"""Stateful Anomaly Lifecycle, Root-Cause Grouping (RCG), VoI Gating & Pre-Gen Banlist."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

VALID_STATES = (
    "CANDIDATE",
    "CONFIRMED",
    "ACKNOWLEDGED",
    "MITIGATING",
    "RESOLVED",
    "REGRESSED",
)

# Causal graph: maps downstream symptom metrics to their upstream root-cause group
CAUSAL_ROOT_MAP: Dict[str, str] = {
    "yield_variance_pct": "production_yield",
    "unit_weight_drift": "production_yield",
    "cogs_pct": "unit_economics",
    "prime_cost_pct": "unit_economics",
    "vendor_price_spike": "supplier_pricing",
    "case_weight_anomaly": "supplier_pricing",
}


class AnomalyLifecycleStore:
    """SQLite-backed anomaly state machine with RCG, VoI gating, and 7-day sha256 banlist."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS anomaly_lifecycle (
                    anomaly_id TEXT PRIMARY KEY,
                    metric_name TEXT NOT NULL,
                    root_group TEXT NOT NULL,
                    state TEXT NOT NULL,
                    dollar_exposure REAL NOT NULL DEFAULT 0.0,
                    p_actionable REAL NOT NULL DEFAULT 0.5,
                    voi_score REAL NOT NULL DEFAULT 0.0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pregen_banlist (
                    phrase_hash TEXT PRIMARY KEY,
                    phrase TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def upsert_anomaly(
        self,
        anomaly_id: str,
        metric_name: str,
        *,
        state: str = "CANDIDATE",
        dollar_exposure: float = 0.0,
        p_actionable: float = 0.5,
    ) -> Dict[str, Any]:
        if state not in VALID_STATES:
            raise ValueError(f"Invalid anomaly state: {state}")
        root_group = CAUSAL_ROOT_MAP.get(metric_name, metric_name)
        voi = round(
            max(0.0, float(dollar_exposure)) * max(0.0, min(1.0, float(p_actionable))),
            2,
        )
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO anomaly_lifecycle
                    (anomaly_id, metric_name, root_group, state, dollar_exposure, p_actionable, voi_score, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(anomaly_id) DO UPDATE SET
                    state=excluded.state,
                    dollar_exposure=excluded.dollar_exposure,
                    p_actionable=excluded.p_actionable,
                    voi_score=excluded.voi_score,
                    updated_at=excluded.updated_at
                """,
                (
                    anomaly_id,
                    metric_name,
                    root_group,
                    state,
                    dollar_exposure,
                    p_actionable,
                    voi,
                    now_iso,
                ),
            )
        return {
            "anomaly_id": anomaly_id,
            "metric_name": metric_name,
            "root_group": root_group,
            "state": state,
            "voi_score": voi,
        }

    def should_dispatch(self, voi_score: float, *, threshold_usd: float = 25.0) -> bool:
        """VoI gate: only dispatch alerts when Dollar Exposure * P(actionable now) >= threshold."""
        return float(voi_score) >= float(threshold_usd)

    def group_active_by_root_cause(self) -> Dict[str, List[str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT root_group, anomaly_id FROM anomaly_lifecycle WHERE state NOT IN ('RESOLVED')"
            ).fetchall()
        grouped: Dict[str, List[str]] = {}
        for rg, aid in rows:
            grouped.setdefault(rg, []).append(aid)
        return grouped

    def record_banned_phrase(self, phrase: str) -> str:
        clean = phrase.strip().lower()
        h = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pregen_banlist (phrase_hash, phrase, created_at) VALUES (?, ?, ?)",
                (h, clean, now_iso),
            )
        return h

    def get_active_banlist(self, *, days: int = 7) -> List[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
            timespec="seconds"
        )
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT phrase FROM pregen_banlist WHERE created_at >= ? ORDER BY created_at DESC",
                (cutoff,),
            ).fetchall()
        return [r[0] for r in rows]
