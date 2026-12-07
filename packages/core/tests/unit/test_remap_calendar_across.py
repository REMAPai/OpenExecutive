"""REMAP: with several own mailboxes, a calendar read covers every connected
calendar (delegation.calendar.events_for → mailboxes.widen_calendar), and an
invite's clash check fails closed when any one of them can't be read."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from openexecutive.delegation import calendar, invites
from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation.gmail import CalendarEvent, CalendarNotGranted, GmailError
from openexecutive.delegation.outlook import DelegateOutlook

OWNER = "olivia@co.example"
ACME = "olivia@acme.example"
BETA = "olivia@beta.example"
START = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
END = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)


class Cal:
    def __init__(self, address: str) -> None:
        self.email = OWNER
        self.mailbox = address
        self.events: list[CalendarEvent] = []
        self.granted = True
        self.error: Exception | None = None
        self.reads = 0

    async def list_events(self, start: datetime, end: datetime, *, max_results: int = 100) -> list[CalendarEvent]:
        self.reads += 1
        if not self.granted:
            raise CalendarNotGranted("not granted")
        if self.error is not None:
            raise self.error
        return list(self.events)


def _event(eid: str, start: str, end: str, title: str = "Busy") -> CalendarEvent:
    return CalendarEvent(id=eid, title=title, start=f"2026-12-08T{start}:00+00:00", end=f"2026-12-08T{end}:00+00:00")


@pytest.fixture
def cals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    folder = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: folder)
    scopes = ["User.Read", "Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite"]
    acme = mb.save_account(OWNER, address=ACME, refresh_token="r", client_id="c", tenant="t", personal=False,
                           scopes=scopes, label="Acme", now=datetime(2026, 12, 1, tzinfo=UTC))
    beta = mb.save_account(OWNER, address=BETA, refresh_token="r", client_id="c", tenant="t", personal=False,
                           scopes=scopes, label="Beta", now=datetime(2026, 12, 2, tzinfo=UTC))
    fakes = {acme.id: Cal(ACME), beta.id: Cal(BETA)}
    monkeypatch.setattr(mb, "_single", lambda person, box: fakes[box.id])
    # What a caller holds: the person's own client, pinned to the default.
    own = DelegateOutlook(OWNER, path=acme.path)
    return {"acme": fakes[acme.id], "beta": fakes[beta.id], "own": own}


def test_a_calendar_read_covers_every_connected_calendar(cals: dict[str, Any]) -> None:
    cals["acme"].events = [_event("a1", "13:00", "14:00", "Acme sync")]
    cals["beta"].events = [_event("b1", "10:00", "11:00", "Beta board")]
    found = asyncio.run(calendar.events_for(cals["own"], START, END))
    assert [(e.id, e.account) for e in found] == [("b1", "Beta"), ("a1", "Acme")]


def test_a_calendar_not_granted_is_passed_over(cals: dict[str, Any]) -> None:
    cals["acme"].granted = False
    cals["beta"].events = [_event("b1", "10:00", "11:00")]
    assert [e.id for e in asyncio.run(calendar.events_for(cals["own"], START, END))] == ["b1"]


def test_a_failed_calendar_is_left_out_of_a_plain_read(cals: dict[str, Any]) -> None:
    cals["acme"].error = GmailError("graph GET returned 503", maybe_done=True)
    cals["beta"].events = [_event("b1", "10:00", "11:00")]
    assert [e.id for e in asyncio.run(calendar.events_for(cals["own"], START, END))] == ["b1"]


def test_an_invite_clashes_with_a_meeting_on_another_calendar(cals: dict[str, Any]) -> None:
    cals["beta"].events = [_event("b1", "10:00", "11:00", "Beta board")]
    invite = _event("inv", "10:30", "11:30", "Acme review")
    assert asyncio.run(invites.clashes(cals["own"], invite, tz=UTC)) == ["10:00–11:00"]
    assert cals["acme"].reads == 1 and cals["beta"].reads == 1


def test_a_clash_check_is_unknown_when_any_calendar_cant_be_read(cals: dict[str, Any]) -> None:
    """None, so Handle it for me never accepts on its own over a calendar it couldn't see."""
    cals["beta"].error = GmailError("graph GET returned 503", maybe_done=True)
    invite = _event("inv", "10:30", "11:30")
    assert asyncio.run(invites.clashes(cals["own"], invite, tz=UTC)) is None


def test_a_named_mailbox_reads_only_its_own_calendar_but_a_clash_check_reads_all(cals: dict[str, Any]) -> None:
    """Security review: "my Acme calendar" must not come back with Beta's."""
    cals["acme"].events = [_event("a1", "13:00", "14:00", "Acme sync")]
    cals["beta"].events = [_event("b1", "10:00", "11:00", "Beta board")]
    acme_id = mb.accounts(OWNER)[0].id
    own = cals["own"]
    with mb.using(OWNER, acme_id, named=True):
        assert mb.widen_calendar(own) is own
        assert isinstance(mb.widen_calendar(own, strict=True), mb.MultiMailbox)
    with mb.using(OWNER, acme_id):  # scoped for another reason (a card): still every calendar
        assert isinstance(mb.widen_calendar(own), mb.MultiMailbox)
    assert mb._NAMED.get() is False


def test_with_one_mailbox_the_read_is_upstreams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: folder)
    only = mb.save_account(OWNER, address=ACME, refresh_token="r", client_id="c", tenant="t", personal=False,
                           scopes=["Calendars.ReadWrite"])
    own = DelegateOutlook(OWNER, path=only.path)
    assert mb.widen_calendar(own) is own and mb.widen_calendar(own, strict=True) is own


# ── booking a meeting: the principal's own calendars, advisory ───────────────


@pytest.fixture
def principal(cals: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    from types import SimpleNamespace

    from openexecutive.people import store as people_store

    owner = SimpleNamespace(id=1, email=OWNER)
    monkeypatch.setattr(people_store, "find_principal_person", lambda: owner)
    monkeypatch.setattr(calendar, "enabled", lambda person_id: person_id == 1)
    monkeypatch.setattr(gm, "gmail_for", lambda email: cals["own"])
    return owner


def test_a_booking_over_a_meeting_on_any_own_calendar_is_busy(cals: dict[str, Any], principal: Any) -> None:
    cals["beta"].events = [_event("b1", "10:00", "11:00")]
    busy = asyncio.run(mb.principal_busy("2026-12-08T10:30:00+00:00", "2026-12-08T11:30:00+00:00"))
    assert busy is True
    free = asyncio.run(mb.principal_busy("2026-12-08T11:00:00+00:00", "2026-12-08T12:00:00+00:00"))
    assert free is False


def test_a_booking_check_that_cant_tell_says_none(
    cals: dict[str, Any], principal: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert asyncio.run(mb.principal_busy("not a time", "2026-12-08T12:00:00+00:00")) is None
    cals["acme"].granted = cals["beta"].granted = False
    assert asyncio.run(mb.principal_busy("2026-12-08T10:00:00+00:00", "2026-12-08T11:00:00+00:00")) is None
    monkeypatch.setattr(calendar, "enabled", lambda person_id: False)  # Read my calendar off
    assert asyncio.run(mb.principal_busy("2026-12-08T10:00:00+00:00", "2026-12-08T11:00:00+00:00")) is None
