# Contributing to Newmultibagger

## Quick start

```bash
git clone <repo>
cd Newmultibagger
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env          # fill in API keys
uvicorn main:app --reload     # single canonical entry point
```

## Architecture rules (non-negotiable)

| Rule | Why |
|------|-----|
| **One entry point** — `uvicorn main:app` | `src/main.py` is a deprecated shim; `screener.py` is a library |
| **One DB layer** — `db/engine.py` (SQLAlchemy 2.0) for new code | `database.py` is legacy raw-SQL; migrate callers incrementally |
| **Pinned dependencies** — never remove `==` pins from `requirements.txt` | Unpinned = non-deterministic builds |
| **No committed artifacts** — `.gitignore` blocks `*.csv`, `*.zip`, `*.bak*` | Use `reports_cache/` (gitignored) for output files |
| **Wrong-repo files stay out** — `sovereign_cli.py` etc. belong in sovereign-engine | Check the WRONG_REPO banner before touching those files |

## Branch & PR workflow

```
main          ← production-stable; CI must be green
develop       ← integration branch; merge feature branches here first
feature/xxx   ← your work
```

PRs require:
- CI green (lint + type-check + syntax-gate + unit tests)
- At least one reviewer approval
- No new `*.bak` / `*.csv` / `*.zip` files in the diff

## Running tests

```bash
# Complete offline backend suite (includes isolated integration tests)
python scripts/run_regressions.py

# Unit tests only
python scripts/run_regressions.py -m "not live and not integration"

# Single module
python scripts/run_regressions.py tests/test_scoring_engine.py -v
```

Run from the application directory using the development environment
(`pip install -r requirements-dev.txt`). The regression runner copies the current
working-tree code and fixtures into a temporary directory and creates isolated SQLite,
worker job, model and cache files.

Mark any test that calls a live provider with `@pytest.mark.live`.
Integration tests should use disposable databases and mocked external services.
CI runs the offline integration tests alongside unit tests. Run live checks explicitly
with `python scripts/run_regressions.py -m live` when provider access is available.

## Adding a new module

1. Create `modules/your_module.py` — **UTF-8, no BOM, typed signatures**
2. Add unit tests in `tests/test_your_module.py`
3. If it calls an external API, wrap calls with a `CircuitBreaker` from `modules/retry_utils`
4. If it needs DB access, use `db/engine.py` (not `database.py`)

## Scoring engine changes

`modules/scoring.py` is the highest-value file in the repo. Any change here needs:
- A written rationale comment in the PR description
- A test in `tests/test_scoring_engine.py` that pins the output for at least 3 stocks
- Regime-mode coverage (bull / bear / balanced paths)

## Environment variables

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `ALPHA_VANTAGE_API_KEY` | No | — | Fundamental data enrichment |
| `DATABASE_URL` | No | `sqlite:///stocks.db` | SQLite (dev) or PostgreSQL (prod) |
| `REDIS_URL` | No | `redis://localhost:6379` | Celery broker |
| `VIX_KILL_SWITCH` | No | `25` | Hard market halt threshold |
| `MAX_SECTOR_EXPOSURE` | No | `0.30` | Risk governor cap |

Copy `.env.example` to `.env`. Never commit `.env`.
