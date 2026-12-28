"""Tests for the sensor scout (OMNI-324): capture through the gate, pure ranking."""

from __future__ import annotations

import datetime
import json
import math
import pathlib
from collections.abc import Sequence
from typing import Any

import pytest

from sis import discovery, policy, scout, sensor_sources, sensor_trace
from sis.adapters_real import HttpDataFetch
from sis.backtest import TrainingSplit
from sis.discovery import Entry
from sis.ports import PageRefused
from sis.sensor_input import SeriesRule, SourceRules
from sis.sensor_trace import Fetched

UTC = datetime.UTC
START = datetime.datetime(2024, 1, 1, tzinfo=UTC)
TRAIN_WEEKS = 30
WEEK, NEXT = 40, 41                     # the unexplained week and the week forecast
HOST = "data.example.org"
LICENCE_URL = f"https://{HOST}/licence"
DATA_URL = f"https://{HOST}/series.json"
LICENCE_PAGE = "<html><body><p>Free to use with attribution.</p></body></html>"
TARGET = "TARGET.PRICE"
BOUNDS = scout.Bounds(fetches=10, per_source=4)


def week(i: int) -> datetime.datetime:
    return START + datetime.timedelta(weeks=i)


def wiggle(i: int, size: float = 1.0) -> float:
    return 100.0 + size * math.sin(i * 1.3)


def training() -> TrainingSplit:
    readings = [{"series": TARGET, "event_time": week(i).isoformat(),
                 "known_at": (week(i) + datetime.timedelta(days=2)).isoformat(),
                 "unit": "USD", "source": "test", "value": 3.0 + 0.05 * math.sin(i * 0.7)}
                for i in range(TRAIN_WEEKS)]
    return TrainingSplit(path="specs/x/training.json", target=TARGET,
                         first=week(0).date().isoformat(),
                         state={"as_of": week(TRAIN_WEEKS).isoformat(), "readings": readings,
                                "absent": []})


def series_values() -> dict[str, list[tuple[str, float]]]:
    """``LEAD`` jumps into the unexplained week; ``LATE`` only over the week forecast."""
    out: dict[str, list[tuple[str, float]]] = {"LEAD": [], "LATE": [], "FLAT": [], "B_TIE": [],
                                               "A_TIE": []}
    for i in range(NEXT + 1):
        out["LEAD"].append((week(i).isoformat(), wiggle(i) + (20.0 if i >= WEEK else 0.0)))
        out["LATE"].append((week(i).isoformat(), wiggle(i) + (20.0 if i >= NEXT else 0.0)))
        out["FLAT"].append((week(i).isoformat(), wiggle(i, 0.5)))
        for tie in ("A_TIE", "B_TIE"):     # identical, so only the name orders them
            out[tie].append((week(i).isoformat(), wiggle(i) + (20.0 if i >= WEEK else 0.0)))
    return out


class Adapter:
    source_id = "example_index"
    rules = SourceRules(source="example_index", series={
        name: SeriesRule(unit="index", minimum=0.0, maximum=1000.0)
        for name in ("LEAD", "LATE", "FLAT", "A_TIE", "B_TIE")})

    def __init__(self, urls: Sequence[str] = (DATA_URL,)) -> None:
        self._urls = list(urls)

    def urls(self, now: datetime.datetime) -> Sequence[str]:
        return self._urls

    def parse(self, url: str, text: str) -> Sequence[Fetched]:
        data = json.loads(text)
        return [Fetched(series=name, unit="index",
                        values=[(datetime.datetime.fromisoformat(t), v) for t, v in values])
                for name, values in sorted(data.items())]

    def published(self, series: str, period: datetime.datetime) -> datetime.datetime:
        # LEAD and the ties are daily market figures, out the same day; the
        # rest are published two days after their period.
        return period if series in ("LEAD", "A_TIE", "B_TIE") else period + datetime.timedelta(
            days=2)


def approved(source_id: str = "example_index", *, cls: str = sensor_sources.PUBLIC,
             page: str = LICENCE_PAGE) -> dict[str, sensor_sources.ApprovedSource]:
    return {source_id: sensor_sources.ApprovedSource(
        id=source_id, publisher="Example", hosts=(HOST,), licence_url=LICENCE_URL,
        licence_sha256=sensor_sources.licence_digest(page), approved_on=datetime.date(2026, 12, 24),
        approver="a human", cls=cls)}


class Fetcher:
    def __init__(self, pages: dict[str, str] | None = None) -> None:
        self.pages = pages if pages is not None else {
            LICENCE_URL: LICENCE_PAGE, DATA_URL: json.dumps(series_values())}
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        if url not in self.pages:
            raise PageRefused(f"{url}: not here")
        return self.pages[url]


def worklist(tmp_path: pathlib.Path, *, explained: bool = False) -> pathlib.Path:
    path = tmp_path / "worklist.jsonl"
    discovery.write(path, [Entry(contract="c", week=week(WEEK).isoformat(),
                                 next_week=week(NEXT).isoformat(), error=1.0, threshold=0.1,
                                 explained=explained, explained_by=(),
                                 sources=("error_series",))])
    return path


def run(tmp_path: pathlib.Path, *, fetch: Fetcher | None = None,
        adapters: dict[str, scout.SourceAdapter] | None = None,
        sources: dict[str, sensor_sources.ApprovedSource] | None = None,
        bounds: scout.Bounds = BOUNDS,
        **kwargs: object) -> scout.Summary:
    return scout.run("c", training(), fetch=fetch or Fetcher(),
                     adapters={"example_index": Adapter()} if adapters is None else adapters,
                     approved=approved() if sources is None else sources,
                     worklist=kwargs.pop("worklist", None) or worklist(tmp_path),  # type: ignore[arg-type]
                     out=tmp_path / "candidates.jsonl", traces=tmp_path / "traces",
                     now=week(NEXT + 2), bounds=bounds, **kwargs)  # type: ignore[arg-type]


def test_lead_warns_ahead_and_late_explains_after_the_fact(tmp_path: pathlib.Path) -> None:
    summary = run(tmp_path)
    tags = {c.series: c.tag for c in summary.candidates}
    assert tags["LEAD"] == scout.WARNS_AHEAD
    assert tags["LATE"] == scout.AFTER_THE_FACT     # never "warns ahead": not known in time
    assert "FLAT" not in tags
    assert summary.captured and not summary.skipped
    assert (tmp_path / "traces" / "example_index.jsonl").exists()


def test_a_late_publication_never_warns_ahead(tmp_path: pathlib.Path) -> None:
    """The same jump into the week, published after it, only explains after the fact."""

    class Lagging(Adapter):
        def published(self, series: str, period: datetime.datetime) -> datetime.datetime:
            return period + datetime.timedelta(days=3)

    summary = run(tmp_path, adapters={"example_index": Lagging()})
    lead = [c for c in summary.candidates if c.series == "LEAD"]
    assert lead and all(c.tag == scout.AFTER_THE_FACT for c in lead)
    assert not any(c.tag == scout.WARNS_AHEAD for c in summary.candidates)


def test_ranking_is_deterministic_with_a_name_tie_break(tmp_path: pathlib.Path) -> None:
    first = run(tmp_path / "a").candidates
    second = run(tmp_path / "b").candidates
    assert first == second
    names = [c.series for c in first]
    assert names.index("A_TIE") < names.index("B_TIE")
    assert [c.score for c in first] == sorted((c.score for c in first), reverse=True)


def test_direction_follows_the_training_correlation(tmp_path: pathlib.Path) -> None:
    weeks = [week(i) for i in range(TRAIN_WEEKS)]
    target = {weeks[i]: 0.1 * math.sin(i) for i in range(1, TRAIN_WEEKS)}
    series = {w: [(w, 10.0 * sum(target.get(x, 0.0) for x in weeks if x <= w))] for w in weeks}
    prof = scout.profile(series, weeks, target, target_bar=0.05, q=0.9)
    assert prof is not None and prof.sign == 1
    up = {**series, week(WEEK - 1): [(week(WEEK - 1), 0.0)], week(WEEK): [(week(WEEK), 50.0)]}
    entry = Entry(contract="c", week=week(WEEK).isoformat(), next_week=week(NEXT).isoformat(),
                  error=1.0, threshold=0.1, explained=False, explained_by=(), sources=())
    agree = scout.rank("c", [entry], {"s": {"x": up}}, {("s", "x"): prof},
                       price_moves={entry.week: 0.3})
    disagree = scout.rank("c", [entry], {"s": {"x": up}}, {("s", "x"): prof},
                          price_moves={entry.week: -0.3})
    unknown = scout.rank("c", [entry], {"s": {"x": up}}, {("s", "x"): prof})
    assert [c.direction for c in agree + disagree + unknown] == [1, -1, 0]
    assert agree[0].score > unknown[0].score > disagree[0].score


def test_explained_weeks_and_other_contracts_are_not_scouted(tmp_path: pathlib.Path) -> None:
    fetch = Fetcher()
    summary = run(tmp_path, fetch=fetch, worklist=worklist(tmp_path, explained=True))
    assert summary.weeks == 0 and not summary.candidates and fetch.calls == []


def test_only_approved_sources_are_fetched(tmp_path: pathlib.Path) -> None:
    fetch = Fetcher()
    summary = run(tmp_path, fetch=fetch, sources={})
    assert fetch.calls == [] and not summary.candidates


def test_an_approved_source_without_an_adapter_is_a_logged_skip(tmp_path: pathlib.Path) -> None:
    summary = run(tmp_path, adapters={})
    assert "no adapter" in summary.skipped["example_index"]
    assert "skipped example_index" in scout.report(summary)


def test_a_url_off_the_approved_hosts_is_refused(tmp_path: pathlib.Path) -> None:
    fetch = Fetcher()
    summary = run(tmp_path, fetch=fetch,
                  adapters={"example_index": Adapter(urls=("https://evil.example.com/x",))})
    assert "SourceNotApproved" in summary.skipped["example_index"]
    assert all("evil" not in url for url in fetch.calls)


def test_a_changed_licence_refuses_the_source_and_pages(tmp_path: pathlib.Path) -> None:
    pages: list[str] = []
    fetch = Fetcher({LICENCE_URL: "<p>Now paid only.</p>", DATA_URL: "{}"})
    summary = run(tmp_path, fetch=fetch, page=lambda subject, body: pages.append(subject))
    assert "LicenceChanged" in summary.skipped["example_index"]
    assert DATA_URL not in fetch.calls and len(pages) == 1


def test_every_source_down_finishes_without_candidates(tmp_path: pathlib.Path) -> None:
    summary = run(tmp_path, fetch=Fetcher({}))
    assert summary.skipped and not summary.candidates and not summary.captured


def test_fetches_are_bounded(tmp_path: pathlib.Path) -> None:
    urls = tuple(f"{DATA_URL}?part={i}" for i in range(6))
    pages = {LICENCE_URL: LICENCE_PAGE, **{u: "{}" for u in urls}}
    fetch = Fetcher(pages)
    summary = run(tmp_path, fetch=fetch, adapters={"example_index": Adapter(urls=urls)},
                  bounds=scout.Bounds(fetches=10, per_source=2))
    assert summary.fetches == 2
    assert [u for u in fetch.calls if u != LICENCE_URL] == list(urls[:2])
    capped = run(tmp_path / "x", fetch=Fetcher(pages),
                 adapters={"example_index": Adapter(urls=urls)},
                 bounds=scout.Bounds(fetches=0, per_source=2))
    assert "fetch limit" in capped.skipped["example_index"]


def test_candidates_are_appended_once(tmp_path: pathlib.Path) -> None:
    first = run(tmp_path)
    assert first.new == len(first.candidates) > 0
    assert scout.write(tmp_path / "candidates.jsonl", first.candidates) == 0
    assert scout.read(tmp_path / "candidates.jsonl") == first.candidates


def test_the_report_shows_no_values_and_marks_private_sources(tmp_path: pathlib.Path) -> None:
    summary = run(tmp_path, sources=approved(cls=sensor_sources.PRIVATE))
    text = scout.report(summary)
    assert all(c.private for c in summary.candidates)
    for _, values in series_values().items():
        for _, value in values:
            assert f"{value:.2f}" not in text and str(value) not in text
    assert scout.WARNS_AHEAD in text and scout.AFTER_THE_FACT in text


def test_value_at_respects_known_at() -> None:
    series = {week(1): [(week(1), 1.0), (week(3), 2.0)], week(2): [(week(4), 5.0)]}
    assert scout.value_at(series, week(2)) == 5.0
    assert scout.value_at(series, week(2), known_by=week(2)) == 1.0   # week 2 not out yet
    assert scout.value_at(series, week(2), known_by=week(3)) == 2.0   # revision known
    assert scout.value_at(series, week(0)) is None


def test_too_little_history_gives_no_profile() -> None:
    weeks = [week(i) for i in range(4)]
    series = {w: [(w, float(i))] for i, w in enumerate(weeks)}
    assert scout.profile(series, weeks, {}, 0.0, 0.9) is None


def test_scout_is_strict_and_its_bounds_are_forbidden() -> None:
    assert policy.classify("sis/scout.py") is policy.ChangeTier.STRICT
    from sis import config

    for key in ("scout_max_fetches", "scout_max_fetches_per_source"):
        assert config.key_for(f"discovery.{key}").tier is config.ConfigTier.FORBIDDEN


def _PUBLIC(host: str) -> list[str]:  # noqa: N802 - a resolver stand-in
    return ["93.184.216.34"]


class _Response:
    def __init__(self, body: bytes, kind: str, url: str) -> None:
        self.status_code, self.headers = 200, {"Content-Type": kind}
        self.url, self._body = url, body
        self.encoding = "utf-8"

    def iter_content(self, size: int) -> list[bytes]:
        return [self._body]


class _Session:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    def get(self, url: str, **_: object) -> _Response:
        return _Response(b"date,value\n2024-01-01,1.5\n", self.kind, url)


def test_data_fetch_keeps_the_text_as_sent_and_refuses_binaries() -> None:
    fetch = HttpDataFetch(_Session("text/csv"), resolve=_PUBLIC)
    assert fetch(DATA_URL) == "date,value\n2024-01-01,1.5\n"
    with pytest.raises(PageRefused):
        HttpDataFetch(_Session("application/zip"), resolve=_PUBLIC)(DATA_URL)
    with pytest.raises(PageRefused):
        HttpDataFetch(_Session("text/csv"), resolve=_PUBLIC)("http://data.example.org/x")


def test_a_redirect_off_the_approved_hosts_is_refused_before_it_is_sent() -> None:
    class Hop:
        def __init__(self) -> None:
            self.asked: list[str] = []

        def get(self, url: str, **_: object) -> _Response:
            self.asked.append(url)
            if url == LICENCE_URL:
                return _Response(LICENCE_PAGE.encode(), "text/html", url)
            r = _Response(b"", "text/csv", url)
            r.status_code, r.headers = 302, {"Location": "https://elsewhere.example.com/x"}
            return r

    session = Hop()
    gated = sensor_sources.GatedFetch(HttpDataFetch(session, resolve=_PUBLIC),
                                      approved=approved())
    with pytest.raises(sensor_sources.SourceNotApproved):
        gated("example_index", DATA_URL)
    assert "https://elsewhere.example.com/x" not in session.asked


def test_the_pager_publishes_a_changed_licence(monkeypatch: pytest.MonkeyPatch) -> None:
    from sis import adapters_real

    sent: list[tuple[str, str]] = []

    class _SNS:
        def __init__(self, arn: str, tel: Any) -> None:
            pass

        def notify(self, severity: Any, title: str, body: str) -> str:
            sent.append((title, body))
            return "m1"

    monkeypatch.setattr(adapters_real, "SNSNotifier", _SNS)
    monkeypatch.setattr(adapters_real.config, "get",
                        lambda key: "arn:aws:sns:us-east-1:1:t"
                        if key == "adapters.notify_sns_topic_arn" else None)
    page = adapters_real.sns_pager()
    assert page is not None and page("licence changed", "eia") == "m1"
    assert sent == [("licence changed", "eia")]
    monkeypatch.setattr(adapters_real.config, "get", lambda key: None)
    assert adapters_real.sns_pager() is None


def test_a_withdrawn_value_supersedes_the_one_before_it() -> None:
    from sis.ports import Reading
    from sis.sensor_input import Absent

    reading = Reading(source="s", series="x", value=5.0, unit="index", event_time=week(2),
                      known_at=week(2))
    gone = Absent(source="s", series="x", event_time=week(2), known_at=week(3), marker="W")
    series = scout.by_period([reading], [gone])["x"]
    assert scout.value_at(series, week(2), known_by=week(2)) == 5.0
    assert scout.value_at(series, week(2)) is None


def test_a_sparse_series_is_not_carried_forward() -> None:
    series = {week(0): [(week(0), 1.0)]}
    assert scout.value_at(series, week(1)) == 1.0
    assert scout.value_at(series, week(5)) is None


def test_a_flag_series_ranks_on_any_flip() -> None:
    weeks = [week(i) for i in range(TRAIN_WEEKS)]
    flags = {w: [(w, 1.0 if i in (5, 17) else 0.0)] for i, w in enumerate(weeks)}
    target = {weeks[i]: 0.1 * math.sin(i) for i in range(1, TRAIN_WEEKS)}
    assert scout.is_flag(flags)
    prof = scout.profile(flags, weeks, target, target_bar=0.05, q=0.9)
    assert prof is not None and prof.threshold == 0.5
    up = {**flags, week(WEEK - 1): [(week(WEEK - 1), 0.0)], week(WEEK): [(week(WEEK), 1.0)]}
    entry = Entry(contract="c", week=week(WEEK).isoformat(), next_week=week(NEXT).isoformat(),
                  error=1.0, threshold=0.1, explained=False, explained_by=(), sources=())
    found = scout.rank("c", [entry], {"t": {"flag": up}}, {("t", "flag"): prof})
    assert [c.series for c in found] == ["flag"]


def test_failed_fetches_count_against_the_limit(tmp_path: pathlib.Path) -> None:
    fetch = Fetcher({LICENCE_URL: LICENCE_PAGE})            # the data page is gone
    summary = run(tmp_path, fetch=fetch)
    assert "example_index" in summary.skipped and summary.fetches == 1


def test_a_source_with_no_page_is_skipped_not_ranked_unchecked(tmp_path: pathlib.Path) -> None:
    summary = run(tmp_path, adapters={"example_index": Adapter(urls=())})
    assert "licence is unchecked" in summary.skipped["example_index"]
    assert not summary.candidates


def test_a_source_with_licensed_series_is_private(tmp_path: pathlib.Path) -> None:
    class Licensed(Adapter):
        rules = SourceRules(source="example_index", series=Adapter.rules.series,
                            licensed=frozenset({"LEAD"}))

    summary = run(tmp_path, adapters={"example_index": Licensed()})
    assert summary.candidates and all(c.private for c in summary.candidates)


# --- the direction in a real run (OMNI-369) --------------------------------------

TARGET_RULES = SourceRules(source="test", series={
    TARGET: SeriesRule(unit="USD", minimum=0.0, maximum=100.0)})


class Directed(Adapter):
    """Two series that follow the target in training, then part over the week forecast."""

    rules = SourceRules(source="example_index", series={
        name: SeriesRule(unit="index", minimum=0.0, maximum=1000.0)
        for name in ("AGAINST", "WITH")})

    def published(self, series: str, period: datetime.datetime) -> datetime.datetime:
        return period + datetime.timedelta(days=2)


def directed_pages() -> Fetcher:
    def values(jump: float) -> list[tuple[str, float]]:
        return [(week(i).isoformat(),
                 500.0 + 20.0 * math.sin(i * 0.7) + (jump if i >= NEXT else 0.0))
                for i in range(NEXT + 1)]

    return Fetcher({LICENCE_URL: LICENCE_PAGE, DATA_URL: json.dumps(
        {"AGAINST": values(-200.0), "WITH": values(200.0)})})


def target_trace(tmp_path: pathlib.Path, *, move: float) -> pathlib.Path:
    """The target's own captured trace: it moved by *move* over the week forecast."""
    path = tmp_path / "target.jsonl"
    fetched = [Fetched(series=TARGET, unit="USD",
                       values=[(week(WEEK), 3.0), (week(NEXT), 3.0 + move)])]
    sensor_trace.append(path, lambda prior: sensor_trace.capture_lines(
        prior, fetched, TARGET_RULES, capture="t1", fetched_at=week(NEXT + 1),
        published=lambda series, period: period + datetime.timedelta(days=1), provenance={}))
    return path


def run_directed(tmp_path: pathlib.Path, trace: pathlib.Path,
                 rules: SourceRules = TARGET_RULES) -> scout.Summary:
    return run(tmp_path, fetch=directed_pages(), adapters={"example_index": Directed()},
               target_trace=trace, target_rules=rules)


@pytest.mark.parametrize(("move", "first"), [(0.5, "WITH"), (-0.5, "AGAINST")])
def test_a_run_scores_direction_from_the_targets_trace(tmp_path: pathlib.Path, move: float,
                                                       first: str) -> None:
    summary = run_directed(tmp_path, target_trace(tmp_path, move=move))
    assert [(c.series == first, c.direction) for c in summary.candidates] == [(True, 1),
                                                                             (False, -1)]
    assert summary.candidates[0].score > summary.candidates[1].score
    assert "direction unknown" not in scout.report(summary)


def test_a_licensed_targets_move_is_never_shown(tmp_path: pathlib.Path) -> None:
    """The sign of its move is derived from it, so the direction stays unknown."""
    licensed = SourceRules(source="test", series=TARGET_RULES.series,
                           licensed=frozenset({TARGET}))
    summary = run_directed(tmp_path, target_trace(tmp_path, move=0.5), licensed)
    assert len(summary.candidates) == 2 and all(c.direction == 0 for c in summary.candidates)
    assert "direction unknown" in scout.report(summary) and "licensed" in scout.report(summary)


def test_a_missing_or_broken_target_trace_says_the_direction_is_unknown(
        tmp_path: pathlib.Path) -> None:
    broken = tmp_path / "broken.jsonl"
    broken.write_text("2.7182 is not json\n", encoding="utf-8")
    for i, trace in enumerate((tmp_path / "nowhere.jsonl", broken)):
        summary = run_directed(tmp_path / str(i), trace)
        assert len(summary.candidates) == 2 and all(c.direction == 0 for c in summary.candidates)
        assert "direction unknown" in scout.report(summary)
        assert "2.7182" not in scout.report(summary)     # an error may quote a licensed value


def test_the_command_reads_the_captured_eia_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from sis.adapters_real import EIA_RULES, EIA_TRACE

    asked: dict[str, Any] = {}

    def fake(contract: str, split: TrainingSplit, **kwargs: Any) -> scout.Summary:
        asked.update(kwargs, target=split.target)
        return scout.Summary()

    monkeypatch.setattr(scout, "run", fake)
    monkeypatch.setattr("sis.adapters_real.sns_pager", lambda: None)
    assert scout.main(["run", "--contract", "ca_price_wholesale"]) == 0
    assert asked["target_trace"] == EIA_TRACE and asked["target_rules"] is EIA_RULES
    assert asked["target"] in EIA_RULES.series and asked["target"] not in EIA_RULES.licensed
