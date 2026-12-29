"""sis.memorised — guards against a forecast that remembers its exam (OMNI-226).

The held-out weeks are history, and a language model may have read it. A
candidate could then carry the answers instead of a model of the market, and
the backtest would accept it. Two guards, both decided here:

**A candidate may not carry a table** (:func:`embedded_numbers`). A model has a
handful of coefficients; a price series has one number per week. The
``embedded_data`` gate counts what a module's literals could hold, digits in
strings and unbroken text included, and refuses more than
``proposer.embedded_numbers_max``. It looks at the module alone, never at the
fixture: matching literals against recorded values would tell the loop which
of its numbers were right. Hygiene, like the review's rules: a table can be
hidden from a static count. The second guard does not depend on it.

**Weeks after the model's training cutoff cannot be remembered**
(:func:`judged_spec`). ``proposer.training_cutoffs`` holds the date for each
model, and ``proposer.memorised_weeks`` says what to do with the weeks before
it: ``warn`` judges every held-out week, and says how many the model could
have read about; ``refuse`` judges only the later ones, and a cycle with too few
of them (``brakes.holdout_rotation_min_weeks``) is refused before any spend.

Guardrail code (POLICY-FORBIDDEN). Pure but for the two functions that read
the configuration.
"""

from __future__ import annotations

import ast
import datetime
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import cast

from sis import config
from sis.backtest import Split, holdout
from sis.contract import Contract, FeatureContract

# --- a candidate may not carry a table ---------------------------------------

# One number per this many significant digits: 412.7 is one, and a price series
# packed into one long integer is as many as it holds.
DIGITS_PER_NUMBER = 6
# Text with no space in it is a word, an EIA series id or a path up to here;
# longer, it can be packed data, counted at a number per this many characters.
# A character outside printable ASCII can hold a number by itself.
LONGEST_WORD = 40
CHARS_PER_NUMBER = 4

_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _by_digits(digits: int) -> int:
    return max(1, math.ceil(digits / DIGITS_PER_NUMBER))


def _in_number(value: complex) -> int:
    """How many numbers the literal *value* could hold. Pure."""
    if isinstance(value, complex):
        return _in_number(value.real) + _in_number(value.imag)
    if isinstance(value, int):
        # From its size: str() refuses an integer of thousands of digits.
        return _by_digits(math.ceil(value.bit_length() * math.log10(2)))
    return _by_digits(len(repr(value).partition("e")[0].replace(".", "").strip("-0")))


# Ordinary prose Unicode punctuation and math symbols that appear in docstrings
# without encoding tables (OMNI-383). Arbitrary non-ASCII characters (CJK, PUA,
# control chars, etc.) still count as 1 embedded number each.
_PROSE_UNICODE = frozenset("—–‘’“”…±≤≥×÷·•°→←≈≠−─│")
# This many words in a row whose lengths differ by at most _WIDTH_SPREAD are a
# table of short codes, not prose (OMNI-383, OMNI-392). A word of one character
# is skipped: it neither counts nor ends a run.
_TABLE_RUN = 16
_WIDTH_SPREAD = 2


def _in_table(words: Sequence[str]) -> int:
    """How many of *words* stand in a run that reads as a table of codes. Pure."""
    lengths = [len(word) for word in words if len(word) >= 2]
    table: set[int] = set()
    for start in range(len(lengths) - _TABLE_RUN + 1):
        window = lengths[start:start + _TABLE_RUN]
        if max(window) - min(window) <= _WIDTH_SPREAD:
            table.update(range(start, start + _TABLE_RUN))
    return len(table)


def _in_text(text: str) -> int:
    """How many numbers a string literal could hold. Pure."""
    count = 0
    words = text.split()
    for word in words:
        digits = sum(_by_digits(len(found.replace(".", ""))) for found in _NUMBER.findall(word))
        odd = sum(not (" " <= char <= "~") and char not in _PROSE_UNICODE for char in word)
        packed = len(word) if len(word) > LONGEST_WORD else 0
        count += max(digits, odd, math.ceil(packed / CHARS_PER_NUMBER))
    return count + _in_table(words)


def embedded_numbers(source: str) -> int:
    """How many numbers *source*'s literals could hold. Pure.

    Every numeric literal, every run of digits in a string (a docstring too:
    a program can read its own), and long unbroken or unprintable text, which
    can encode them. Raises :class:`SyntaxError` for what does not parse.
    """
    count = 0
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
            continue
        if isinstance(node.value, int | float | complex):
            count += _in_number(node.value)
        elif isinstance(node.value, str):
            count += _in_text(node.value)
        elif isinstance(node.value, bytes):
            count += _in_text(node.value.decode("latin-1"))
    return count


def table_refusal(source: str, spec: Contract, limit: int) -> str | None:
    """Why *source* may not be judged on held-out history, or None. Pure.

    Only a contract with held-out episodes has answers worth remembering. The
    reason states the rule and the count, nothing about the fixture.
    """
    if not holdout(spec.backtests):
        return None
    count = embedded_numbers(source)
    if count <= limit:
        return None
    return (f"embedded data: the module's literals hold about {count} numbers, more than the "
            f"{limit} a module judged on held-out history may carry. A model has a few fitted "
            "coefficients; a table of values is memory, not a model")


# --- weeks after the model's training cutoff ----------------------------------


@dataclass(frozen=True)
class Rule:
    """What the configuration says about the model that proposes. Plain values."""

    model: str | None                 # None: the stub, which has read nothing
    refuse: bool                      # judge only later weeks, or judge all and warn
    cutoffs: Mapping[str, datetime.date]
    min_weeks: int


def parse_cutoffs(entries: Sequence[str]) -> dict[str, datetime.date]:
    """``model=YYYY-MM-DD`` entries as a table, or ValueError naming a bad one. Pure."""
    found: dict[str, datetime.date] = {}
    for entry in entries:
        model, equals, day = (part.strip() for part in entry.partition("="))
        try:
            if not (model and equals) or model in found:
                raise ValueError
            found[model] = datetime.date.fromisoformat(day)
        except ValueError:
            raise ValueError(f"proposer.training_cutoffs: {entry!r} is not one "
                             "model=YYYY-MM-DD per model") from None
    return found


def _applies(spec: Contract | None, rule: Rule) -> bool:
    return (rule.model is not None and isinstance(spec, FeatureContract)
            and spec.skill is not None and bool(holdout(spec.backtests)))


def _after(spec: FeatureContract, cutoff: datetime.date) -> list[str]:
    """The held-out weeks that begin after *cutoff*, by name; ValueError if one is not a date."""
    weeks = []
    for backtest in holdout(spec.backtests):
        try:
            week = datetime.date.fromisoformat(backtest.name)
        except ValueError:
            raise ValueError(f"held-out episode {backtest.name!r} is not named for its week, "
                             "so it cannot be placed after a training cutoff") from None
        if week > cutoff:
            weeks.append(backtest.name)
    return weeks


def standing(spec: Contract | None, rule: Rule) -> str | None:
    """How many held-out weeks the model cannot have read about, or None. Pure.

    One sentence for the console. None when nothing is judged on held-out
    history, or no language model proposes.
    """
    if spec is None or not _applies(spec, rule):
        return None
    assert isinstance(spec, FeatureContract)
    total = len(holdout(spec.backtests))
    cutoff = rule.cutoffs.get(str(rule.model))
    if cutoff is None:
        return (f"contract {spec.name}: no training cutoff is set for {rule.model} "
                f"(proposer.training_cutoffs), so it may have read about any of the {total} "
                "held-out weeks")
    try:
        later = len(_after(spec, cutoff))
    except ValueError as exc:
        return f"contract {spec.name}: {exc}"
    return (f"contract {spec.name}: {later} of {total} held-out weeks are after "
            f"{rule.model}'s training cutoff ({cutoff})")


def refusal(spec: Contract | None, rule: Rule) -> str | None:
    """Why this contract cannot be judged on later weeks only, or None. Pure.

    None under ``warn``. Under ``refuse``: the model has no cutoff, an episode
    has no date, or too few weeks are left to judge on.
    """
    if not rule.refuse or not _applies(spec, rule):
        return None
    assert isinstance(spec, FeatureContract)
    cutoff = rule.cutoffs.get(str(rule.model))
    try:
        if cutoff is not None and len(_after(spec, cutoff)) >= rule.min_weeks:
            _narrowed(spec, cutoff)
            return None
        why = "" if cutoff is None else f"; it takes {rule.min_weeks}"
    except ValueError:
        # standing(spec, rule) already includes the ValueError reason (OMNI-383).
        why = ""
    return (f"{standing(spec, rule)}{why}. proposer.memorised_weeks=refuse judges only weeks "
            "after the cutoff. Rotate in later weeks, propose with a model trained earlier, or "
            "set it to warn")


def _narrowed(spec: FeatureContract, cutoff: datetime.date) -> FeatureContract:
    later = set(_after(spec, cutoff))
    return replace(spec, backtests=tuple(
        b for b in spec.backtests if b.split is not Split.HOLDOUT or b.name in later))


def judged_spec[C: Contract](spec: C, rule: Rule) -> C:
    """*spec* with the held-out weeks a verdict may use. Pure.

    Unchanged under ``warn``. Raises ValueError where :func:`refusal` refuses:
    a verdict on weeks the model may have read is never given instead.
    """
    if not rule.refuse or not _applies(spec, rule):
        return spec
    if (why := refusal(spec, rule)) is not None:
        raise ValueError(why)
    assert isinstance(spec, FeatureContract)
    return cast(C, _narrowed(spec, rule.cutoffs[str(rule.model)]))


# --- configuration ------------------------------------------------------------


def configured_rule() -> Rule:
    """The :class:`Rule` this process's configuration sets."""
    from sis import llm  # lazy: only a real proposer has a model

    stub = str(config.get("proposer.backend")) == "stub"
    return Rule(model=None if stub else llm.configured_model(),
                refuse=config.get("proposer.memorised_weeks") == "refuse",
                cutoffs=parse_cutoffs(config.get("proposer.training_cutoffs")),
                min_weeks=int(config.get("brakes.holdout_rotation_min_weeks")))


def configured_limit() -> int:
    """``proposer.embedded_numbers_max``."""
    return int(config.get("proposer.embedded_numbers_max"))
