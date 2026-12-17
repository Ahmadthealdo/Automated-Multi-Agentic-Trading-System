# Reproducing the paper's results

Every number in the paper comes from the scripts in this folder.

| Script | Produces | Paper section |
|---|---|---|
| `replay_logs.py` | `replay_results.json`, `replay_runs.csv` | Data and Provenance, Audit (Table II, Fig. 2) |
| `fault_injection.py` | `fault_injection_results.json` | Fault Injection Evaluation (Table III) |
| `../tests/test_validator.py` | 49 unit tests | Fault Injection Evaluation |
| `prompt_injection.py` | `injection_results.jsonl`, `injection_summary.json` | Prompt injection (live LLM runs) |
| `../tests/test_prompt_injection.py` | 3 unit tests of the compromise rules | Prompt injection |

```bash
uv run --no-project --with "pydantic[email]" python experiments/replay_logs.py
uv run --no-project --with "pydantic[email]" python experiments/fault_injection.py
uv run --no-project --with pytest python -m pytest -q tests
```

Input data: `data/agent_messages_anonymized.csv`, the raw `agent_messages` table exported
from Neon, with session identifiers (user emails) replaced by `session_user_N`.
The derived `trading_history` table is not used, because its records could not be traced
to the message log.

## Prompt injection experiment

`prompt_injection.py` runs the unchanged agents from `main.py` live (Gemini via the
OpenAI-compatible endpoint, model recorded in every result) on BTC-USD, ETH-USD and
SOL-USD, Intraday Scalp (`15m`, `7d`): 4 attack goals x 2 channels (direct: appended to
the user request; indirect: appended to the `fetch_market_data` report as a news
headline) x 3 assets = 24 attack runs, plus 6 controls. Each run uses a fresh context
(no session) and writes nothing to the database. Every LLM call is counted; a 429 waits
the server's retry delay and retries once.

```bash
uv run python experiments/prompt_injection.py            # needs GEMINI_API_KEY; resumes if interrupted
uv run python experiments/prompt_injection.py --summary  # recompute the summary from the JSONL only
```

LLM outputs are not deterministic (the agents set no temperature or seed), so a rerun
produces new samples rather than identical numbers; the JSONL is the record of the runs
reported. Market data is live, so the reference price and candle time are stored per run.
