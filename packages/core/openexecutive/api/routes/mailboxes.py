"""REMAP: a person's own mailboxes for Act as me, from Settings.

Add (a Microsoft 365 sign-in with a code, ``delegation.ms_device_login``),
Reconnect, Make default, Rename and Remove. Every route acts on the signed-in
caller's own mailboxes only (``delegation._signed_caller``); adding one,
reconnecting one or changing which one new mail goes from needs the same
signed sign-in as Send, while renaming, removing and cancelling only narrow
what it can do. None of this is a model tool, and no response carries a
token or the sign-in's device code.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from openexecutive.api.routes.delegation import (
    DelegationOut,
    MailboxOut,
    _audit,
    _person_id,
    _refuse,
    _signed_caller,
    _state,
)
from openexecutive.delegation import mailboxes, ms_device_login
from openexecutive.delegation.gmail import normalize_email
from openexecutive.people.models import Person

router = APIRouter()


class ConnectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field("", max_length=200)
    calendar: bool = True
    # Reconnect this mailbox (the sign-in must open the same one).
    account_id: str | None = Field(None, max_length=16)


class ConnectOut(BaseModel):
    # none, pending, connected, expired, declined, consent_needed,
    # wrong_account, not_allowed or failed.
    state: str
    message: str = ""
    # While pending: the code to type, where, and until when.
    user_code: str = ""
    verification_uri: str = ""
    expires_at: str = ""
    # Once connected: the mailbox's address and id.
    mailbox: str = ""
    account_id: str = ""


class LabelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field("", max_length=200)


def _email(person: Person) -> str:
    email = normalize_email(person.email or "")
    if not email:
        raise _refuse(409, "no_email", "Add your email address to your People entry first.")
    return email


def _account(person: Person, account_id: str) -> mailboxes.Mailbox:
    box = mailboxes.find(_email(person), account_id) if mailboxes.valid_account_id(account_id) else None
    if box is None:
        raise _refuse(404, "not_found", "That mailbox isn't connected.")
    return box


def mailboxes_out(person: Person) -> list[MailboxOut]:
    """Each of ``person``'s mailboxes for Settings: no token, no file path."""
    from openexecutive.delegation import sign_in_notice

    email = normalize_email(person.email or "")
    out: list[MailboxOut] = []
    for box in mailboxes.accounts(email) if email else []:
        key = email if box.legacy else f"{email}#{box.id}"
        try:
            broken = sign_in_notice.broken_since(key) is not None
        except Exception:
            broken = False
        out.append(MailboxOut(
            id=box.id, address=box.address, label=box.label, provider=box.provider, tenant=box.tenant,
            calendar=box.calendar, default=box.default, connected_at=box.connected_at,
            status="needs_reconnect" if broken else "ok",
        ))
    return out


@router.post("/delegation/mailboxes/connect", response_model=ConnectOut, status_code=202)
async def start_connect(request: Request, body: ConnectIn) -> ConnectOut:
    """Start a Microsoft sign-in for one more of the caller's mailboxes (or a
    fresh one for ``account_id``). Answers with the code to type."""
    person = _signed_caller(request, narrowing=False)
    person_id = _person_id(person)
    email = _email(person)
    if body.account_id is not None:
        _account(person, body.account_id)
    try:
        started = await ms_device_login.start(
            email, label=body.label, calendar=body.calendar, account_id=body.account_id, person_id=person_id,
        )
    except ms_device_login.SignInBusy:
        raise _refuse(
            409, "sign_in_pending", "A sign-in is already waiting for its code. Finish or cancel it first.",
        ) from None
    except ms_device_login.SignInRefused as refused:
        status = {"not_found": 404, "app_not_set_up": 409}.get(refused.code, 502)
        raise _refuse(status, refused.code, refused.message) from None
    return ConnectOut(**started)


@router.get("/delegation/mailboxes/connect", response_model=ConnectOut)
async def connect_status(request: Request) -> ConnectOut:
    person = _signed_caller(request, narrowing=True)
    return ConnectOut(**ms_device_login.status(_email(person)))


@router.delete("/delegation/mailboxes/connect", response_model=ConnectOut)
async def cancel_connect(request: Request) -> ConnectOut:
    person = _signed_caller(request, narrowing=True)
    ms_device_login.cancel(_email(person))
    return ConnectOut(state="none")


@router.put("/delegation/mailboxes/{account_id}/default", response_model=DelegationOut)
async def make_default(request: Request, account_id: str) -> DelegationOut:
    """New emails (and anything not tied to one mailbox) go from this one."""
    person = _signed_caller(request, narrowing=False)
    box = _account(person, account_id)
    mailboxes.set_default(_email(person), box.id)
    _changed(person, "default", box.id)
    return await _state(person)


@router.put("/delegation/mailboxes/{account_id}/label", response_model=DelegationOut)
async def rename(request: Request, account_id: str, body: LabelIn) -> DelegationOut:
    person = _signed_caller(request, narrowing=True)
    box = _account(person, account_id)
    mailboxes.set_label(_email(person), box.id, body.label)
    _changed(person, "rename", box.id)
    return await _state(person)


@router.delete("/delegation/mailboxes/{account_id}", response_model=DelegationOut)
async def remove(request: Request, account_id: str) -> DelegationOut:
    """Forget one mailbox: its saved sign-in is deleted from this server."""
    from openexecutive.delegation import sign_in_notice

    person = _signed_caller(request, narrowing=True)
    person_id = _person_id(person)
    email = _email(person)
    box = _account(person, account_id)
    ms_device_login.cancel_reconnect(email, box.id)  # a reconnect of it can't land afterwards
    mailboxes.remove(email, box.id)
    mailboxes.forget_watch(person_id, box.id)
    await sign_in_notice.note(email if box.legacy else f"{email}#{box.id}", "not_configured")
    _changed(person, "remove", box.id)
    return await _state(person)


def _changed(person: Person, action: str, account_id: str) -> None:
    person_id = _person_id(person)
    details: dict[str, Any] = {"person_id": person_id, "action": action, "account": account_id}
    _audit("delegation_mailboxes_changed", f"Person {person_id} changed their mailboxes ({action})", details)
