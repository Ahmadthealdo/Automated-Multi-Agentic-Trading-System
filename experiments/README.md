# Reproducing the paper's results

Every number in the paper comes from the scripts in this folder.

| Script | Produces | Paper section |
|---|---|---|
| `replay_logs.py` | `replay_results.json`, `replay_runs.csv` | Data and Provenance, Audit (Table II, Fig. 2) |
| `fault_injection.py` | `fault_injection_results.json` | Fault Injection Evaluation (Table III) |
| `../tests/test_validator.py` | 49 unit tests | Fault Injection Evaluation |

```bash
uv run --no-project --with "pydantic[email]" python experiments/replay_logs.py
uv run --no-project --with "pydantic[email]" python experiments/fault_injection.py
uv run --no-project --with pytest python -m pytest -q tests
```

Input data: `data/agent_messages_anonymized.csv`, the raw `agent_messages` table exported
from Neon, with session identifiers (user emails) replaced by `session_user_N`.
The derived `trading_history` table is not used, because its records could not be traced
to the message log.
