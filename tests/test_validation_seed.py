"""OMNI-338: every loop validation runs with a fresh seed, kept in the private log."""

from __future__ import annotations

import pathlib
import random

import pytest

from sis import episodic, gauntlet
from sis.contract import SUM_OF_DIVISORS

BROKEN = "def divisor_sum(n:\n"   # refused at the syntax gate, before any sandbox run


def test_a_pinned_seed_is_used_as_given() -> None:
    assert gauntlet.validation_seed(1234) == 1234
    assert gauntlet.validation_seed(0) == 0


def test_an_unpinned_seed_comes_from_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    drawn = iter([101, 202])
    monkeypatch.setattr(gauntlet.secrets, "randbits", lambda bits: next(drawn))
    assert (gauntlet.validation_seed(), gauntlet.validation_seed()) == (101, 202)


def test_seeding_the_process_random_does_not_fix_the_seed() -> None:
    random.seed(7)
    first = gauntlet.validation_seed()
    random.seed(7)
    second = gauntlet.validation_seed()
    assert first != second
    assert 0 <= first < 2**31 and 0 <= second < 2**31


def test_two_validations_of_the_same_candidate_run_with_different_seeds(
        monkeypatch: pytest.MonkeyPatch) -> None:
    drawn = iter([101, 202])
    monkeypatch.setattr(gauntlet.secrets, "randbits", lambda bits: next(drawn))
    first = gauntlet.validate(BROKEN, contract=SUM_OF_DIVISORS)
    second = gauntlet.validate(BROKEN, contract=SUM_OF_DIVISORS)
    assert not first.passed and not second.passed
    assert (first.seed, second.seed) == (101, 202)


def test_a_pinned_validation_reports_the_pinned_seed() -> None:
    assert gauntlet.validate(BROKEN, contract=SUM_OF_DIVISORS, seed=99).seed == 99


def test_the_episodic_record_keeps_the_seed(tmp_path: pathlib.Path) -> None:
    event = episodic.event_from_cycle_result({"status": "rolled_back", "gauntlet_seed": 4242})
    assert event.gauntlet_seed == 4242
    assert episodic.event_from_cycle_result({"status": "paused"}).gauntlet_seed is None
    assert episodic.event_from_cycle_result(
        {"status": "rolled_back", "gauntlet_seed": True}).gauntlet_seed is None
    store = episodic.JsonlEpisodicStore(tmp_path / "episodic.jsonl")
    store.append(event)
    assert [e.gauntlet_seed for e in store.events()] == [4242]
