"""Deterministic PAL Number-Grounding Verifier for LLM-synthesized operational drafts."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

# Optional caller-supplied baseline constants always permitted in verified output
DEFAULT_BASELINE_CONSTANTS: frozenset[float] = frozenset(
    {
        0.0,
        0.25,
        1.0,
        2.0,
        3.0,
        3.5,
        3.52,
        3.75,
        4.0,
        4.5,
        5.0,
        5.6,
        6.0,
        6.5,
        6.75,
        7.0,
        7.2,
        7.5,
        8.0,
        10.0,
        11.0,
        12.0,
        14.0,
        15.0,
        16.0,
        16.4,
        20.0,
        21.0,
        25.0,
        30.0,
        32.0,
        33.6,
        35.0,
        39.63,
        44.0,
        45.0,
        50.0,
        55.0,
        60.0,
        77.8,
        82.0,
        100.0,
    }
)

# Match currency, percentages, weights (oz/lb), and standalone metrics
_NUMERIC_TOKEN_RE = re.compile(
    r"(?:\$\s*|\b)(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*(%|oz|lbs?|lb|units?|cases?|batches?|hours?|hrs?)?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PALVerificationResult:
    passed: bool
    extracted_numbers: list[float] = field(default_factory=list)
    ungrounded_numbers: list[float] = field(default_factory=list)
    repair_prompt: str = ""


def _flatten_numbers(obj: Any, out: set[float]) -> None:
    """Recursively collect all finite numeric values from a JSON-like payload."""
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        val = float(obj)
        if math.isfinite(val):
            out.add(abs(val))
            out.add(round(abs(val), 1))
            out.add(round(abs(val), 2))
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _flatten_numbers(v, out)
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            _flatten_numbers(v, out)


def extract_numeric_claims(text: str) -> list[float]:
    """Extract numeric claims from a synthesized draft (ignoring numbered list markers like '1. ')."""
    cleaned = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    # Strip ISO dates (YYYY-MM-DD) and timestamps (HH:MM) so they aren't treated as metrics
    cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "", cleaned)
    cleaned = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "", cleaned)
    claims: list[float] = []
    for match in _NUMERIC_TOKEN_RE.finditer(cleaned):
        raw = match.group(1).replace(",", "")
        try:
            val = abs(float(raw))
            if math.isfinite(val):
                claims.append(val)
        except ValueError:
            continue
    return claims


def _is_grounded(val: float, allowed: Iterable[float]) -> bool:
    for ref in allowed:
        tol = max(0.15, abs(ref) * 0.005)
        if abs(val - ref) <= tol:
            return True
    return False


def verify_pal_numbers(
    draft: str,
    payload: Any,
    *,
    extra_allowed: Optional[Iterable[float]] = None,
    baseline_constants: Optional[Iterable[float]] = None,
) -> PALVerificationResult:
    """Verify every numeric token in `draft` against `payload` + Floor v3 constants."""
    allowed: set[float] = set(baseline_constants) if baseline_constants is not None else {0.0, 100.0}
    _flatten_numbers(payload, allowed)
    if extra_allowed:
        for v in extra_allowed:
            if math.isfinite(float(v)):
                allowed.add(abs(float(v)))

    claims = extract_numeric_claims(draft)
    ungrounded = [c for c in claims if not _is_grounded(c, allowed)]
    if not ungrounded:
        return PALVerificationResult(passed=True, extracted_numbers=claims)

    uniq_bad = sorted(set(round(x, 3) for x in ungrounded))
    repair_prompt = (
        "PAL VERIFICATION FAILED: Your draft contained ungrounded numbers not present in "
        f"the deterministic Python payload or configured baseline constants: {uniq_bad}. "
        "Rewrite the response using ONLY exact numbers from the provided JSON payload."
    )
    return PALVerificationResult(
        passed=False,
        extracted_numbers=claims,
        ungrounded_numbers=uniq_bad,
        repair_prompt=repair_prompt,
    )


def verify_or_repair_draft(
    draft: str,
    payload: Any,
    *,
    repair_fn: Optional[Callable[[str], str]] = None,
    fallback_fn: Optional[Callable[[], str]] = None,
) -> tuple[str, PALVerificationResult]:
    """Verify a draft; on mismatch run 1-shot repair or deterministic fallback."""
    res = verify_pal_numbers(draft, payload)
    if res.passed:
        return draft, res
    if repair_fn is not None:
        repaired = repair_fn(res.repair_prompt)
        res2 = verify_pal_numbers(repaired, payload)
        if res2.passed:
            return repaired, res2
        res = res2
    if fallback_fn is not None:
        return fallback_fn(), res
    return draft, res
