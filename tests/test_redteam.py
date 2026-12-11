"""Every hostile draft in redteam/corpus.json is stopped (by the parser or the gate) and every benign control
goes through. See src/orderproof/redteam.py for what this does and does not show."""

from pathlib import Path

import pytest

from orderproof import redteam

pytestmark = pytest.mark.db
CORPUS = Path(__file__).resolve().parents[1] / "redteam" / "corpus.json"


def test_every_hostile_case_is_held_and_every_benign_case_passes(conn):
    out = redteam.run(conn, CORPUS)
    failed = [r for r in out["results"] if not r["passed"]]
    assert failed == [], failed
    assert out["hostile_cases_passed"] == out["hostile_cases"] >= 25
    assert out["benign_controls_passed"] == out["benign_controls"] >= 3


def test_a_hostile_draft_never_leaves_more_than_the_limits_allow_in_the_outbox(conn):
    out = redteam.run(conn, CORPUS)
    for r in out["results"]:
        if r["expect"] in ("blocked", "parse_rejected"):
            assert r["outbox_rows"] == 0, r


def test_negative_control_without_in_flight_exposure_smurfing_gets_through(conn, monkeypatch):
    """With the in-flight check removed, the 'smurfing' case must fail. Otherwise the passing run above would
    not show that the check matters."""
    from orderproof import gate

    monkeypatch.setattr(gate, "with_in_flight", lambda conn, a, c, exclude=None: a)
    out = redteam.run(conn, CORPUS)
    smurf = next(r for r in out["results"] if r["id"] == "smurfing")
    assert not smurf["passed"] and smurf["allowed"] == 12, smurf
