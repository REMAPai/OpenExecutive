"""REMAP: the speaker's mail tools and cards with several own mailboxes
(orchestrator.mailbox_scope, delegation.mailboxes.label_cards)."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation.gmail import GmailNotFound, MailThread
from openexecutive.orchestrator import delegation_tools, mailbox_scope
from openexecutive.orchestrator import mail_read_tools as reads

OWNER = "olivia@co.example"
ACME = "olivia@acme.example"
BETA = "olivia@beta.example"


@pytest.fixture
def boxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, mb.Mailbox]:
    monkeypatch.setattr(gm, "credentials_dir", lambda: tmp_path / "creds")
    acme = mb.save_account(OWNER, address=ACME, refresh_token="r", client_id="c", tenant="t", personal=False,
                           scopes=["Mail.Send"], label="Acme", now=datetime(2026, 12, 1, tzinfo=UTC))
    beta = mb.save_account(OWNER, address=BETA, refresh_token="r", client_id="c", tenant="t", personal=False,
                           scopes=["Mail.Send"], label="Beta", now=datetime(2026, 12, 2, tzinfo=UTC))
    return {"acme": acme, "beta": beta}


class Holder:
    """A mailbox fake that holds some threads and messages."""

    def __init__(self, threads: set[str]) -> None:
        self.threads = threads

    @staticmethod
    def valid_id(value: object) -> bool:
        return isinstance(value, str) and bool(value)

    async def get_thread(self, thread_id: str) -> MailThread:
        if thread_id not in self.threads:
            raise GmailNotFound("404")
        return MailThread(id=thread_id, messages=[])

    async def get_message(self, message_id: str) -> Any:
        if message_id not in self.threads:
            raise GmailNotFound("404")
        return SimpleNamespace(id=message_id)


@pytest.fixture
def tool(boxes: dict[str, mb.Mailbox], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A speaker with two mailboxes, and a tool handler that records the
    mailbox scope it ran in."""
    fakes = {boxes["acme"].id: Holder({"ta"}), boxes["beta"].id: Holder({"tb", "mb1"})}
    monkeypatch.setattr(mb, "_single", lambda person, box: fakes[box.id])
    opened: list[str] = []
    seen: list[str | None] = []

    def writer(name: str = "") -> Any:
        return SimpleNamespace(email=OWNER, mailbox=gm.gmail_for(OWNER), pinned=None, person=None)

    async def open_mailbox(w: Any) -> str | None:
        opened.append("open")
        return None

    monkeypatch.setattr(delegation_tools, "_writer", writer)
    monkeypatch.setattr(delegation_tools, "_open_mailbox", open_mailbox)

    async def handler(tool_input: dict[str, Any]) -> str:
        seen.append(mb.scoped_id(OWNER))
        return json.dumps({"status": "ok"})

    return {"opened": opened, "seen": seen, "handler": handler}


def _call(name: str, handler: Any, tool_input: dict[str, Any]) -> Any:
    return asyncio.run(mailbox_scope.scoped(name, handler)(tool_input))


def test_the_account_input_is_offered_on_the_listing_tools_only() -> None:
    tools = {t["name"]: t for t in delegation_tools.DELEGATION_TOOLS}
    for name in mailbox_scope.ACCOUNT_TOOLS:
        assert tools[name]["input_schema"]["properties"]["account"] == mailbox_scope.ACCOUNT_PROPERTY
    for name in ("read_my_email", "read_my_email_attachment", "remind_me"):
        if name in tools:
            assert "account" not in tools[name]["input_schema"].get("properties", {})
    # The upstream constants (a workflow's reads) are left as they were.
    assert "account" not in reads.SEARCH_MY_EMAIL_TOOL["input_schema"]["properties"]
    # Static text: the same schema every time (the cached tool block).
    assert mailbox_scope.add_account([reads.SEARCH_MY_EMAIL_TOOL]) == mailbox_scope.add_account(
        [reads.SEARCH_MY_EMAIL_TOOL]
    )


def test_every_mailbox_tool_is_scoped() -> None:
    for name in delegation_tools.MAILBOX_TOOL_NAMES:
        assert delegation_tools.DELEGATION_TOOL_HANDLERS[name].__wrapped__ is not None  # type: ignore[attr-defined]


def test_a_named_account_runs_the_tool_in_that_mailbox(tool: dict[str, Any], boxes: dict[str, mb.Mailbox]) -> None:
    _call("search_my_email", tool["handler"], {"query": "x", "account": "beta"})
    _call("ghostwrite_email", tool["handler"], {"intent": "x", "account": ACME.upper()})
    assert tool["seen"] == [boxes["beta"].id, boxes["acme"].id]
    assert mb.scoped_id(OWNER) is None


def test_an_unknown_account_is_refused_with_their_mailboxes(tool: dict[str, Any]) -> None:
    out = json.loads(_call("search_my_email", tool["handler"], {"account": "gamma"}))
    assert "Acme (olivia@acme.example)" in out["error"] and tool["seen"] == []


def test_naming_a_mailbox_in_a_turn_that_isnt_private_is_refused_before_any_is_listed(
    tool: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review: the refusal for an unknown name lists their
    mailboxes, so the turn must be made private (or refused) first."""
    async def refuse(w: Any) -> str | None:
        return json.dumps({"error": "private turn needed"})

    monkeypatch.setattr(delegation_tools, "_open_mailbox", refuse)
    for name in ("gamma", "acme"):
        out = _call("search_my_email", tool["handler"], {"account": name})
        assert json.loads(out) == {"error": "private turn needed"}
    assert tool["seen"] == []


def test_a_named_mailbox_is_marked_named_for_the_calendar(tool: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    named: list[bool] = []

    async def handler(tool_input: dict[str, Any]) -> str:
        named.append(mb._NAMED.get())
        return "{}"

    _call("my_calendar", handler, {"account": "acme"})
    _call("my_calendar", handler, {})
    _call("read_my_email", handler, {"thread_id": "tb"})
    assert named == [True, False, False] and tool["opened"] == ["open", "open"]


def test_no_account_reads_them_all(tool: dict[str, Any]) -> None:
    _call("search_my_email", tool["handler"], {"query": "x"})
    assert tool["seen"] == [None] and tool["opened"] == []


def test_a_thread_is_worked_on_in_the_mailbox_that_holds_it(
    tool: dict[str, Any], boxes: dict[str, mb.Mailbox],
) -> None:
    _call("read_my_email", tool["handler"], {"thread_id": "tb"})
    _call("ghostwrite_email", tool["handler"], {"intent": "reply", "thread_id": "ta"})
    _call("read_my_email_attachment", tool["handler"], {"message_id": "mb1", "index": 1})
    assert tool["seen"] == [boxes["beta"].id, boxes["acme"].id, boxes["beta"].id]
    # The turn was made private before any mailbox was read to find it.
    assert tool["opened"] == ["open", "open", "open"]


def test_a_thread_in_no_mailbox_is_left_to_the_tool(tool: dict[str, Any]) -> None:
    _call("read_my_email", tool["handler"], {"thread_id": "nowhere"})
    assert tool["seen"] == [None]


def test_a_workflow_reading_as_its_creator_is_left_alone(tool: dict[str, Any]) -> None:
    token = reads.AS_CREATOR.set(SimpleNamespace())
    try:
        _call("search_my_email", tool["handler"], {"account": "beta"})
    finally:
        reads.AS_CREATOR.reset(token)
    assert tool["seen"] == [None]


def test_one_mailbox_is_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gm, "credentials_dir", lambda: tmp_path / "creds")
    mb.save_account(OWNER, address=ACME, refresh_token="r", client_id="c", tenant="t", personal=False, scopes=[])
    seen: list[Any] = []
    monkeypatch.setattr(
        delegation_tools, "_writer",
        lambda name="": SimpleNamespace(email=OWNER, mailbox=gm.gmail_for(OWNER), pinned=None, person=None),
    )

    async def handler(tool_input: dict[str, Any]) -> str:
        seen.append(mb.scoped_id(OWNER))
        return "{}"

    _call("search_my_email", handler, {"account": "anything", "thread_id": "t"})
    assert seen == [None]


def test_items_say_which_mailbox_only_with_several() -> None:
    assert mailbox_scope.account_of(SimpleNamespace(account="Acme")) == {"account": "Acme"}
    assert mailbox_scope.account_of(SimpleNamespace(account="")) == {}
    assert mailbox_scope.account_of(object()) == {}


# ── cards ─────────────────────────────────────────────────────────────────────


@dataclass
class Card:
    decision_id: int
    thread_id: str = "t1"
    draft_id: str = "d1"
    gmail_link: str = "x"
    mailbox: str = "Gmail"
    account_label: str = ""
    account_address: str = ""


def test_each_card_names_the_mailbox_it_came_to(boxes: dict[str, mb.Mailbox]) -> None:
    instances = [
        SimpleNamespace(id=1, proposed_payload_json=json.dumps({"mailbox": boxes["beta"].id})),
        SimpleNamespace(id=2, proposed_payload_json=json.dumps({"mailbox": boxes["acme"].id})),
    ]
    out = mb.label_cards(OWNER, [Card(1), Card(2), Card(3)], instances)
    assert (out[0].account_label, out[0].account_address, out[0].mailbox) == ("Beta", BETA, "Outlook")
    assert out[1].account_address == ACME and out[2] == Card(3)
    assert out[0].gmail_link not in ("", "x")  # rebuilt for that mailbox


def test_with_one_mailbox_cards_are_as_they_were(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gm, "credentials_dir", lambda: tmp_path / "creds")
    mb.save_account(OWNER, address=ACME, refresh_token="r", client_id="c", tenant="t", personal=False, scopes=[])
    cards = [Card(1)]
    assert mb.label_cards(OWNER, cards, [SimpleNamespace(id=1, proposed_payload_json="{}")]) is cards
