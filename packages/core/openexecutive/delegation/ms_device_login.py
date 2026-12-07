"""REMAP: sign a Microsoft 365 mailbox in for Act as me from Settings.

The browser-free sign-in ``scripts/connect-own-outlook.py`` runs in a
terminal, run by the API instead: Microsoft's device-code flow on the
Executive's own Entra app (``MS365_MCP_CLIENT_ID``, a public client), at
``DELEGATION_MS_AUTHORITY`` (default ``organizations``: any work or school
tenant, each one's admin consenting once). ``start`` asks Microsoft for a
code; the person opens the link and types it, from any browser; a task here
polls Microsoft until they finish, then saves the mailbox through
``delegation.mailboxes.save_account`` (one more mailbox, or a fresh sign-in
for one already connected) in that account's own tenant.

What stays out of reach: the ``device_code`` (the secret half that turns into
tokens) never leaves this module: it isn't returned, logged or written.
Pending sign-ins live in this process's memory only, so a restart drops them
(the person starts again) and leaves no code behind; the API runs one worker.
One pending sign-in per person. Nothing here is a model tool: only the
signed-in person's own authenticated routes (``api/routes/mailboxes.py``)
reach it, and tokens only ever go into the credential file.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from openexecutive.delegation import mailboxes
from openexecutive.delegation.gmail import email_key, normalize_email
from openexecutive.delegation.outlook import (
    CONSUMER_TENANT_ID,
    GRAPH_ME,
    GRAPH_RESOURCE,
    GRAPH_SCOPES,
    LOGIN_BASE,
)

logger = logging.getLogger(__name__)

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
CALENDAR_SCOPE = "Calendars.ReadWrite"
_AUTHORITY_RE = re.compile(r"common|organizations|consumers|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_LINK_RE = re.compile(r"https://[A-Za-z0-9.-]+\.(?:microsoft\.com|microsoftonline\.com)(?:/[A-Za-z0-9/_.-]*)?")
_KNOWN = {s.lower(): s for s in (*GRAPH_SCOPES, CALENDAR_SCOPE, "Calendars.Read")}
_TIMEOUT = httpx.Timeout(20.0)
KEEP_FINISHED = timedelta(minutes=10)

PENDING = "pending"
CONNECTED = "connected"
EXPIRED = "expired"
DECLINED = "declined"
CONSENT_NEEDED = "consent_needed"
WRONG_ACCOUNT = "wrong_account"
NOT_ALLOWED = "not_allowed"
FAILED = "failed"

MESSAGES = {
    PENDING: "Open the link, enter the code, and sign in to the mailbox you want to add.",
    CONNECTED: "Connected.",
    EXPIRED: "The code expired before the sign-in finished. Start again to get a new one.",
    DECLINED: "The sign-in was cancelled, so nothing was connected.",
    CONSENT_NEEDED: (
        "That organization hasn't approved Open Executive yet. Ask its Microsoft 365 admin to "
        "approve it once (the setup guide has the link), then try again."
    ),
    WRONG_ACCOUNT: "You signed in to a different mailbox than the one you were reconnecting. Nothing was changed.",
    NOT_ALLOWED: "That's the Executive's own mailbox, so it can't be added as yours.",
    FAILED: "Microsoft couldn't finish the sign-in. Try again in a minute.",
}
APP_NOT_SET_UP = (
    "Adding a Microsoft account needs the Microsoft 365 app set up on the server "
    "(MS365_MCP_CLIENT_ID). Ask whoever runs Open Executive."
)


class SignInBusy(Exception):
    """A sign-in for this person is already waiting for its code."""


class SignInRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass
class _SignIn:
    person: str
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    expires_at: datetime
    interval: int
    label: str = ""
    calendar: bool = True
    account_id: str | None = None
    person_id: int | None = None
    state: str = PENDING
    message: str = MESSAGES[PENDING]
    mailbox: str = ""
    connected_id: str = ""
    finished_at: datetime | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)


_SIGN_INS: dict[str, _SignIn] = {}
# People whose code request to Microsoft is still in flight: a second start
# meanwhile is refused, so two sign-ins never run side by side.
_STARTING: set[str] = set()

# Seams for tests: the HTTP transport and the wait between polls.
_transport: httpx.AsyncBaseTransport | None = None
_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep


def _now() -> datetime:
    return datetime.now(UTC)


def _client_id() -> str:
    return (os.environ.get("MS365_MCP_CLIENT_ID") or "").strip()


def _authority() -> str:
    from openexecutive.config import get_settings

    value = (get_settings().delegation_ms_authority or "organizations").strip().lower()
    return value if _AUTHORITY_RE.fullmatch(value) else "organizations"


def _exec_address() -> str:
    from openexecutive.config import get_settings

    return normalize_email(get_settings().exec_email_address or "")


def scope_for(calendar: bool) -> str:
    graph = (*GRAPH_SCOPES, CALENDAR_SCOPE) if calendar else GRAPH_SCOPES
    return " ".join(["openid", "profile", "offline_access", *(GRAPH_RESOURCE + s for s in graph)])


def token_tenant(id_token: str) -> str:
    """The signed-in account's tenant id from the sign-in's id token: only
    where to refresh it later (Graph checks everything else)."""
    try:
        body = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (IndexError, ValueError):
        return ""
    tid = str(claims.get("tid") or "").lower() if isinstance(claims, dict) else ""
    return tid if _TID_RE.fullmatch(tid) else ""


def _granted(token: dict[str, Any], calendar: bool) -> list[str]:
    said = str(token.get("scope") or "").split()
    names = [_KNOWN[s.rsplit("/", 1)[-1].lower()] for s in said if s.rsplit("/", 1)[-1].lower() in _KNOWN]
    if names:
        return list(dict.fromkeys(names))
    return [*GRAPH_SCOPES, *([CALENDAR_SCOPE] if calendar else [])]


def _purge(now: datetime) -> None:
    for key, sign_in in list(_SIGN_INS.items()):
        if sign_in.finished_at is not None and now - sign_in.finished_at > KEEP_FINISHED:
            _SIGN_INS.pop(key, None)


def public(sign_in: _SignIn | None) -> dict[str, Any]:
    """What the person's own page may see: never the device code or a token."""
    if sign_in is None:
        return {"state": "none", "message": ""}
    out: dict[str, Any] = {"state": sign_in.state, "message": sign_in.message}
    if sign_in.state == PENDING:
        out |= {
            "user_code": sign_in.user_code,
            "verification_uri": sign_in.verification_uri,
            "expires_at": sign_in.expires_at.isoformat(),
        }
    if sign_in.mailbox:
        out["mailbox"] = sign_in.mailbox
    if sign_in.connected_id:
        out["account_id"] = sign_in.connected_id
    return out


def status(person: str, *, now: datetime | None = None) -> dict[str, Any]:
    at = now or _now()
    _purge(at)
    sign_in = _SIGN_INS.get(normalize_email(person))
    if sign_in is not None and sign_in.state == PENDING and sign_in.expires_at <= at:
        _finish(sign_in, EXPIRED)
    return public(sign_in)


def cancel(person: str) -> bool:
    sign_in = _SIGN_INS.pop(normalize_email(person), None)
    if sign_in is None:
        return False
    if sign_in.task is not None and not sign_in.task.done():
        sign_in.task.cancel()
    return True


def _finish(sign_in: _SignIn, state: str, message: str | None = None) -> None:
    sign_in.state = state
    sign_in.message = message or MESSAGES[state]
    sign_in.finished_at = _now()


def _error_state(body: dict[str, Any]) -> str:
    error = str(body.get("error") or "")
    codes = {str(c) for c in body.get("error_codes") or []}
    text = str(body.get("error_description") or "")
    if error == "authorization_declined":
        return DECLINED
    if error in ("expired_token", "code_expired"):
        return EXPIRED
    if codes & {"65001", "65004", "90094", "90095"} or any(f"AADSTS{c}" in text for c in ("65001", "65004", "90094", "90095")):
        return CONSENT_NEEDED
    return FAILED


async def start(
    person: str, *, label: str = "", calendar: bool = True, account_id: str | None = None,
    person_id: int | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Ask Microsoft for a sign-in code for ``person`` and start waiting for
    it. Raises ``SignInBusy`` while one is still pending, ``SignInRefused``
    when it can't start (no app, a reconnect of a mailbox they don't have,
    Microsoft refused). Must run on the API's event loop."""
    person = normalize_email(person)
    at = now or _now()
    _purge(at)
    current = _SIGN_INS.get(person)
    if person in _STARTING or (current is not None and current.state == PENDING and current.expires_at > at):
        raise SignInBusy(person)
    _STARTING.add(person)
    try:
        return await _start(person, at, current, label=label, calendar=calendar, account_id=account_id,
                            person_id=person_id)
    finally:
        _STARTING.discard(person)


async def _start(
    person: str, at: datetime, current: _SignIn | None, *, label: str, calendar: bool,
    account_id: str | None, person_id: int | None,
) -> dict[str, Any]:
    client_id = _client_id()
    if not client_id:
        raise SignInRefused("app_not_set_up", APP_NOT_SET_UP)
    if account_id is not None:
        box = mailboxes.find(person, account_id)
        if box is None or box.provider != "microsoft":
            raise SignInRefused("not_found", "That mailbox isn't connected.")
        calendar = calendar or box.calendar
    authority = _authority()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=_transport) as client:
            resp = await client.post(
                f"{LOGIN_BASE}/{authority}/oauth2/v2.0/devicecode",
                data={"client_id": client_id, "scope": scope_for(calendar)},
            )
        body = resp.json() if resp.content else {}
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("ms_device_login: couldn't ask for a code (%s)", type(exc).__name__)
        raise SignInRefused("failed", MESSAGES[FAILED]) from exc
    if not isinstance(body, dict):
        body = {}
    if resp.status_code != 200 or not body.get("device_code") or not body.get("user_code"):
        error = str(body.get("error") or resp.status_code)
        logger.warning("ms_device_login: Microsoft refused the code request (%s)", error)
        if error in ("invalid_client", "unauthorized_client"):
            raise SignInRefused("app_not_set_up", APP_NOT_SET_UP)
        raise SignInRefused("failed", MESSAGES[FAILED])
    link = str(body.get("verification_uri") or "")
    sign_in = _SignIn(
        person=person,
        device_code=str(body["device_code"]),
        user_code=str(body["user_code"])[:32],
        verification_uri=link if _LINK_RE.fullmatch(link) else "https://microsoft.com/devicelogin",
        expires_at=at + timedelta(seconds=max(60, min(int(body.get("expires_in") or 900), 1800))),
        interval=max(1, min(int(body.get("interval") or 5), 60)),
        label=mailboxes.clean_label(label),
        calendar=calendar,
        account_id=account_id,
        person_id=person_id,
    )
    if current is not None and current.task is not None and not current.task.done():
        current.task.cancel()
    _SIGN_INS[person] = sign_in
    sign_in.task = asyncio.get_running_loop().create_task(_wait(sign_in, client_id, authority))
    return public(sign_in)


async def _wait(sign_in: _SignIn, client_id: str, authority: str) -> None:
    """Poll Microsoft until the person finishes signing in, or the code expires."""
    form = {"grant_type": DEVICE_GRANT, "client_id": client_id, "device_code": sign_in.device_code}
    interval = sign_in.interval
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=_transport) as client:
            while sign_in.state == PENDING:
                await _sleep(interval)
                if _SIGN_INS.get(sign_in.person) is not sign_in:
                    return  # cancelled, or replaced by a new sign-in
                if _now() >= sign_in.expires_at:
                    _finish(sign_in, EXPIRED)
                    return
                try:
                    resp = await client.post(f"{LOGIN_BASE}/{authority}/oauth2/v2.0/token", data=form)
                    body = resp.json() if resp.content else {}
                except (httpx.HTTPError, ValueError) as exc:
                    logger.info("ms_device_login: a poll failed (%s); trying again", type(exc).__name__)
                    continue
                body = body if isinstance(body, dict) else {}
                if resp.status_code == 200:
                    await _connected(sign_in, body, client, client_id)
                    return
                error = str(body.get("error") or "")
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    interval += 5
                    continue
                state = _error_state(body)
                logger.info("ms_device_login: the sign-in ended (%s)", error or resp.status_code)
                _finish(sign_in, state)
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("ms_device_login: the sign-in failed", exc_info=True)
        if sign_in.state == PENDING:
            _finish(sign_in, FAILED)
    finally:
        sign_in.device_code = ""  # spent either way


async def _connected(sign_in: _SignIn, token: dict[str, Any], client: httpx.AsyncClient, client_id: str) -> None:
    from openexecutive.audit import log_event
    from openexecutive.delegation import sign_in_notice

    refresh = str(token.get("refresh_token") or "")
    access = str(token.get("access_token") or "")
    if not refresh or not access:
        logger.warning("ms_device_login: Microsoft returned no refresh token (is offline_access allowed?)")
        _finish(sign_in, FAILED)
        return
    resp = await client.get(
        GRAPH_ME, params={"$select": "mail,userPrincipalName"}, headers={"Authorization": f"Bearer {access}"},
    )
    me = resp.json() if resp.status_code == 200 and resp.content else {}
    address = normalize_email(str(me.get("mail") or me.get("userPrincipalName") or "")) if isinstance(me, dict) else ""
    if "@" not in address:
        _finish(sign_in, FAILED)
        return
    if address == _exec_address():
        _finish(sign_in, NOT_ALLOWED)
        return
    if sign_in.account_id is not None and email_key(address) != sign_in.account_id:
        _finish(sign_in, WRONG_ACCOUNT)
        return
    if _SIGN_INS.get(sign_in.person) is not sign_in:
        return  # cancelled (or the mailbox removed) while Microsoft answered
    if sign_in.account_id is not None and mailboxes.find(sign_in.person, sign_in.account_id) is None:
        _finish(sign_in, FAILED, "That mailbox was removed while you signed in. Add it again instead.")
        return
    tid = token_tenant(str(token.get("id_token") or ""))
    personal = tid == CONSUMER_TENANT_ID
    # Refresh it later where this account lives: its own tenant.
    tenant = "consumers" if personal else (tid or _authority())
    box = await asyncio.to_thread(
        mailboxes.save_account,
        sign_in.person, address=address, refresh_token=refresh, client_id=client_id, tenant=tenant,
        personal=personal, scopes=_granted(token, sign_in.calendar), label=sign_in.label,
    )
    key = sign_in.person if box.legacy else f"{sign_in.person}#{box.id}"
    await sign_in_notice.note(key, "connected")
    log_event(
        "delegation_mailboxes_changed",
        "Reconnected a mailbox for Act as me" if sign_in.account_id else "Connected a mailbox for Act as me",
        actor="user", private=True, private_to_person=sign_in.person_id,
        details={"person_id": sign_in.person_id, "action": "reconnect" if sign_in.account_id else "add", "account": box.id},
    )
    sign_in.mailbox = address
    sign_in.connected_id = box.id
    _finish(sign_in, CONNECTED, f"Connected {box.name}.")


def cancel_reconnect(person: str, account_id: str) -> bool:
    """Drop ``person``'s pending reconnect of ``account_id`` (it was removed)."""
    sign_in = _SIGN_INS.get(normalize_email(person))
    if sign_in is None or sign_in.account_id != account_id:
        return False
    return cancel(person)


def _reset() -> None:
    """Tests: forget every sign-in."""
    _STARTING.clear()
    for sign_in in _SIGN_INS.values():
        if sign_in.task is not None and not sign_in.task.done():
            sign_in.task.cancel()
    _SIGN_INS.clear()


__all__ = [
    "CONNECTED", "CONSENT_NEEDED", "DECLINED", "EXPIRED", "FAILED", "MESSAGES", "NOT_ALLOWED", "PENDING",
    "SignInBusy", "SignInRefused", "WRONG_ACCOUNT", "cancel", "cancel_reconnect", "public", "scope_for", "start", "status",
    "token_tenant",
]
