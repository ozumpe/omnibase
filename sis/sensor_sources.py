"""sis.sensor_sources — which outside data sources a human has approved (OMNI-323).

Sensor discovery (epic OMNI-321) lets a model look for new data sources. It
may *propose* any it finds; it may *read* only the ones a human has approved,
and approval is a licence decision: a source enters the approved list only
after a person has read its licence and said yes. This module is that gate.

**The approved list** is ``specs/sensor_sources.json``, written by a human
and merged through a reviewed PR like every other file under ``specs/``
(which the loop may never write, :mod:`sis.policy`). Each entry names the
source, the hosts its data may come from, the licence page the human read and
the sha256 of that page's text as they read it (:func:`licence_digest`), when
and by whom it was approved, and its class: ``public`` (values may appear in
public files) or ``private`` (model-only, kept under ``specs/<name>/private/``
like the LA spot price).

**Nothing a page says can approve anything.** Approval is an entry in that
file and nothing else: no ticked box in Jira, no text in a fetched page, no
model output is read as one.

**A licence that changed is no longer approved.** :func:`check_licence`
compares the page's text now with the digest the human approved; on a
difference the source is refused until a human approves the new text, and a
human is paged.

**Every read of a discovered source's data goes through** :func:`require` (or
:class:`GatedFetch`, which calls it), which refuses a source that is not in
the list or a URL outside the source's hosts. The engine's own sensors from
before sensor discovery (EIA's bulk file, OMNI-31, and the event signal
derived from it, OMNI-227) predate this file and are not discovered sources;
they keep their own doors.

This module is FORBIDDEN to the loop: a loop able to edit it could approve
its own inputs.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import html.parser
import json
import pathlib
import re
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sis.paths import PROJECT_ROOT

APPROVED_SOURCES = PROJECT_ROOT / "specs" / "sensor_sources.json"

PUBLIC = "public"
PRIVATE = "private"
CLASSES = (PUBLIC, PRIVATE)

# A source id: lower-case words joined by dots, dashes or underscores. It is
# written into Jira, file names and logs, so nothing else is accepted.
_SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{1,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


class SourceNotApproved(PermissionError):
    """A discovered source's data was asked for, and no human has approved it."""


class LicenceChanged(SourceNotApproved):
    """The licence page no longer reads as the text a human approved."""


@dataclass(frozen=True)
class ApprovedSource:
    """One human-approved source."""

    id: str
    publisher: str
    hosts: tuple[str, ...]        # where its data may be fetched from
    licence_url: str
    licence_sha256: str           # of licence_text(page) as the human read it
    approved_on: datetime.date
    approver: str
    cls: str                      # PUBLIC or PRIVATE
    purpose: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "publisher": self.publisher, "hosts": list(self.hosts),
                "licence_url": self.licence_url, "licence_sha256": self.licence_sha256,
                "approved_on": self.approved_on.isoformat(), "approver": self.approver,
                "class": self.cls, "purpose": self.purpose}


def valid_source_id(value: str) -> bool:
    """Whether *value* is a well-formed source id. Pure."""
    return bool(_SOURCE_ID.fullmatch(value))


def _https(url: str, where: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{where}: {url!r} is not an https URL")
    return url


def parse_entry(data: Mapping[str, Any], where: str = "entry") -> ApprovedSource:
    """One entry of the approved list, checked field by field. Pure; raises ValueError."""
    def text(key: str) -> str:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{where}: {key!r} must be a non-empty string")
        return value.strip()

    source_id = text("id")
    if not valid_source_id(source_id):
        raise ValueError(f"{where}: id {source_id!r} must match {_SOURCE_ID.pattern}")
    hosts = data.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        raise ValueError(f"{where}: 'hosts' must be a non-empty list")
    clean_hosts = []
    for host in hosts:
        if not isinstance(host, str) or not _HOST.fullmatch(host.lower()) \
                or not re.search(r"[a-z]", host.lower().rsplit(".", 1)[-1]):
            raise ValueError(f"{where}: host {host!r} is not a host name")
        clean_hosts.append(host.lower())
    digest = text("licence_sha256").lower()
    if not _SHA256.fullmatch(digest):
        raise ValueError(f"{where}: licence_sha256 is not a sha256 hex digest")
    cls = text("class")
    if cls not in CLASSES:
        raise ValueError(f"{where}: class {cls!r} must be one of {', '.join(CLASSES)}")
    try:
        approved_on = datetime.date.fromisoformat(text("approved_on"))
    except ValueError:
        raise ValueError(f"{where}: approved_on must be an ISO date") from None
    purpose = data.get("purpose", "")
    return ApprovedSource(
        id=source_id, publisher=text("publisher"), hosts=tuple(clean_hosts),
        licence_url=_https(text("licence_url"), where), licence_sha256=digest,
        approved_on=approved_on, approver=text("approver"), cls=cls,
        purpose=purpose if isinstance(purpose, str) else "")


def parse(text: str) -> dict[str, ApprovedSource]:
    """The approved list from the file's text, by id. Pure; raises ValueError."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ValueError("the approved-sources file must be an object with a 'sources' list")
    out: dict[str, ApprovedSource] = {}
    for index, raw in enumerate(data["sources"]):
        if not isinstance(raw, dict):
            raise ValueError(f"sources[{index}] is not an object")
        entry = parse_entry(raw, f"sources[{index}]")
        if entry.id in out:
            raise ValueError(f"sources[{index}]: id {entry.id!r} is listed twice")
        out[entry.id] = entry
    return out


def load(path: pathlib.Path = APPROVED_SOURCES) -> dict[str, ApprovedSource]:
    """The approved list. A missing file approves nothing; a malformed one raises."""
    if not path.exists():
        return {}
    return parse(path.read_text(encoding="utf-8"))


def licence_text(page: str) -> str:
    """A licence page reduced to its words, so markup and spacing changes don't count. Pure.

    Scripts, styles and tags are dropped, entities decoded and runs of white
    space collapsed. What is left is what a human reads, and what the digest
    covers.
    """
    reader = _Words()
    reader.feed(page)
    reader.close()
    return " ".join(" ".join(reader.words).split())


class _Words(html.parser.HTMLParser):
    """The text of a page outside scripts, styles and comments, in linear time."""

    _HIDDEN = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.words: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1
        self.words.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self._hidden:
            self._hidden -= 1
        self.words.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.words.append(data)


def licence_digest(page: str) -> str:
    """The sha256 of a licence page's words (:func:`licence_text`). Pure."""
    return hashlib.sha256(licence_text(page).encode("utf-8")).hexdigest()


def require(source_id: str, url: str | None = None, *,
            approved: Mapping[str, ApprovedSource] | None = None) -> ApprovedSource:
    """The approved entry for *source_id*, or raise :class:`SourceNotApproved`.

    With *url*, it must also be https and on one of the source's hosts (or a
    subdomain of one). *approved* defaults to :func:`load`.
    """
    listed = load() if approved is None else approved
    entry = listed.get(source_id)
    if entry is None:
        raise SourceNotApproved(
            f"source {source_id!r} is not in specs/sensor_sources.json: a human must read "
            "and approve its licence before any of its data is read")
    if url is not None:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            port = -1
        if parsed.scheme != "https" or parsed.username is not None \
                or parsed.password is not None or port not in (None, 443) or not any(
                host == h or host.endswith("." + h) for h in entry.hosts):
            raise SourceNotApproved(
                f"{url!r} is not an https URL on the hosts approved for {source_id!r} "
                f"({', '.join(entry.hosts)})")
    return entry


def check_licence(entry: ApprovedSource, page: str) -> None:
    """Raise :class:`LicenceChanged` unless *page* reads as the approved licence. Pure."""
    now = licence_digest(page)
    if now != entry.licence_sha256:
        raise LicenceChanged(
            f"the licence of {entry.id!r} at {entry.licence_url} changed since "
            f"{entry.approver} approved it on {entry.approved_on.isoformat()} "
            f"(sha256 {entry.licence_sha256[:12]}... now {now[:12]}...): the source is "
            "refused until a human approves the new text")


Fetch = Callable[[str], str]


class GatedFetch:
    """Fetches a discovered source's data, only if a human approved the source.

    Before the first data fetch of a source it fetches the licence page and
    checks it (:func:`check_licence`); a changed licence refuses the source
    for the rest of the run and pages through *page*, if given.
    """

    def __init__(self, fetch: Fetch, *, approved: Mapping[str, ApprovedSource] | None = None,
                 page: Callable[[str, str], object] | None = None) -> None:
        self._fetch = fetch
        self._approved = load() if approved is None else dict(approved)
        self._page = page
        self._checked: dict[str, LicenceChanged | None] = {}

    def _get(self, source_id: str, url: str, *, licence: bool = False) -> str:
        """Fetch *url*; a fetcher that follows redirects checks each hop's host first.

        A hop must be on the source's approved hosts, or, for the licence page,
        on the licence page's own host.
        """
        checked = getattr(self._fetch, "fetch_checked", None)
        if not callable(checked):
            return self._fetch(url)
        home = urllib.parse.urlsplit(url).hostname if licence else None

        def hop(target: str) -> None:
            if home is not None and urllib.parse.urlsplit(target).hostname == home \
                    and target.startswith("https://"):
                return
            require(source_id, target, approved=self._approved)

        return str(checked(url, hop))

    def __call__(self, source_id: str, url: str) -> str:
        entry = require(source_id, url, approved=self._approved)
        if source_id not in self._checked:
            try:
                check_licence(entry, self._get(source_id, entry.licence_url, licence=True))
                self._checked[source_id] = None
            except LicenceChanged as exc:
                self._checked[source_id] = exc
                if self._page is not None:
                    self._page(f"sis: the licence of {source_id} changed", str(exc))
        refused = self._checked[source_id]
        if refused is not None:
            raise refused
        return self._get(source_id, url)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sis.sensor_sources",
                                     description="The approved sensor sources (OMNI-323).")
    sub = parser.add_subparsers(dest="command", required=True)
    digest = sub.add_parser("digest", help="the licence_sha256 of a saved licence page")
    digest.add_argument("page", type=pathlib.Path,
                        help="the licence page as you read it, saved as HTML or text")
    sub.add_parser("list", help="list the approved sources")
    args = parser.parse_args(argv)
    if args.command == "digest":
        print(licence_digest(args.page.read_text(encoding="utf-8", errors="replace")))
        return 0
    try:
        listed = load()
    except ValueError as exc:
        print(f"specs/sensor_sources.json: {exc}", file=sys.stderr)
        return 2
    for entry in listed.values():
        print(f"{entry.id}  {entry.cls}  {entry.publisher}  approved {entry.approved_on} "
              f"by {entry.approver}  {entry.licence_url}")
    if not listed:
        print("no approved sources")
    return 0


__all__ = ["APPROVED_SOURCES", "CLASSES", "PRIVATE", "PUBLIC", "ApprovedSource", "GatedFetch",
           "LicenceChanged", "SourceNotApproved", "check_licence", "licence_digest",
           "licence_text", "load", "main", "parse", "parse_entry", "require",
           "valid_source_id"]


if __name__ == "__main__":
    raise SystemExit(main())
