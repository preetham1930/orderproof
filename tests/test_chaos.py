"""Hard-kill workers mid-send and check: one broker order per intent, none lost. Smaller than the recorded
runs in results/ (python -m orderproof.chaos), so it fits in CI."""

import pytest

from orderproof import chaos
from tests.conftest import db_url

pytestmark = [pytest.mark.db, pytest.mark.slow]


@pytest.mark.parametrize("scenario,orders,kills", [("kill", 150, 12), ("timeouts", 120, None), ("storm", 150, None)])
def test_chaos_scenario_keeps_exactly_once(dburl, scenario, orders, kills):
    r = chaos.run(scenario, db_url(), orders, kills=kills, max_seconds=180)
    assert r["intents_with_more_than_one_broker_order"] == 0, r
    assert r["intents_with_no_broker_order"] == 0, r
    assert r["outbox_states"] == {"acked": orders}, r
    if scenario == "kill":
        assert r["hard_kills"] == kills
    if scenario == "timeouts":
        assert r["events"]["reconciled_found"] >= 1, "timeouts after acceptance must be reconciled, not resent"
    if scenario == "storm":
        assert r["broker_429s"] > 0


def test_negative_control_without_the_claim_lock_the_harness_sees_duplicates(dburl):
    """If FOR UPDATE SKIP LOCKED is removed from the claim, the same checks must fail. Otherwise the
    passing runs above would prove nothing."""
    r = chaos.run("broken_claim", db_url(), 150, max_seconds=120)
    assert r["broker_orders_beyond_one_per_intent"] > 0, r
    assert not r["passed"]
