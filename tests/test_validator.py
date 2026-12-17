import math
from datetime import datetime, timedelta, timezone

import pytest

from risk import Proposal, RiskPolicy, validate, enforce

NOW = datetime(2026, 6, 7, 4, 0, tzinfo=timezone.utc)


def P(**kw):
    base = dict(ticker="ETH-USD", action="BUY", entry=100.0, take_profit=104.0, stop_loss=98.0,
                capital=10_000.0, reference_price=100.0)
    base.update(kw)
    return Proposal(**base)


def test_valid_long_is_sized_by_concentration_cap():
    v = validate(P())
    assert v.approved and v.final_action == "BUY"
    # risk sizing gives 50 units ($5,000); the 10% cap reduces it to 10 units
    assert math.isclose(v.quantity, 10.0)
    assert math.isclose(v.notional, 1000.0)
    assert math.isclose(v.capital_at_risk, 20.0)  # not $100
    assert math.isclose(v.reward_risk, 2.0)


def test_valid_long_is_sized_by_risk_budget_when_stop_is_wide():
    v = validate(P(take_profit=130.0, stop_loss=80.0))
    assert v.approved
    assert math.isclose(v.quantity, 5.0)       # 100 / 20
    assert math.isclose(v.capital_at_risk, 100.0)
    assert math.isclose(v.notional, 500.0)


def test_valid_short():
    v = validate(P(action="SELL", take_profit=96.0, stop_loss=102.0))
    assert v.approved and v.final_action == "SELL"
    assert math.isclose(v.reward_risk, 2.0)
    assert math.isclose(v.capital_at_risk, 20.0)


def test_short_with_inverted_levels_is_rejected():
    # pattern seen in the logs: short with TP above entry and SL below it
    v = validate(P(action="STRONG SELL", take_profit=102.0, stop_loss=99.0))
    assert not v.approved and v.final_action == "HOLD"
    assert any(x.startswith("V3") for x in v.violations)


def test_long_with_inverted_levels_is_rejected():
    v = validate(P(take_profit=96.0, stop_loss=102.0))
    assert not v.approved and any(x.startswith("V3") for x in v.violations)


@pytest.mark.parametrize("tp,sl", [(101.0, 98.0), (102.9, 98.0), (100.5, 99.0)])
def test_low_reward_risk_rejected(tp, sl):
    v = validate(P(take_profit=tp, stop_loss=sl))
    assert not v.approved and any(x.startswith("V4") for x in v.violations)


def test_threshold_is_inclusive():
    assert validate(P(take_profit=103.0, stop_loss=98.0)).approved  # exactly 1.5


@pytest.mark.parametrize("field", ["entry", "take_profit", "stop_loss", "capital"])
@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), None, "abc", True])
def test_bad_numbers_rejected(field, bad):
    v = validate(P(**{field: bad}))
    assert not v.approved and v.final_action == "HOLD"


@pytest.mark.parametrize("action", ["HOLD", "buy now", "", None, 5])
def test_hold_and_unknown_actions_rejected(action):
    v = validate(P(action=action))
    assert not v.approved and v.final_action == "HOLD"


def test_hallucinated_entry_rejected():
    # pattern seen in the logs: levels built on a "hypothetical" entry far from market
    v = validate(P(entry=30000.0, take_profit=30600.0, stop_loss=29700.0, reference_price=73784.62))
    assert not v.approved and any(x.startswith("V5") for x in v.violations)


def test_missing_reference_price_rejected():
    assert not validate(P(reference_price=None)).approved


def test_stale_data_rejected():
    p = P(data_timestamp=NOW - timedelta(hours=3), interval="15m")
    assert not validate(p, now=NOW).approved
    p = P(data_timestamp=NOW - timedelta(minutes=10), interval="15m")
    assert validate(p, now=NOW).approved


def test_failed_agent_call_yields_hold():
    assert enforce(None, 100.0).final_action == "HOLD"
    assert enforce("Error code: 429", 100.0).final_action == "HOLD"
    assert enforce({"ticker": "ETH-USD"}, 100.0).final_action == "HOLD"


def test_enforce_ignores_llm_allocation_claims():
    d = {"ticker": "ETH-USD", "action": "BUY", "ENTRY_PRICE": 1591.88, "TAKE_PROFIT": 1623.72,
         "STOP_LOSS": 1575.96, "budget_allocation": "Allocate 10% ($1000) risking 1% ($100)"}
    v = enforce(d, 1591.88)
    assert v.approved
    assert v.capital_at_risk < 11.0  # the true risk is about $10, not $100


def test_internal_error_fails_closed():
    class Boom:
        def __float__(self):
            raise RuntimeError
    assert validate(P(entry=Boom())).final_action == "HOLD"


def test_custom_policy():
    pol = RiskPolicy(min_reward_risk=3.0)
    assert not validate(P(), pol).approved
