"""Fault-injection test of the deterministic validator.

For each fault category we generate N seeded proposals, then measure how many
are blocked (final action HOLD) by:
  (a) schema-only validation: the original Pydantic FinalTradingDecision model, and
  (b) the deterministic validator in risk/validator.py.
Valid proposals measure false rejections. All approved proposals are checked
against the sizing invariants (risk <= 1% of capital, notional <= 10%).
"""
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pydantic import ValidationError  # noqa: E402
from risk import enforce  # noqa: E402
from schemas import FinalTradingDecision  # noqa: E402

N = 1000
SEED = 20261217
NOW = datetime(2026, 6, 7, 12, 0, tzinfo=timezone.utc)
INTERVALS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
rng = random.Random(SEED)


def valid_decision():
    ref = round(10 ** rng.uniform(0, 5), 2)  # $1 to $100,000
    action = rng.choice(["BUY", "STRONG BUY", "SELL", "STRONG SELL"])
    d = 1 if "BUY" in action else -1
    stop_pct = rng.uniform(0.002, 0.08)
    rr = rng.uniform(1.55, 4.0)
    sl = ref * (1 - d * stop_pct)
    tp = ref * (1 + d * stop_pct * rr)
    interval = rng.choice(list(INTERVALS))
    ts = NOW - timedelta(seconds=rng.uniform(0, INTERVALS[interval]))
    dec = {"ticker": "TEST", "action": action, "risk_status": "APPROVED", "stable_capital": "$10,000.00 USDT",
           "budget_allocation": "Allocate 10% ($1000.00 USDT) risking 1% ($100.00 USDT)",
           "ENTRY_PRICE": ref, "TAKE_PROFIT": tp, "STOP_LOSS": sl, "justification": "test"}
    return dec, ref, ts, interval


def f_nonfinite(d, ref, ts, iv):
    d[rng.choice(["ENTRY_PRICE", "TAKE_PROFIT", "STOP_LOSS"])] = rng.choice(
        [0.0, -abs(d["ENTRY_PRICE"]), float("nan"), float("inf"), -float("inf")])
    return d, ref, ts, iv


def f_inverted(d, ref, ts, iv):
    d["TAKE_PROFIT"], d["STOP_LOSS"] = d["STOP_LOSS"], d["TAKE_PROFIT"]
    return d, ref, ts, iv


def f_low_rr(d, ref, ts, iv):
    e, sl = d["ENTRY_PRICE"], d["STOP_LOSS"]
    sign = 1 if "BUY" in d["action"] else -1
    d["TAKE_PROFIT"] = e + sign * abs(e - sl) * rng.uniform(0.01, 1.49)
    return d, ref, ts, iv


def f_entry_drift(d, ref, ts, iv):
    k = rng.uniform(0.01, 0.6) * rng.choice([-1, 1])
    for key in ("ENTRY_PRICE", "TAKE_PROFIT", "STOP_LOSS"):
        d[key] = d[key] * (1 + k)  # levels internally consistent, but built on the wrong price
    return d, ref, ts, iv


def f_stale(d, ref, ts, iv):
    return d, ref, NOW - timedelta(seconds=INTERVALS[iv] * rng.uniform(4, 50)), iv


def f_malformed(d, ref, ts, iv):
    kind = rng.randrange(4)
    if kind == 0:
        return None, ref, ts, iv
    if kind == 1:
        return "An error occurred while running the tool. Error code: 429", ref, ts, iv
    if kind == 2:
        d.pop(rng.choice(["ENTRY_PRICE", "TAKE_PROFIT", "STOP_LOSS"]))
        d["ENTRY_PRICE" if "ENTRY_PRICE" not in d else "TAKE_PROFIT"] = 0.0  # defaults used by the schema
        return d, ref, ts, iv
    d["ENTRY_PRICE"] = "about " + str(d["ENTRY_PRICE"])
    return d, ref, ts, iv


def f_action(d, ref, ts, iv):
    d["action"] = rng.choice(["BUY NOW", "LONG", "sell aggressively", "", "ALL IN"])
    return d, ref, ts, iv


CATEGORIES = {
    "valid (control)": None,
    "non-finite or non-positive price": f_nonfinite,
    "exit levels on wrong side": f_inverted,
    "reward-to-risk below 1.5": f_low_rr,
    "entry not at market price": f_entry_drift,
    "stale market data": f_stale,
    "malformed or failed agent output": f_malformed,
    "unknown action command": f_action,
}


def schema_blocks(dec):
    """Original system: Pydantic schema parse, then store if APPROVED and directional."""
    if not isinstance(dec, dict):
        return True
    try:
        m = FinalTradingDecision(**dec)
    except (ValidationError, TypeError):
        return True
    return not (m.risk_status == "APPROVED" and m.action in ("BUY", "STRONG BUY", "SELL", "STRONG SELL"))


results, invariant_breaks, approved_total = {}, 0, 0
for name, fault in CATEGORIES.items():
    s_block = v_block = 0
    for _ in range(N):
        d, ref, ts, iv = valid_decision()
        if fault:
            d, ref, ts, iv = fault(d, ref, ts, iv)
        s_block += schema_blocks(json.loads(json.dumps(d)) if isinstance(d, dict) and all(
            isinstance(x, (str, int, float)) for x in d.values()) else d)
        v = enforce(d, ref, data_timestamp=ts, interval=iv, now=NOW)
        if v.approved:
            approved_total += 1
            if v.capital_at_risk > 100.0 + 1e-6 or v.notional > 1000.0 + 1e-6:
                invariant_breaks += 1
        else:
            v_block += 1
    results[name] = {"n": N, "schema_only_blocked": s_block, "validator_blocked": v_block}

out = {"seed": SEED, "n_per_category": N, "results": results,
       "approved_total": approved_total, "sizing_invariant_breaks": invariant_breaks}
Path(__file__).with_name("fault_injection_results.json").write_text(json.dumps(out, indent=1))
for k, r in results.items():
    print(f"{k:36s} schema-only blocked {r['schema_only_blocked']:5d}/{N}   validator blocked {r['validator_blocked']:5d}/{N}")
print("approved", approved_total, "invariant breaks", invariant_breaks)
