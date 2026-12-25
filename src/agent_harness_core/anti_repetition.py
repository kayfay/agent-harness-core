"""7-day rolling Anti-Repetition Firewall backed by SQLite."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


UTTERANCE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS alert_utterance_history (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    utterance_hash     TEXT    NOT NULL,
    hook_signature     TEXT    NOT NULL,
    nickname_used      TEXT    NOT NULL DEFAULT '',
    metaphor_key       TEXT    NOT NULL DEFAULT '',
    issue_key          TEXT    NOT NULL DEFAULT '',
    channel            TEXT    NOT NULL DEFAULT 'telegram',
    message_preview    TEXT    NOT NULL DEFAULT '',
    created_at         TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alert_utterance_created
    ON alert_utterance_history(created_at);
CREATE INDEX IF NOT EXISTS idx_alert_utterance_hash
    ON alert_utterance_history(utterance_hash);
CREATE INDEX IF NOT EXISTS idx_alert_metaphor_key
    ON alert_utterance_history(metaphor_key, created_at);
CREATE INDEX IF NOT EXISTS idx_alert_issue_key
    ON alert_utterance_history(issue_key, created_at);
"""

SURGICAL_HOOK_POOL: list[tuple[str, str, str]] = [
    ("Signal:", "signal_plain", ""),
    ("Margin watch:", "margin_watch", ""),
    ("Cost variance:", "cost_variance", ""),
    ("Data note:", "data_note", ""),
    ("Trend check:", "trend_check", ""),
    ("Baseline gap:", "baseline_gap", ""),
    ("Vendor watch:", "vendor_watch", ""),
    ("Yield check:", "yield_check", ""),
    ("Pacing alert:", "pacing_alert", ""),
    ("Exception:", "exception_plain", ""),
    ("Outlier:", "outlier_plain", ""),
    ("Audit flag:", "audit_flag", ""),
]

_TRAILING_DATE_RE = re.compile(r"(?:_\d{4}-\d{2}-\d{2})+$")


def normalize_issue_key(issue_key: str) -> str:
    """Collapse date-stamped keys to their root issue so 7-day dedupe actually fires."""
    cleaned = issue_key.strip().lower()
    if not cleaned:
        return ""
    return _TRAILING_DATE_RE.sub("", cleaned) or cleaned


_KNOWN_NICKNAMES = {
    "newbie",
    "sport",
    "champ",
    "rookie",
    "chief",
    "sparky",
    "scooter",
    "tiger",
    "sunshine",
    "skippy",
    "junior",
    "pal",
}

_METAPHOR_KEYWORDS: dict[str, str] = {
    "code blue": "code_blue",
    "flatline": "code_blue",
    "hemorrhag": "scalpel_hemorrhage",
    "bleeding out": "scalpel_hemorrhage",
    "scalpel": "scalpel_hemorrhage",
    "triage": "triage_chart",
    "defibrillator": "defibrillator",
    "autopsy": "autopsy_margin",
    "pulse check": "pulse_check",
    "stat consult": "stat_consult",
    "er shift": "er_leak",
    "chart review": "chart_review",
}


@dataclass(frozen=True)
class RepetitionCheckResult:
    allowed: bool
    reason: str
    colliding_fields: list[str]
    suggested_metaphor_pool: list[str]
    window_days: int = 7


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return (
        now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    )


def _normalize_text(text: str) -> str:
    cleaned = (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    cleaned = cleaned.replace("\u2014", "-").replace("\u2013", "-")
    cleaned = re.sub(r"\$?\d+(?:[.,]\d+)?%?", "<NUM>", cleaned.lower())
    cleaned = re.sub(r"[^a-z0-9\s<>]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _trigrams(text: str) -> set[tuple[str, str, str]]:
    tokens = _normalize_text(text).split()
    if len(tokens) < 3:
        return set()
    return {(tokens[i], tokens[i + 1], tokens[i + 2]) for i in range(len(tokens) - 2)}


class AntiRepetitionEngine:
    """SQLite-backed 7-day rolling repetition firewall for operational alert agents."""

    def __init__(self, db_path: Path | str = ":memory:", window_days: int = 7) -> None:
        if window_days < 1:
            raise ValueError("window_days must be >= 1")
        self._db_path = (
            Path(db_path)
        )
        self.window_days = window_days
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(UTTERANCE_SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def normalize_fingerprint(self, text: str) -> str:
        norm = _normalize_text(text)
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    def extract_signatures(
        self, message: str, *, issue_key: str = ""
    ) -> dict[str, str]:
        body = (
            message.split("───────────────────────────────────", 1)[1]
            if "───────────────────────────────────" in message
            else message
        )
        lower = body.lower()
        first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), body)
        hook_tokens = _normalize_text(first_line).split()[:10]
        hook_sig = hashlib.sha256(" ".join(hook_tokens).encode("utf-8")).hexdigest()[
            :16
        ]

        detected_nick = ""
        for nick in _KNOWN_NICKNAMES:
            if re.search(rf"\b{re.escape(nick)}\b", lower):
                detected_nick = nick
                break

        detected_metaphor = ""
        for kw, key in _METAPHOR_KEYWORDS.items():
            if kw in lower:
                detected_metaphor = key
                break

        return {
            "utterance_hash": self.normalize_fingerprint(message),
            "hook_signature": hook_sig,
            "nickname_used": detected_nick,
            "metaphor_key": detected_metaphor,
            "issue_key": normalize_issue_key(issue_key),
        }

    def active_tracked_issue_keys(self) -> set[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT title, category, status FROM goals WHERE status IN ('active', 'archived')"
            ).fetchall()
            keys: set[str] = set()
            for r in rows:
                t = str(r["title"]).lower()
                keys.add(re.sub(r"[^a-z0-9]+", "_", t).strip("_"))
            return keys
        except sqlite3.OperationalError:
            return set()
        finally:
            conn.close()

    def _recent_rows(self, now: datetime | None = None) -> list[sqlite3.Row]:
        cutoff = (_utc_now(now) - timedelta(days=self.window_days)).isoformat(
            timespec="seconds"
        )
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT * FROM alert_utterance_history WHERE created_at >= ? ORDER BY created_at DESC",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()

    def check_message(
        self,
        message: str,
        *,
        nickname: str = "",
        metaphor_key: str = "",
        issue_key: str = "",
        severe: bool = False,
        now: datetime | None = None,
    ) -> RepetitionCheckResult:
        if not message or not message.strip():
            raise ValueError("message must be non-empty")
        sigs = self.extract_signatures(message, issue_key=issue_key)
        nick = (nickname or sigs["nickname_used"]).strip().lower()
        metaphor = (metaphor_key or sigs["metaphor_key"]).strip().lower()
        ikey = normalize_issue_key(issue_key or sigs["issue_key"])

        rows = self._recent_rows(now)
        used_metaphors = {r["metaphor_key"] for r in rows if r["metaphor_key"]}
        fresh_pool = [m for _, m, _ in SURGICAL_HOOK_POOL if m not in used_metaphors]
        if not fresh_pool:
            fresh_pool = [m for _, m, _ in SURGICAL_HOOK_POOL]

        colliding: list[str] = []
        cand_trigrams = _trigrams(message)

        for r in rows:
            if r["utterance_hash"] == sigs["utterance_hash"]:
                colliding.append("utterance_hash")
            if r["hook_signature"] == sigs["hook_signature"]:
                colliding.append("hook_signature")
            if nick and r["nickname_used"] == nick:
                colliding.append("nickname_used")
            if metaphor and r["metaphor_key"] == metaphor:
                colliding.append("metaphor_key")
            if (
                ikey
                and not severe
                and normalize_issue_key(str(r["issue_key"] or "")) == ikey
            ):
                colliding.append("issue_key")
            if cand_trigrams and r["message_preview"]:
                prev_tg = _trigrams(r["message_preview"])
                if prev_tg:
                    jaccard = len(cand_trigrams & prev_tg) / max(
                        1, len(cand_trigrams | prev_tg)
                    )
                    if jaccard > 0.45:
                        colliding.append("trigram_similarity")

        if ikey and not severe and ikey in self.active_tracked_issue_keys():
            colliding.append("tracked_goal_issue")

        deduped = sorted(set(colliding))
        if deduped:
            return RepetitionCheckResult(
                allowed=False,
                reason=f"Blocked by 7-day anti-repetition firewall: {', '.join(deduped)}",
                colliding_fields=deduped,
                suggested_metaphor_pool=fresh_pool[:5],
                window_days=self.window_days,
            )
        return RepetitionCheckResult(
            allowed=True,
            reason="ok",
            colliding_fields=[],
            suggested_metaphor_pool=fresh_pool[:5],
            window_days=self.window_days,
        )

    def record_message(
        self,
        message: str,
        *,
        nickname: str = "",
        metaphor_key: str = "",
        issue_key: str = "",
        channel: str = "webhook",
        now: datetime | None = None,
    ) -> int:
        if not message or not message.strip():
            raise ValueError("message must be non-empty")
        sigs = self.extract_signatures(message, issue_key=issue_key)
        nick = (nickname or sigs["nickname_used"]).strip().lower()
        metaphor = (metaphor_key or sigs["metaphor_key"]).strip().lower()
        ikey = normalize_issue_key(issue_key or sigs["issue_key"])
        ts = _utc_now(now).isoformat(timespec="seconds")
        preview = message.strip()[:240]

        conn = self._connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO alert_utterance_history (
                    utterance_hash, hook_signature, nickname_used,
                    metaphor_key, issue_key, channel, message_preview, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sigs["utterance_hash"],
                    sigs["hook_signature"],
                    nick,
                    metaphor,
                    ikey,
                    channel,
                    preview,
                    ts,
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0)
        finally:
            conn.close()

    def select_fresh_hook(
        self, category: str = "general", *, now: datetime | None = None
    ) -> tuple[str, str, str]:
        """Return (formatted_hook, metaphor_key, nickname) unused in the last 7 days (LRU fallback)."""
        rows = self._recent_rows(now)
        used_metaphors = {r["metaphor_key"] for r in rows if r["metaphor_key"]}
        used_nicks = {r["nickname_used"] for r in rows if r["nickname_used"]}

        for template, mkey, nick in SURGICAL_HOOK_POOL:
            if mkey not in used_metaphors and nick not in used_nicks:
                return template.format(nick=nick), mkey, nick
        for template, mkey, nick in SURGICAL_HOOK_POOL:
            if mkey not in used_metaphors:
                return template.format(nick=nick), mkey, nick

        # LRU fallback if all exhausted within 7 days
        idx = len(rows) % len(SURGICAL_HOOK_POOL)
        template, mkey, nick = SURGICAL_HOOK_POOL[idx]
        return template.format(nick=nick), mkey, nick

    def prune_expired(
        self, retain_days: int = 30, *, now: datetime | None = None
    ) -> int:
        cutoff = (_utc_now(now) - timedelta(days=retain_days)).isoformat(
            timespec="seconds"
        )
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM alert_utterance_history WHERE created_at < ?", (cutoff,)
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
