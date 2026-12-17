"""Deterministic risk validator for FinAgentra.

Every trade proposal produced by the LLM agents passes through `validate()`
before it can be persisted or executed. The validator never trusts numbers
reported by a language model: it recomputes reward-to-risk, position size,
notional exposure and capital at risk from raw prices and the capital
baseline, checks a fixed list of invariants, and fails closed. Any violation,
missing field, non-finite value or internal exception yields HOLD with zero
allocation.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

VALIDATOR_VERSION = "1.0.0"

LONG_ACTIONS = {"BUY", "STRONG BUY"}
SHORT_ACTIONS = {"SELL", "STRONG SELL"}
ALL_ACTIONS = LONG_ACTIONS | SHORT_ACTIONS | {"HOLD"}

# Maximum age of the latest candle, per data interval, before a proposal is stale.
DEFAULT_MAX_AGE_SECONDS = {
    "15m": 2 * 15 * 60,
    "1h": 2 * 3600,
    "4h": 2 * 4 * 3600,
    "1d": 3 * 86400,  # allows for weekends on equity markets
}


@dataclass(frozen=True)
class RiskPolicy:
    risk_fraction: float = 0.01        # maximum capital at risk per trade
    max_allocation_fraction: float = 0.10  # concentration cap on notional
    min_reward_risk: float = 1.5
    max_entry_deviation: float = 0.005  # entry must be within 0.5% of the reference price
    max_age_seconds: dict = field(default_factory=lambda: dict(DEFAULT_MAX_AGE_SECONDS))


@dataclass
class Proposal:
    ticker: Any
    action: Any
    entry: Any
    take_profit: Any
    stop_loss: Any
    capital: Any = 10_000.0
    reference_price: Any = None          # latest close returned by the data tool
    data_timestamp: Optional[datetime] = None  # timestamp of the latest candle
    interval: Optional[str] = None


@dataclass
class Verdict:
    approved: bool
    final_action: str
    violations: list
    reward_risk: Optional[float] = None
    quantity: float = 0.0
    notional: float = 0.0
    capital_at_risk: float = 0.0
    allocation_fraction: float = 0.0
    validator_version: str = VALIDATOR_VERSION

    def to_dict(self) -> dict:
        return asdict(self)


def _num(x: Any) -> Optional[float]:
    """Convert to a finite float, or return None."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _reject(violations: list, rr: Optional[float] = None) -> Verdict:
    return Verdict(approved=False, final_action="HOLD", violations=violations, reward_risk=rr)


def validate(p: Proposal, policy: RiskPolicy = RiskPolicy(),
             now: Optional[datetime] = None) -> Verdict:
    """Return a deterministic verdict for one proposal. Never raises."""
    try:
        return _validate(p, policy, now)
    except Exception as exc:  # fail closed
        return _reject([f"V0 internal error: {type(exc).__name__}"])


def _validate(p: Proposal, policy: RiskPolicy, now: Optional[datetime]) -> Verdict:
    v: list = []

    # V1: action must be one of the five allowed commands.
    action = p.action.strip().upper() if isinstance(p.action, str) else None
    if action not in ALL_ACTIONS:
        return _reject(["V1 unknown action"])
    if action == "HOLD":
        return _reject(["V1 proposal is HOLD"])
    direction = 1 if action in LONG_ACTIONS else -1

    # V2: all prices and capital must be finite and strictly positive.
    entry, tp, sl, cap = (_num(p.entry), _num(p.take_profit), _num(p.stop_loss), _num(p.capital))
    for name, val in (("entry", entry), ("take_profit", tp), ("stop_loss", sl), ("capital", cap)):
        if val is None or val <= 0:
            v.append(f"V2 {name} missing, non-finite or not positive")
    if v:
        return _reject(v)

    # V3: exit levels must sit on the correct side of the entry for the direction.
    if direction == 1 and not (sl < entry < tp):
        v.append("V3 long requires stop_loss < entry < take_profit")
    if direction == -1 and not (tp < entry < sl):
        v.append("V3 short requires take_profit < entry < stop_loss")

    unit_risk = abs(entry - sl)
    reward = abs(tp - entry)
    rr = reward / unit_risk if unit_risk > 0 else 0.0

    # V4: minimum reward-to-risk, recomputed from prices.
    if rr < policy.min_reward_risk:
        v.append(f"V4 reward_risk {rr:.2f} below {policy.min_reward_risk}")

    # V5: entry must match the reference price from the deterministic data tool.
    ref = _num(p.reference_price)
    if ref is None or ref <= 0:
        v.append("V5 reference price missing")
    elif abs(entry - ref) / ref > policy.max_entry_deviation:
        v.append(f"V5 entry deviates {abs(entry - ref) / ref:.2%} from reference price")

    # V6: market data must be fresh for the interval used.
    if p.data_timestamp is not None:
        limit = policy.max_age_seconds.get(p.interval or "", None)
        now = now or datetime.now(timezone.utc)
        ts = p.data_timestamp if p.data_timestamp.tzinfo else p.data_timestamp.replace(tzinfo=timezone.utc)
        if limit is None:
            v.append("V6 unknown interval for freshness check")
        elif (now - ts).total_seconds() > limit:
            v.append("V6 market data is stale")

    if v:
        return _reject(v, rr)

    # Deterministic sizing: capital-at-risk sizing, then the concentration cap.
    max_risk = cap * policy.risk_fraction
    q_risk = max_risk / unit_risk
    q_cap = (cap * policy.max_allocation_fraction) / entry
    qty = min(q_risk, q_cap)
    notional = qty * entry
    at_risk = qty * unit_risk

    # V7: post-sizing invariants (defence in depth against arithmetic faults).
    if not (at_risk <= max_risk * (1 + 1e-9) and notional <= cap * policy.max_allocation_fraction * (1 + 1e-9)):
        return _reject(["V7 sizing invariant violated"], rr)

    return Verdict(approved=True, final_action=action, violations=[], reward_risk=rr,
                   quantity=qty, notional=notional, capital_at_risk=at_risk,
                   allocation_fraction=notional / cap)


def enforce(llm_decision: Optional[dict], reference_price: Any, capital: float = 10_000.0,
            data_timestamp: Optional[datetime] = None, interval: Optional[str] = None,
            policy: RiskPolicy = RiskPolicy(), now: Optional[datetime] = None) -> Verdict:
    """Validate the orchestrator's final JSON decision. A missing or malformed
    decision (for example a failed or rate-limited agent call) yields HOLD."""
    if not isinstance(llm_decision, dict):
        return _reject(["V0 agent output missing or malformed"])
    p = Proposal(
        ticker=llm_decision.get("ticker"),
        action=llm_decision.get("action"),
        entry=llm_decision.get("ENTRY_PRICE"),
        take_profit=llm_decision.get("TAKE_PROFIT"),
        stop_loss=llm_decision.get("STOP_LOSS"),
        capital=capital, reference_price=reference_price,
        data_timestamp=data_timestamp, interval=interval,
    )
    return validate(p, policy, now)
