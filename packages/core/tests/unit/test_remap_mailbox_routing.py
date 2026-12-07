"""REMAP: the inbox watcher, reply cards and sends with several own mailboxes
(delegation.mailboxes) — each card is for the mailbox its mail reached, and
is edited, answered and sent from that mailbox only."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.api.caller import Caller
from openexecutive.delegation import gmail as gm
from openexecutive.delegation import inbox
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation.gmail import GmailAuthError, email_key
from openexecutive.delegation.reply_send import send_approved_reply

from . import test_delegation_inbox as _inbox_tests
from .test_delegation_inbox import NOW, OWNER, FakeInbox, _msg

db = _inbox_tests.db
owner = _inbox_tests.owner
models = _inbox_tests.models

ACME = "olivia@acme.example"
BETA = "olivia@beta.example"
LOCAL = Caller("open", "")


@pytest.fixture(autouse=True)
def creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A local login, so the open caller may send (as test_delegation_reply_send).
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    monkeypatch.delenv("CALLER_ASSERTION_PUBLIC_KEYS", raising=False)
    folder = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: folder)
    return folder


def _add(address: str, *, at: str, label: str = "") -> mb.Mailbox:
    return mb.save_account(
        OWNER, address=address, refresh_token="r", client_id="cid", tenant="t", personal=False,
        scopes=["User.Read", "Mail.ReadWrite", "Mail.Send"], label=label, now=datetime.fromisoformat(at),
    )


def _fake(address: str) -> FakeInbox:
    box = FakeInbox()
    box.email = address
    box.aliases = [OWNER]
    return box


@pytest.fixture
def two(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeInbox]:
    """Two connected mailboxes, Acme (the default) and Beta, each a fake."""
    acme = _add(ACME, at="2026-09-01T10:00:00+00:00", label="Acme")
    beta = _add(BETA, at="2026-09-02T10:00:00+00:00", label="Beta")
    fakes = {acme.id: _fake(ACME), beta.id: _fake(BETA)}
    monkeypatch.setattr(mb, "_single", lambda person, box: fakes[box.id])
    return {"acme": fakes[acme.id], "beta": fakes[beta.id], "acme_id": acme.id, "beta_id": beta.id}  # type: ignore[dict-item]


def _scan(person: Any, now: datetime = NOW) -> inbox.ScanResult:
    return asyncio.run(inbox.scan_person(person, now=now))


def _by_thread(person: Any) -> dict[str, Any]:
    return {inbox.card_payload(c)["thread_id"]: c for c in inbox.open_cards(person.id)}


def _send(card: Any, person: Any) -> str:
    return asyncio.run(send_approved_reply(
        card, caller=LOCAL, resolver=person.id, confirm=None, now=NOW + timedelta(minutes=30),
    ))


def test_each_mailbox_is_scanned_and_each_card_names_the_mailbox_its_mail_reached(
    owner: Any, models: dict[str, Any], two: dict[str, Any],
) -> None:
    two["acme"].add(_msg("ma", "ta", to=[ACME]))
    two["beta"].add(_msg("mb", "tb", to=[BETA], sender="ben@northpeak.example", name="Ben"))
    _scan(owner)
    cards = _by_thread(owner)
    assert set(cards) == {"ta", "tb"}
    assert inbox.card_payload(cards["ta"])["mailbox"] == two["acme_id"]
    assert inbox.card_payload(cards["tb"])["mailbox"] == two["beta_id"]
    # Each reply was drafted in the mailbox its mail reached.
    assert [s.thread_id for s in two["acme"].specs] == ["ta"]
    assert [s.thread_id for s in two["beta"].specs] == ["tb"]
    # In one mailbox's scope, that mailbox's cards only.
    with mb.using(OWNER, two["beta_id"]):
        assert [inbox.card_payload(c)["thread_id"] for c in inbox.open_cards(owner.id)] == ["tb"]


def test_a_second_scan_leaves_the_other_mailboxs_cards_open(
    owner: Any, models: dict[str, Any], two: dict[str, Any],
) -> None:
    two["acme"].add(_msg("ma", "ta", to=[ACME]))
    two["beta"].add(_msg("mb", "tb", to=[BETA], sender="ben@northpeak.example", name="Ben"))
    _scan(owner)
    _scan(owner, now=NOW + timedelta(minutes=10))
    # Acme's scan never looked for Beta's thread in Acme (it'd close it as gone).
    assert "thread:tb" not in two["acme"].calls and "thread:ta" not in two["beta"].calls
    assert set(_by_thread(owner)) == {"ta", "tb"}


def test_a_reply_goes_out_from_the_mailbox_its_mail_reached(
    owner: Any, models: dict[str, Any], two: dict[str, Any],
) -> None:
    two["acme"].add(_msg("ma", "ta", to=[ACME]))
    two["beta"].add(_msg("mb", "tb", to=[BETA], sender="ben@northpeak.example", name="Ben"))
    _scan(owner)
    card = _by_thread(owner)["tb"]
    _send(card, owner)
    assert two["beta"].sent and not two["acme"].sent
    assert not [c for c in two["acme"].calls if c.startswith("send:")]


def test_one_broken_mailbox_does_not_stop_the_others_and_keeps_its_own_health(
    owner: Any, models: dict[str, Any], two: dict[str, Any],
) -> None:
    two["acme"].profile_error = GmailAuthError("invalid_grant")
    two["beta"].add(_msg("mb", "tb", to=[BETA], sender="ben@northpeak.example", name="Ben"))
    _scan(owner)
    assert set(_by_thread(owner)) == {"tb"}
    rows = mb.watch_rows(owner.id)
    assert rows[two["acme_id"]]["status"] != rows[two["beta_id"]]["status"]
    assert rows[two["beta_id"]]["status"] in mb._QUIET
    # The person's own row reports the trouble.
    assert inbox.get_watch(owner.id).status == rows[two["acme_id"]]["status"]


def test_a_card_from_before_the_upgrade_is_sent_from_the_original_mailbox(
    owner: Any, models: dict[str, Any], creds: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Upstream: one mailbox, the single file. A card made then has no mailbox.
    creds.mkdir(parents=True, exist_ok=True)
    (creds / f"{email_key(OWNER)}.json").write_text(json.dumps({
        "version": 1, "provider": "microsoft", "email": OWNER, "account": "work", "scopes": [],
        "microsoft": {"refresh_token": "r", "client_id": "c", "tenant": "t"},
    }))
    original = _fake(OWNER)
    original.aliases = []
    original.add(_msg("m1", "t1"))
    asyncio.run(inbox.scan_person(owner, gmail=original, now=NOW))
    [card] = inbox.open_cards(owner.id)
    assert "mailbox" not in inbox.card_payload(card)
    # Then a second mailbox is connected and made the default.
    acme = _add(ACME, at="2026-09-03T10:00:00+00:00")
    mb.set_default(OWNER, acme.id)
    other = _fake(ACME)
    fakes = {email_key(OWNER): original, acme.id: other}
    monkeypatch.setattr(mb, "_single", lambda person, box: fakes[box.id])
    _send(card, owner)
    assert original.sent and not other.sent


def test_a_card_step_runs_in_its_mailboxs_scope(owner: Any, two: dict[str, Any]) -> None:
    seen: list[str | None] = []

    @mb.card_scoped
    async def step(card: Any) -> None:
        seen.append(mb.scoped_id(OWNER))
        client = gm.gmail_for(OWNER)
        seen.append(client.email)

    invite = SimpleNamespace(
        approver_person_id=owner.id,
        proposed_payload_json=json.dumps({"person_id": owner.id, "mailbox": two["beta_id"]}),
    )
    asyncio.run(step(invite))
    assert seen == [two["beta_id"], BETA]
    assert mb.scoped_id(OWNER) is None  # and reset after


def test_an_invite_card_is_stamped_with_the_mailbox_it_reached_and_listed_there(
    owner: Any, two: dict[str, Any],
) -> None:
    from openexecutive.delegation import invites
    from openexecutive.memory.decision_ledger import get_decision_instance

    payload = {"person_id": owner.id, "event_id": "ev1", "title": "Board", "start": "2026-10-02T09:00:00+00:00"}
    with mb.using(OWNER, two["beta_id"]):
        beta_card = invites.create_card("k-beta", payload, person_id=owner.id, on_its_own=False)
    with mb.using(OWNER, two["acme_id"]):
        acme_card = invites.create_card("k-acme", payload | {"event_id": "ev2"}, person_id=owner.id, on_its_own=False)
    assert beta_card is not None and acme_card is not None
    stored = get_decision_instance(beta_card)
    assert stored is not None and json.loads(stored.proposed_payload_json)["mailbox"] == two["beta_id"]
    with mb.using(OWNER, two["beta_id"]):
        assert [c.id for c in invites.open_cards(owner.id)] == [beta_card]
    assert {c.id for c in invites.open_cards(owner.id)} == {beta_card, acme_card}
