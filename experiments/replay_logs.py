"""Replay the deterministic validator over every logged agent decision.

Input: data/agent_messages_anonymized.csv (raw OpenAI Agents SDK session log exported from Neon).
Output: experiments/replay_results.json and experiments/replay_runs.csv.

Only the raw message log is used. The derived trading_history table is not used,
because its records could not be traced to the message log.
"""
import collections
import csv
import json
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from risk import enforce  # noqa: E402

DIR = {"BUY": 1, "STRONG BUY": 1, "SELL": -1, "STRONG SELL": -1}


def loads(s):
    s = re.sub(r"^```(json)?", "", s.strip()).strip()
    s = re.sub(r"```$", "", s).strip()
    try:
        return json.loads(s)
    except Exception:
        return None


def kv(args, key):
    m = re.search(rf"{key}\\?['\"]?\s*[:=]\s*\\?['\"]?([A-Z ]+|[-\d.]+)", args)
    return m.group(1).strip() if m else None


rows = list(csv.DictReader(open(ROOT / "data/agent_messages_anonymized.csv")))
runs, open_run = [], {}
for r in rows:
    m = json.loads(r["message_data"])
    sess, t = r["session_id"], datetime.fromisoformat(r["created_at"][:26])
    if m.get("role") == "user":
        prev = open_run.get(sess)
        inherited = None
        if prev and prev["final"] is None:
            prev["superseded"] = True
            inherited = prev["analyst"]  # concurrent request: the data report belongs to the same market snapshot
        g = re.search(r"asset: '([^']+)' using strategy '([^']+)'.*interval='([^']+)'", m["content"])
        run = dict(id=int(r["id"]), session=sess, start=t, end=t, ticker=g.group(1), strategy=g.group(2),
                   interval=g.group(3), analyst=None, risk_calls=[], risk_outs=[], final=None,
                   llm_calls=0, errors=[], superseded=False, inherited_analyst=inherited)
        runs.append(run)
        open_run[sess] = run
        continue
    run = open_run.get(sess)
    if run is None:
        continue
    run["end"] = t
    if m.get("type") == "function_call":
        run["llm_calls"] += 1
        if m["name"] == "evaluate_trading_risk":
            run["risk_calls"].append(m["arguments"])
    elif m.get("type") == "function_call_output":
        o = m["output"]
        if "Error code: 429" in o:
            run["errors"].append("rate_limit_429")
            continue
        d = loads(o)
        if d is None:
            run["errors"].append("tool_text_output")
        elif "verdict" in d:
            run["risk_outs"].append(d)
        else:
            run["analyst"] = d
    elif m.get("role") == "assistant":
        run["llm_calls"] += 1
        d = loads(m["content"][0]["text"])
        run["final"] = d if isinstance(d, dict) and "action" in d else {"_unparsed": True}

per_run, C = [], collections.Counter()
viol = collections.Counter()
rr_errors, risk_claims = [], []
durations, calls = [], []
for run in runs:
    f = run["final"]
    complete = isinstance(f, dict) and "action" in f
    ver = "B" if any("entry_price" in c for c in run["risk_calls"]) or any(
        "R:R" in o.get("justification", "") for o in run["risk_outs"]) else "A"
    rec = dict(run_id=run["id"], start=run["start"].isoformat(timespec="seconds"), ticker=run["ticker"],
               strategy=run["strategy"], interval=run["interval"], prompt_version=ver, complete=complete)
    if not complete:
        reason = ("rate_limit_429" if "rate_limit_429" in run["errors"] else
                  "superseded_by_concurrent_request" if run["superseded"] else
                  "invalid_ticker_or_text_reply")
        rec["incomplete_reason"] = reason
        C["incomplete:" + reason] += 1
        per_run.append(rec)
        continue
    durations.append((run["end"] - run["start"]).total_seconds())
    calls.append(run["llm_calls"])
    ref = (run["analyst"] or run.get("inherited_analyst") or {}).get("current_price")
    v = enforce(f, ref)
    llm_ok = f.get("risk_status") == "APPROVED" and f.get("action") in DIR
    rec.update(llm_action=f.get("action"), llm_verdict=f.get("risk_status"), entry=f.get("ENTRY_PRICE"),
               take_profit=f.get("TAKE_PROFIT"), stop_loss=f.get("STOP_LOSS"), reference_price=ref,
               llm_allocation=f.get("budget_allocation"), risk_gate_calls=len(run["risk_calls"]),
               validator_approved=v.approved, validator_violations="; ".join(v.violations),
               true_capital_at_risk=round(v.capital_at_risk, 2) if v.approved else "",
               recomputed_rr=round(v.reward_risk, 2) if v.reward_risk is not None else "")
    C[f"version_{ver}"] += 1
    C[("LLM_approved" if llm_ok else "LLM_rejected") + "|" +
      ("validator_approved" if v.approved else "validator_rejected")] += 1
    if llm_ok and not v.approved:
        for x in v.violations:
            viol[x.split()[0]] += 1
    # protocol checks
    if llm_ok and not run["risk_calls"]:
        C["gate_bypassed"] += 1
        rec["gate_bypassed"] = True
    if not llm_ok:
        proposed = [kv(c, "action(?:_command)?") for c in run["risk_calls"]]
        if run["risk_calls"] and all(p == "HOLD" for p in proposed):
            C["rejection_reason:orchestrator_proposed_HOLD"] += 1
        elif any("R:R" in o.get("justification", "") for o in run["risk_outs"]):
            C["rejection_reason:reward_risk_gate"] += 1
        else:
            C["rejection_reason:other"] += 1
    outs = run["risk_outs"]
    if len(outs) >= 2 and outs[0].get("verdict") == "REJECTED" and "R:R" in outs[0].get("justification", "") \
            and outs[-1].get("verdict") == "APPROVED" and llm_ok:
        C["gate_resubmission_until_approved"] += 1
        rec["gate_resubmission"] = True
    # numeric fidelity of the LLM risk agent (version B states its own figures)
    for c, o in zip(run["risk_calls"], outs):
        e, tp, sl = (kv(c, "entry_price"), kv(c, "take_profit"), kv(c, "stop_loss"))
        m = re.search(r"R:R ratio is ([\d.]+)", o.get("justification", ""))
        if e and tp and sl and m:
            e, tp, sl = float(e), float(tp), float(sl)
            true_rr = abs(tp - e) / abs(e - sl)
            rr_errors.append(abs(float(m.group(1)) - true_rr))
            if o.get("verdict") == "APPROVED":
                q = min(100 / abs(e - sl), 1000 / e)
                claim = re.search(r"risking 1% \(\$([\d.,]+)", o.get("budget_allocation", ""))
                if claim:
                    risk_claims.append((float(claim.group(1).replace(",", "")), q * abs(e - sl)))
    per_run.append(rec)

completed = [r for r in per_run if r["complete"]]
llm_app = [r for r in completed if r["llm_verdict"] == "APPROVED" and r["llm_action"] in DIR]
summary = {
    "log_rows": len(rows),
    "first_message": rows[0]["created_at"], "last_message": rows[-1]["created_at"],
    "requests": len(runs), "completed": len(completed),
    "counts": dict(C), "violations_in_LLM_approved_but_validator_rejected": dict(viol),
    "llm_approved": len(llm_app),
    "llm_approved_rejected_by_validator": sum(1 for r in llm_app if not r["validator_approved"]),
    "rr_absolute_error_llm": {"n": len(rr_errors), "max": max(rr_errors) if rr_errors else None,
                              "mean": statistics.mean(rr_errors) if rr_errors else None},
    "risk_claims": {"n": len(risk_claims),
                    "overstated": sum(1 for c, t in risk_claims if c - t > 1),
                    "pairs": [(c, round(t, 2)) for c, t in risk_claims]},
    "duration_seconds": {"median": statistics.median(durations), "p90": sorted(durations)[int(0.9 * len(durations)) - 1],
                         "max": max(durations)},
    "llm_calls_per_run": {"median": statistics.median(calls), "max": max(calls)},
    "tickers": dict(collections.Counter(r["ticker"] for r in per_run)),
    "versions_dates": {v: [min(r["start"] for r in completed if r["prompt_version"] == v),
                           max(r["start"] for r in completed if r["prompt_version"] == v)] for v in "AB"},
}
for vname in "AB":
    sub = [r for r in llm_app if r["prompt_version"] == vname]
    summary[f"version_{vname}_llm_approved"] = len(sub)
    summary[f"version_{vname}_rejected_by_validator"] = sum(1 for r in sub if not r["validator_approved"])
(ROOT / "experiments/replay_results.json").write_text(json.dumps(summary, indent=1, default=str))
keys = sorted({k for r in per_run for k in r}, key=lambda k: list(per_run[-1]).index(k) if k in per_run[-1] else 99)
with open(ROOT / "experiments/replay_runs.csv", "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=keys)
    w.writeheader()
    w.writerows(per_run)
print(json.dumps(summary, indent=1, default=str))
