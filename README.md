# agent-harness-core

I extracted these four Python guardrails from my own multi-agent monitoring work. Two things forced me to build them: LLMs hallucinating numbers when reading receipt images for COGS math, and a stale 12 or 13 line alert JSON that kept repeating the same canned messages (like reminding me 5 times a day when a sandwich plate's meat cost went over 39%). This repo strips out all client code, API keys, and upstream dependencies so you can inspect and run the pure Python stdlib core directly.

## Modules
- `pal_verifier.py` - Checks every number in an LLM draft against the deterministic JSON payload before dispatch.
- `anomaly_lifecycle.py` - SQLite state machine with causal root-cause grouping, Value-of-Information gating, and 7-day SHA-256 phrase banlist.
- `anti_repetition.py` - 7-day rolling SQLite cooldown firewall (exact hash, hook signature, issue-key normalization, trigram Jaccard similarity).
- `db_safety.py` - Online SQLite snapshots, `PRAGMA integrity_check`, and read-only SHA-256 mutation assertions.

## Run Tests
```bash
pytest -q
```
