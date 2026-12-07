"""REMAP: several own mailboxes for Act as me (delegation/mailboxes.py) — the
store, the scope, and the composite that reads them all as one."""
from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation import outlook as ol
from openexecutive.delegation.gmail import (
    CalendarEvent,
    CalendarNotGranted,
    CreatedDraft,
    DraftInfo,
    DraftSpec,
    GmailNotFound,
    MailMessage,
    MailThread,
    ThreadSummary,
    email_key,
)

OWNER = "olivia@co.example"
ACME = "olivia@acme.example"
BETA = "olivia@beta.example"
TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: folder)
    ol._TOKENS.clear()
    ol._GRANTED.clear()
    return folder


def _legacy(folder: Path, *, mailbox: str = OWNER, provider: str = "microsoft") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{email_key(OWNER)}.json"
    if provider == "microsoft":
        data: dict[str, Any] = {
            "version": 1, "provider": "microsoft", "email": OWNER, "account": "work",
            "scopes": ["User.Read", "Mail.ReadWrite", "Mail.Send"],
            "microsoft": {"refresh_token": "legacy-r", "client_id": "cid", "tenant": TENANT_A},
        }
    else:
        data = {"version": 1, "email": OWNER, "authorized_user": {
            "refresh_token": "g", "client_id": "c", "client_secret": "s",
        }}
    if mailbox != OWNER:
        data["mailbox"] = mailbox
    path.write_text(json.dumps(data))
    return path


def _add(address: str, tenant: str = TENANT_B, *, label: str = "", calendar: bool = True, at: str = "") -> mb.Mailbox:
    from datetime import datetime

    scopes = ["User.Read", "Mail.ReadWrite", "Mail.Send", *(["Calendars.ReadWrite"] if calendar else [])]
    return mb.save_account(
        OWNER, address=address, refresh_token=f"r-{address}", client_id="cid", tenant=tenant, personal=False,
        scopes=scopes, label=label, now=datetime.fromisoformat(at) if at else None,
    )


# ── the store ─────────────────────────────────────────────────────────────────


def test_an_upstream_single_file_is_listed_as_the_default_with_nothing_moved(creds: Path) -> None:
    path = _legacy(creds)
    before = path.read_bytes()
    [box] = mb.accounts(OWNER)
    assert box.legacy and box.default and box.address == OWNER and box.provider == "microsoft"
    assert box.id == email_key(OWNER) and box.tenant == TENANT_A
    # Nothing written, and every upstream reader still gets the upstream answers.
    assert path.read_bytes() == before and sorted(p.name for p in creds.iterdir()) == [path.name]
    assert mb.path_for(OWNER) is None and mb.client_for(OWNER) is None
    assert gm.credential_path(OWNER) == path
    assert isinstance(gm.gmail_for(OWNER), ol.DelegateOutlook)


def test_no_mailbox_is_upstream_too(creds: Path) -> None:
    assert mb.accounts(OWNER) == [] and mb.client_for(OWNER) is None
    assert gm.credential_path(OWNER) == creds / f"{email_key(OWNER)}.json"


def test_the_first_mailbox_connected_is_the_default(creds: Path) -> None:
    first = _add(ACME, label="Acme", at="2026-12-01T10:00:00+00:00")
    second = _add(BETA, label="Beta", at="2026-12-02T10:00:00+00:00")
    found = mb.accounts(OWNER)
    assert [b.address for b in found] == [ACME, BETA]
    assert found[0].default and not found[1].default
    assert (first.label, second.label) == ("Acme", "Beta")
    assert second.path.name == f"{email_key(OWNER)}.{email_key(BETA)}.json"


def test_an_existing_legacy_mailbox_stays_the_default_when_more_are_added(creds: Path) -> None:
    _legacy(creds)
    _add(ACME)
    found = mb.accounts(OWNER)
    assert found[0].legacy and found[0].default and found[1].address == ACME


def test_make_default_rename_and_remove(creds: Path) -> None:
    _legacy(creds)
    acme = _add(ACME, label="Acme")
    mb.set_default(OWNER, acme.id)
    assert mb.accounts(OWNER)[0].address == ACME
    mb.set_label(OWNER, acme.id, "  Acme‮ Ltd \x07 ")
    assert mb.find(OWNER, acme.id).label == "Acme Ltd"  # type: ignore[union-attr]
    mb.set_label(OWNER, acme.id, "")
    assert mb.find(OWNER, acme.id).label == ""  # type: ignore[union-attr]
    # Removing the default makes the legacy one the default again.
    mb.remove(OWNER, acme.id)
    [left] = mb.accounts(OWNER)
    assert left.legacy and left.default and not acme.path.exists()
    with pytest.raises(KeyError):
        mb.remove(OWNER, acme.id)


def test_removing_the_default_promotes_the_next_connected(creds: Path) -> None:
    a = _add(ACME, at="2026-12-01T10:00:00+00:00")
    _add(BETA, at="2026-12-02T10:00:00+00:00")
    c = _add("olivia@gamma.example", at="2026-12-03T10:00:00+00:00")
    mb.remove(OWNER, a.id)
    assert [b.address for b in mb.accounts(OWNER)] == [BETA, c.address]
    assert mb.accounts(OWNER)[0].default


def test_connecting_the_same_mailbox_again_replaces_its_sign_in_and_keeps_its_label(creds: Path) -> None:
    _add(ACME, label="Acme")
    b = _add(BETA)
    mb.set_default(OWNER, b.id)
    again = mb.save_account(
        OWNER, address=ACME, refresh_token="new", client_id="cid", tenant=TENANT_B, personal=False, scopes=["Mail.Send"],
    )
    assert again.label == "Acme" and not again.default
    assert json.loads(again.path.read_text())["microsoft"]["refresh_token"] == "new"
    assert len(mb.accounts(OWNER)) == 2


def test_reconnecting_the_legacy_mailbox_rewrites_the_legacy_file(creds: Path) -> None:
    path = _legacy(creds, mailbox=ACME)
    saved = mb.save_account(
        OWNER, address=ACME, refresh_token="new", client_id="cid", tenant=TENANT_A, personal=False, scopes=[],
    )
    assert saved.path == path and saved.legacy
    assert json.loads(path.read_text())["microsoft"]["refresh_token"] == "new"
    assert len(mb.accounts(OWNER)) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_files_are_owner_only_and_no_temp_file_is_left(creds: Path) -> None:
    box = _add(ACME, label="Acme")
    assert stat.S_IMODE(box.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(mb.prefs_path(OWNER).stat().st_mode) == 0o600
    assert stat.S_IMODE(creds.stat().st_mode) == 0o700
    assert not [p for p in creds.iterdir() if p.name.endswith(".tmp")]


def test_the_prefs_file_holds_no_token_and_no_file_name_holds_an_address(creds: Path) -> None:
    _add(ACME, label="Acme")
    _add(BETA)
    prefs = mb.prefs_path(OWNER).read_text()
    assert "r-olivia" not in prefs and "refresh" not in prefs
    assert not [p for p in creds.iterdir() if "@" in p.name or "olivia" in p.name]
    assert not [p for p in creds.iterdir() if p.name.endswith(".tmp")]
    assert "r-olivia" not in repr(mb.accounts(OWNER))


def test_a_file_for_another_person_or_a_bad_name_is_ignored(creds: Path) -> None:
    _add(ACME)
    stray = creds / f"{email_key(OWNER)}.{'z' * 16}.json"
    stray.write_text(json.dumps({"email": OWNER, "provider": "microsoft"}))
    other = creds / f"{email_key(OWNER)}.{email_key('x@y.example')}.json"
    other.write_text(json.dumps({"email": "mallory@evil.example", "provider": "microsoft", "mailbox": "x@y.example"}))
    assert [b.address for b in mb.accounts(OWNER)] == [ACME]


# ── the scope ─────────────────────────────────────────────────────────────────


def test_the_scope_steers_every_upstream_reader_to_one_mailbox(creds: Path) -> None:
    _legacy(creds)
    acme = _add(ACME)
    legacy_id = email_key(OWNER)
    # No scope: the default (the legacy file) for the single-file readers.
    assert gm.mailbox_of(OWNER) == OWNER
    with mb.using(OWNER, acme.id):
        assert gm.credential_path(OWNER) == acme.path
        assert gm.mailbox_of(OWNER) == ACME
        assert gm.credential_provider(OWNER) == "microsoft"
        cred = ol.load_credential(OWNER)
        assert cred is not None and cred.tenant == TENANT_B and cred.refresh_token == f"r-{ACME}"
        client = gm.gmail_for(OWNER)
        assert isinstance(client, ol.DelegateOutlook) and client.account_path == acme.path and client.mailbox == ACME
        assert mb.stamp(OWNER) == {"mailbox": acme.id}
        assert mb.notice_key(OWNER) == f"{OWNER}#{acme.id}"
    with mb.using(OWNER, legacy_id):
        assert mb.notice_key(OWNER) == OWNER  # upstream's key for the upstream file
    assert mb.scoped_id(OWNER) is None and mb.stamp(OWNER) == {}


def test_an_unknown_mailbox_in_scope_opens_nothing(creds: Path) -> None:
    _add(ACME)
    _add(BETA)
    with mb.using(OWNER, "0" * 16):
        assert ol.load_credential(OWNER) is None
        with pytest.raises(gm.GmailNotConfigured):
            asyncio.run(gm.gmail_for(OWNER).profile_email())


def test_a_pinned_client_never_drifts_to_another_mailbox(creds: Path) -> None:
    acme = _add(ACME)
    beta = _add(BETA)
    with mb.using(OWNER, acme.id):
        client = gm.gmail_for(OWNER)
    with mb.using(OWNER, beta.id):
        assert client.mailbox == ACME and client._cred().tenant == TENANT_B  # its own file
        assert client.account_path == acme.path


def test_a_record_without_a_mailbox_belongs_to_the_legacy_one(creds: Path) -> None:
    _legacy(creds)
    acme = _add(ACME)
    mb.set_default(OWNER, acme.id)
    assert mb.record_id(OWNER, {}) == email_key(OWNER)
    assert mb.record_id(OWNER, {"mailbox": acme.id}) == acme.id
    assert mb.record_id(OWNER, {"mailbox": "../../etc/passwd"}) == email_key(OWNER)
    cards = [{"mailbox": acme.id, "n": 1}, {"n": 2}]
    with mb.using(OWNER, acme.id):
        assert mb.only_in_scope(cards, lambda c: c) == [cards[0]]
    with mb.using(OWNER, email_key(OWNER)):
        assert mb.only_in_scope(cards, lambda c: c) == [cards[1]]
    assert mb.only_in_scope(cards, lambda c: c) == cards


def test_a_single_person_record_needs_no_scope(creds: Path) -> None:
    _legacy(creds)
    assert mb.record_id(OWNER, {}) is None


def test_a_record_made_with_one_settings_mailbox_is_stamped_and_stays_with_it(
    creds: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review: with one mailbox added from Settings (not the upstream
    file) nothing scopes a record, so it must still be stamped; otherwise a
    second mailbox made the default later would claim it."""
    acme = _add(ACME, at="2026-12-01T09:00:00+00:00")
    assert mb.stamp(OWNER) == {"mailbox": acme.id}
    monkeypatch.setattr(mb, "_person_email", lambda person_id: OWNER if person_id == 7 else "")
    drafts_db = tmp_path / "drafts.db"
    mb.note_draft(11, 7, db_path=drafts_db)
    beta = _add(BETA, at="2026-12-02T09:00:00+00:00")
    mb.set_default(OWNER, beta.id)
    assert mb.draft_mailbox(11, db_path=drafts_db) == acme.id
    # Unstamped (older) records: the mailbox connected first, not the new default.
    assert mb.record_id(OWNER, {}) == acme.id
    # With several and no scope nothing says which: no stamp, no note.
    assert mb.stamp(OWNER) == {}
    mb.note_draft(12, 7, db_path=drafts_db)
    assert mb.draft_mailbox(12, db_path=drafts_db) is None
    with mb.using(OWNER, beta.id):
        assert mb.stamp(OWNER) == {"mailbox": beta.id}
        mb.note_draft(13, 7, db_path=drafts_db)
    assert mb.draft_mailbox(13, db_path=drafts_db) == beta.id
    # Another person's scope never stamps this person's record.
    with mb.using("someone@else.example", beta.id):
        assert mb.stamp(OWNER) == {}


def test_upstream_records_stay_unstamped(creds: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _legacy(creds)
    assert mb.stamp(OWNER) == {}
    monkeypatch.setattr(mb, "_person_email", lambda person_id: OWNER)
    mb.note_draft(1, 7, db_path=tmp_path / "drafts.db")
    assert mb.draft_mailbox(1, db_path=tmp_path / "drafts.db") is None


def test_removing_a_mailbox_drops_its_cached_access_token(creds: Path) -> None:
    acme = _add(ACME)
    cred = ol.load_credential(OWNER, path=acme.path)
    assert cred is not None
    ol._TOKENS[ol._token_key(cred)] = ("access", 9e12)
    ol._TOKENS["other"] = ("keep", 9e12)
    mb.remove(OWNER, acme.id)
    assert ol._token_key(cred) not in ol._TOKENS and "other" in ol._TOKENS


def test_resolve_by_address_label_or_default(creds: Path) -> None:
    _add(ACME, label="Acme")
    _add(BETA, label="Beta Ltd")
    assert mb.resolve(OWNER, "").address == ACME  # type: ignore[union-attr]
    assert mb.resolve(OWNER, "beta ltd").address == BETA  # type: ignore[union-attr]
    assert mb.resolve(OWNER, BETA.upper()).address == BETA  # type: ignore[union-attr]
    refusal = mb.resolve(OWNER, "Gamma")
    assert isinstance(refusal, str) and "Acme (olivia@acme.example)" in refusal


# ── the token refresh: each mailbox in its own tenant ────────────────────────


def test_a_refresh_goes_to_the_mailboxs_own_tenant_and_saves_into_its_own_file(creds: Path) -> None:
    _legacy(creds)
    acme = _add(ACME, tenant=TENANT_B)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={
                "access_token": "a", "expires_in": 3600, "refresh_token": "rotated",
                "scope": "User.Read Mail.ReadWrite Mail.Send",
            })
        return httpx.Response(200, json={"mail": ACME})

    client = ol.DelegateOutlook(OWNER, path=acme.path, transport=httpx.MockTransport(handle))
    assert asyncio.run(client.profile_email()) == ACME
    assert str(seen[0].url) == f"https://login.microsoftonline.com/{TENANT_B}/oauth2/v2.0/token"
    assert parse_qs(seen[0].content.decode())["refresh_token"] == [f"r-{ACME}"]
    assert json.loads(acme.path.read_text())["microsoft"]["refresh_token"] == "rotated"
    legacy = json.loads((creds / f"{email_key(OWNER)}.json").read_text())
    assert legacy["microsoft"]["refresh_token"] == "legacy-r"  # untouched


# ── the composite ─────────────────────────────────────────────────────────────


class Box:
    """One fake mailbox: threads, drafts, events, keyed by its own ids."""

    def __init__(self, address: str, tag: str) -> None:
        self.email = OWNER
        self.mailbox = address
        self.tag = tag
        self.threads: dict[str, MailThread] = {}
        self.drafts: dict[str, DraftInfo] = {}
        self.events: list[CalendarEvent] = []
        self.calendar = True
        self.deleted: list[str] = []
        self.created: list[DraftSpec] = []
        self.answered: list[tuple[str, bool]] = []
        self.status = "ok"
        self.in_scope: list[str | None] = []

    @staticmethod
    def valid_id(value: object) -> bool:
        return isinstance(value, str) and bool(value)

    def add(self, thread_id: str, message_id: str, subject: str = "Hi") -> None:
        self.threads[thread_id] = MailThread(id=thread_id, messages=[MailMessage(
            id=message_id, thread_id=thread_id, from_addr="dana@x.example", subject=subject,
            date=f"2026-12-0{len(self.threads) + 1}", labels=["INBOX"],
        )])

    async def profile_email(self) -> str:
        self.in_scope.append(mb.scoped_id(OWNER))
        if self.status == "broken":
            raise gm.GmailAuthError("invalid_grant")
        return self.mailbox

    async def send_as_addresses(self) -> list[str]:
        return [self.mailbox]

    async def search_threads(self, query: str, *, max_results: int = 5) -> list[ThreadSummary]:
        return [ThreadSummary(id=t.id, subject=t.messages[0].subject, sender="dana", date=t.messages[0].date)
                for t in self.threads.values()]

    async def get_thread(self, thread_id: str) -> MailThread:
        self.in_scope.append(mb.scoped_id(OWNER))
        if thread_id not in self.threads:
            raise GmailNotFound("404")
        return self.threads[thread_id]

    async def get_draft(self, draft_id: str) -> DraftInfo | None:
        return self.drafts.get(draft_id)

    async def delete_draft(self, draft_id: str) -> bool:
        self.deleted.append(draft_id)
        return self.drafts.pop(draft_id, None) is not None

    async def create_draft(self, spec: DraftSpec) -> CreatedDraft:
        self.created.append(spec)
        draft_id = f"{self.tag}-d{len(self.created)}"
        message = MailMessage(id=f"{draft_id}m", thread_id=spec.thread_id or f"{self.tag}-new", labels=["DRAFT"])
        self.drafts[draft_id] = DraftInfo(draft_id=draft_id, message=message)
        return CreatedDraft(draft_id=draft_id, message_id=message.id, thread_id=message.thread_id)

    async def list_events(self, start: Any, end: Any, *, max_results: int = 100) -> list[CalendarEvent]:
        if not self.calendar:
            raise CalendarNotGranted("no")
        if self.status == "broken":
            raise gm.GmailError("graph GET returned 503", maybe_done=True)
        return list(self.events)

    async def answer_invite(self, event_id: str, *, accept: bool) -> None:
        self.answered.append((event_id, accept))


@pytest.fixture
def two(creds: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Box, Box]:
    acme = _add(ACME, label="Acme", at="2026-12-01T10:00:00+00:00")
    beta = _add(BETA, label="Beta", at="2026-12-02T10:00:00+00:00")
    boxes = {acme.id: Box(ACME, "a"), beta.id: Box(BETA, "b")}
    monkeypatch.setattr(mb, "_single", lambda person, box: boxes[box.id])
    return boxes[acme.id], boxes[beta.id]


def test_with_several_mailboxes_gmail_for_reads_them_all(two: tuple[Box, Box]) -> None:
    a, b = two
    client = gm.gmail_for(OWNER)
    assert isinstance(client, mb.MultiMailbox) and client.mailbox == ACME
    a.add("ta", "ma", "From Acme")
    b.add("tb", "mb", "From Beta")
    found = asyncio.run(client.search_threads("x"))
    assert {(s.id, s.account) for s in found} == {("ta", "Acme"), ("tb", "Beta")}
    thread = asyncio.run(client.get_thread("tb"))
    assert thread.messages[0].account == "Beta"
    # Read inside its own mailbox's scope only.
    assert b.in_scope[-1] == email_key(BETA)


def test_a_reply_draft_goes_to_the_mailbox_that_holds_the_thread(two: tuple[Box, Box]) -> None:
    a, b = two
    b.add("tb", "mb")
    client = gm.gmail_for(OWNER)
    created = asyncio.run(client.create_draft(DraftSpec(to=["dana@x.example"], subject="Re", body="ok", thread_id="tb")))
    assert created.draft_id == "b-d1" and a.created == [] and len(b.created) == 1


def test_a_new_email_goes_from_the_default_unless_another_is_named(two: tuple[Box, Box]) -> None:
    a, b = two
    client = gm.gmail_for(OWNER)
    asyncio.run(client.create_draft(DraftSpec(to=["x@y.example"], subject="New", body="hi")))
    assert len(a.created) == 1 and b.created == []
    beta = mb.resolve(OWNER, "beta")
    assert isinstance(beta, mb.Mailbox)
    named = mb.MultiMailbox(OWNER, mb.accounts(OWNER), target=beta)
    asyncio.run(named.create_draft(DraftSpec(to=["x@y.example"], subject="New", body="hi")))
    assert len(b.created) == 1 and len(a.created) == 1
    # And with the mailbox chosen by scope, a pinned client: that one only.
    with mb.using(OWNER, beta.id):
        assert gm.gmail_for(OWNER) is b


def test_the_composite_never_sends(two: tuple[Box, Box]) -> None:
    """A send always goes through one mailbox's own pinned client."""
    assert not hasattr(mb.MultiMailbox, "send_draft")


def test_a_delete_only_reaches_the_mailbox_that_holds_the_draft(two: tuple[Box, Box]) -> None:
    a, b = two
    b.add("tb", "mb")
    client = gm.gmail_for(OWNER)
    created = asyncio.run(client.create_draft(DraftSpec(to=["d@x.example"], subject="Re", body="ok", thread_id="tb")))
    fresh = gm.gmail_for(OWNER)  # nothing remembered: it has to look
    assert asyncio.run(fresh.delete_draft(created.draft_id)) is True
    assert a.deleted == [] and b.deleted == [created.draft_id]
    assert asyncio.run(fresh.delete_draft("nowhere")) is False and a.deleted == [] and b.deleted == [created.draft_id]


def test_a_thread_in_no_mailbox_is_not_found(two: tuple[Box, Box]) -> None:
    with pytest.raises(GmailNotFound):
        asyncio.run(gm.gmail_for(OWNER).get_thread("nope"))


def test_events_from_every_granted_calendar_tagged_and_in_order(two: tuple[Box, Box]) -> None:
    a, b = two
    a.events = [CalendarEvent(id="e2", title="Acme sync", start="2026-12-08T11:00:00+00:00", end="2026-12-08T12:00:00+00:00")]
    b.events = [CalendarEvent(id="e1", title="Beta board", start="2026-12-08T09:00:00+00:00", end="2026-12-08T10:00:00+00:00")]
    from datetime import datetime

    events = asyncio.run(gm.gmail_for(OWNER).list_events(datetime(2026, 12, 8), datetime(2026, 12, 9)))
    assert [(e.id, e.account) for e in events] == [("e1", "Beta"), ("e2", "Acme")]
    a.calendar = False  # not granted: passed over
    assert [e.id for e in asyncio.run(gm.gmail_for(OWNER).list_events(datetime(2026, 12, 8), datetime(2026, 12, 9)))] == ["e1"]
    b.calendar = False
    with pytest.raises(CalendarNotGranted):
        asyncio.run(gm.gmail_for(OWNER).list_events(datetime(2026, 12, 8), datetime(2026, 12, 9)))


def test_a_strict_read_fails_when_any_calendar_fails(two: tuple[Box, Box]) -> None:
    from datetime import datetime

    _a, b = two
    b.status = "broken"
    lenient = asyncio.run(mb.MultiMailbox(OWNER, mb.accounts(OWNER)).list_events(datetime(2026, 12, 8), datetime(2026, 12, 9)))
    assert lenient == []
    with pytest.raises(gm.GmailError):
        asyncio.run(mb.MultiMailbox(OWNER, mb.accounts(OWNER), strict=True).list_events(
            datetime(2026, 12, 8), datetime(2026, 12, 9),
        ))


def test_status_is_connected_while_any_mailbox_opens_and_each_is_checked_in_its_scope(
    two: tuple[Box, Box],
) -> None:
    a, b = two
    b.status = "broken"
    with gm.status_memo():
        assert asyncio.run(gm.gmail_status(OWNER)) == "connected"
    assert a.in_scope == [email_key(ACME)] and b.in_scope == [email_key(BETA)]
    a.status = "broken"
    assert asyncio.run(gm.gmail_status(OWNER)) == "needs_reconnect"


def test_each_mailbox_has_its_own_status(two: tuple[Box, Box]) -> None:
    _a, b = two
    b.status = "broken"
    beta = mb.resolve(OWNER, "Beta")
    acme = mb.resolve(OWNER, "Acme")
    assert isinstance(beta, mb.Mailbox) and isinstance(acme, mb.Mailbox)
    with mb.using(OWNER, beta.id):
        assert asyncio.run(gm.gmail_status(OWNER)) == "needs_reconnect"
    with mb.using(OWNER, acme.id):
        assert asyncio.run(gm.gmail_status(OWNER)) == "connected"


def test_a_mailbox_signed_in_as_another_address_is_a_mismatch(two: tuple[Box, Box]) -> None:
    _a, b = two
    b.mailbox = "someone@else.example"  # the sign-in now opens another mailbox
    beta = mb.resolve(OWNER, "Beta")
    assert isinstance(beta, mb.Mailbox)
    with mb.using(OWNER, beta.id):
        assert asyncio.run(gm.gmail_status(OWNER)) == "mismatch"


# ── Home's reconnect rows ─────────────────────────────────────────────────────


def test_one_reconnect_row_per_broken_mailbox_naming_it(
    creds: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.briefing import needs_reconnecting
    from openexecutive.delegation import sign_in_notice
    from openexecutive.memory import episodic

    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "e.db")
    _legacy(creds)
    acme = _add(ACME, label="Acme")
    _add(BETA)
    sign_in_notice._claim(f"{OWNER}#{acme.id}", __import__("datetime").datetime(2026, 12, 7), None)
    [row] = needs_reconnecting.mailbox_rows(OWNER, "/delegate#as-you")
    assert row["key"] == f"reconnect:mailbox:{acme.id}" and "Acme (olivia@acme.example)" in row["title"]
    sign_in_notice._claim(OWNER, __import__("datetime").datetime(2026, 12, 7), None)
    assert len(needs_reconnecting.mailbox_rows(OWNER, "/delegate#as-you")) == 2


def test_a_single_mailbox_keeps_upstreams_one_row(creds: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

    from openexecutive.briefing import needs_reconnecting
    from openexecutive.delegation import sign_in_notice
    from openexecutive.memory import episodic

    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "e.db")
    _legacy(creds)
    sign_in_notice._claim(OWNER, datetime(2026, 12, 7), None)
    assert needs_reconnecting.mailbox_rows(OWNER, "/x") == [needs_reconnecting.mailbox_row(OWNER, "/x")]
    assert needs_reconnecting.mailbox_rows(OWNER, "/x")[0]["key"] == needs_reconnecting.MAILBOX_KEY


def test_setup_status_names_each_mailbox_and_the_broken_one(
    creds: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from openexecutive.delegation import sign_in_notice
    from openexecutive.memory import episodic

    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "e.db")
    _legacy(creds)
    assert mb.setup_line(OWNER) == ""  # one mailbox: upstream's wording
    acme = _add(ACME, label="Acme")
    sign_in_notice._claim(f"{OWNER}#{acme.id}", datetime(2026, 12, 7), None)
    assert mb.setup_line(OWNER) == f"2 mailboxes: {OWNER} (default), Acme (needs reconnecting)."
