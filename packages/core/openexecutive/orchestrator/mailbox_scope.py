"""REMAP: the speaker's mail and calendar tools with several own mailboxes
(delegation.mailboxes).

Upstream, each tool reads "their mailbox". With several, a tool reads them
all as one (``MultiMailbox``: each item says which mailbox it is in, as
``account``) unless:

- the model names one with ``account`` (an address or label): the tool then
  runs in that mailbox's scope only, and a new email goes from it; or
- the tool works on one thread or message (``thread_id``, ``message_id``,
  ``forward_message_id``): it runs in the scope of the mailbox that holds it,
  so a reply is drafted, and later sent, from the mailbox the email reached,
  and "your own" messages are that mailbox's.

Nothing changes for one mailbox (or none), a workflow reading as its creator,
or a turn that brings its own client. The ``account`` property is static text
in the tool schemas, so the cached tool block stays the same turn to turn.
"""
from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable
from typing import Any

ACCOUNT = "account"
ACCOUNT_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": (
        "Only when they have several mailboxes: which one, by its address or label (as `account` on what "
        "came back shows). Leave it out to use all of them, or, for a new email, their default mailbox."
    ),
}
# The tools that take ``account``.
ACCOUNT_TOOLS = frozenset({
    "ghostwrite_email", "my_calendar", "my_email_awaiting_reply", "search_my_email", "what_came_in",
})
# The inputs that name one thread (False) or one message (True).
_IDS: tuple[tuple[str, bool], ...] = (("thread_id", False), ("message_id", True), ("forward_message_id", True))

Handler = Callable[[dict[str, Any]], Awaitable[str]]


def add_account(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``tools``, each one in ``ACCOUNT_TOOLS`` copied with the optional
    ``account`` input added (the same text every time). The originals are
    left as they are, for a workflow's reads (``workflow_reads``)."""
    out: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("name") in ACCOUNT_TOOLS:
            schema = dict(tool["input_schema"])
            schema["properties"] = {**schema.get("properties", {}), ACCOUNT: dict(ACCOUNT_PROPERTY)}
            tool = {**tool, "input_schema": schema}
        out.append(tool)
    return out


def account_of(item: Any) -> dict[str, str]:
    """``{"account": ...}`` for an item read from several mailboxes (its label,
    else its address); nothing with one mailbox."""
    account = getattr(item, "account", "") or ""
    return {ACCOUNT: account} if isinstance(account, str) and account else {}


def _error(message: str) -> str:
    return json.dumps({"error": message})


def scoped(name: str, handler: Handler) -> Handler:
    """``handler`` run in the scope of the mailbox the call is about."""

    @functools.wraps(handler)
    async def run(tool_input: dict[str, Any]) -> str:
        from openexecutive.delegation import mailboxes
        from openexecutive.delegation.gmail import GmailError, GmailNotFound
        from openexecutive.orchestrator.delegation_tools import _open_mailbox, _writer
        from openexecutive.orchestrator.mail_read_tools import AS_CREATOR

        wanted = str(tool_input.get(ACCOUNT) or "").strip()[:200] if isinstance(tool_input, dict) else ""
        if AS_CREATOR.get() is not None:
            return await handler(tool_input)  # a workflow reads as its creator: their default mailbox
        writer = _writer(name)
        if isinstance(writer, str) or not isinstance(writer.mailbox, mailboxes.MultiMailbox):
            return await handler(tool_input)  # refused, one mailbox, or a turn's own client
        email = writer.email
        named = bool(wanted) and name in ACCOUNT_TOOLS
        ident, message = next(
            ((str(tool_input.get(k) or ""), m) for k, m in _IDS if tool_input.get(k)), ("", False),
        )
        if not named and not ident:
            return await handler(tool_input)
        # Naming or finding it reads their mailboxes (a refusal lists them):
        # make the turn private first.
        refused = await _open_mailbox(writer)
        if refused is not None:
            return refused
        if named:
            box = mailboxes.resolve(email, wanted)
            if isinstance(box, str):
                return _error(box)
            with mailboxes.using(email, box.id, named=True):
                return await handler(tool_input)
        try:
            box = await writer.mailbox.locate(ident, message=message)
        except (GmailNotFound, GmailError):
            return await handler(tool_input)  # it says so itself
        with mailboxes.using(email, box.id):
            return await handler(tool_input)

    return run


def scope_all(handlers: dict[str, Handler]) -> dict[str, Handler]:
    return {name: scoped(name, handler) for name, handler in handlers.items()}


__all__ = ["ACCOUNT", "ACCOUNT_PROPERTY", "ACCOUNT_TOOLS", "account_of", "add_account", "scope_all", "scoped"]
