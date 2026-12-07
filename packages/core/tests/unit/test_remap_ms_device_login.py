"""REMAP: adding a Microsoft 365 mailbox from Settings (delegation.ms_device_login),
against a scripted Microsoft: never a real sign-in."""
from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation import ms_device_login as login
from openexecutive.delegation.gmail import email_key

OWNER = "olivia@co.example"
ACME = "olivia@acme.example"
TID = "11111111-2222-3333-4444-555555555555"


def _id_token(tid: str) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'tid': tid, 'oid': 'x'})}.sig"


class Microsoft:
    """The device-code and token endpoints, and Graph's /me, scripted."""

    def __init__(self) -> None:
        self.polls: list[dict[str, Any]] = []   # what each token poll answers, in order
        self.address = ACME
        self.tid = TID
        self.requests: list[httpx.Request] = []
        self.code_status = 200
        self.code_body: dict[str, Any] = {
            "device_code": "DEVICE-SECRET", "user_code": "ABCD-EFGH",
            "verification_uri": "https://microsoft.com/devicelogin", "expires_in": 900, "interval": 5,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/devicecode"):
            return httpx.Response(self.code_status, json=self.code_body)
        if path.endswith("/token"):
            answer = self.polls.pop(0) if self.polls else {"error": "authorization_pending"}
            if "error" in answer:
                return httpx.Response(400, json=answer)
            return httpx.Response(200, json=answer)
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(200, json={"mail": self.address})
        return httpx.Response(404)

    def success(self, scope: str = "") -> dict[str, Any]:
        return {
            "access_token": "AT", "refresh_token": "RT", "id_token": _id_token(self.tid), "expires_in": 3600,
            "scope": scope or "openid offline_access https://graph.microsoft.com/User.Read "
            "https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/Mail.Send "
            "https://graph.microsoft.com/Calendars.ReadWrite",
        }


@pytest.fixture
def ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Microsoft]:
    folder = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: folder)
    monkeypatch.setenv("MS365_MCP_CLIENT_ID", "app-id")
    monkeypatch.setenv("EXEC_EMAIL_ADDRESS", "exec@co.example")
    fake = Microsoft()
    monkeypatch.setattr(login, "_transport", httpx.MockTransport(fake))
    sleeps: list[float] = []

    async def no_wait(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(login, "_sleep", no_wait)
    fake.sleeps = sleeps  # type: ignore[attr-defined]
    notes: list[tuple[str, str]] = []

    async def note(key: str, status: str, **_: Any) -> bool:
        notes.append((key, status))
        return False

    from openexecutive.delegation import sign_in_notice

    monkeypatch.setattr(sign_in_notice, "note", note)
    fake.notes = notes  # type: ignore[attr-defined]
    audits: list[tuple[str, dict[str, Any]]] = []
    import openexecutive.audit as audit

    monkeypatch.setattr(audit, "log_event", lambda kind, summary, **kw: audits.append((kind, kw)))
    fake.audits = audits  # type: ignore[attr-defined]
    login._reset()
    yield fake
    login._reset()


def _run(body: Callable[[], Any]) -> Any:
    async def go() -> Any:
        return await body()

    return asyncio.run(go())


async def _start_and_finish(**kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    started = await login.start(OWNER, **kw)
    task = login._SIGN_INS[OWNER].task
    assert task is not None
    await task
    return started, login.status(OWNER)


def test_start_shows_the_code_and_link_and_never_the_device_code(ms: Microsoft) -> None:
    async def body() -> dict[str, Any]:
        started = await login.start(OWNER, label="Acme")
        assert login.status(OWNER)["state"] == "pending"
        login.cancel(OWNER)
        return started

    started = _run(body)
    assert started["state"] == "pending" and started["user_code"] == "ABCD-EFGH"
    assert started["verification_uri"] == "https://microsoft.com/devicelogin" and started["expires_at"]
    assert "DEVICE-SECRET" not in json.dumps(started)
    asked = ms.requests[0]
    assert asked.url.path == "/organizations/oauth2/v2.0/devicecode"
    form = parse_qs(asked.content.decode())
    assert form["client_id"] == ["app-id"]
    assert "https://graph.microsoft.com/Mail.Send" in form["scope"][0] and "offline_access" in form["scope"][0]
    assert "Calendars.ReadWrite" in form["scope"][0]


def test_a_finished_sign_in_saves_the_mailbox_in_its_own_tenant(ms: Microsoft) -> None:
    ms.polls = [{"error": "authorization_pending"}, {"error": "slow_down"}, ms.success()]
    started, done = _run(lambda: _start_and_finish(label="Acme", person_id=7))
    assert done["state"] == "connected" and done["mailbox"] == ACME and done["account_id"] == email_key(ACME)
    assert "user_code" not in done
    [box] = mb.accounts(OWNER)
    assert (box.address, box.label, box.tenant, box.default, box.calendar) == (ACME, "Acme", TID, True, True)
    saved = json.loads(box.path.read_text())
    assert saved["microsoft"] == {"refresh_token": "RT", "client_id": "app-id", "tenant": TID}
    # Polled at Microsoft's pace, slowing down when told.
    assert ms.sleeps == [5, 5, 10]  # type: ignore[attr-defined]
    polls = [r for r in ms.requests if r.url.path.endswith("/token")]
    assert parse_qs(polls[0].content.decode())["device_code"] == ["DEVICE-SECRET"]
    # The device code is spent and nothing holds a token.
    assert login._SIGN_INS[OWNER].device_code == ""
    assert "RT" not in json.dumps(done) and "AT" not in json.dumps(done)
    assert ms.notes == [(OWNER + "#" + box.id, "connected")]  # type: ignore[attr-defined]
    [(kind, audit)] = ms.audits  # type: ignore[attr-defined]
    assert kind == "delegation_mailboxes_changed" and audit["private"] is True and audit["private_to_person"] == 7
    assert "RT" not in json.dumps(audit)


def test_without_calendar_only_mail_is_asked_for_and_saved(ms: Microsoft) -> None:
    ms.polls = [ms.success("https://graph.microsoft.com/User.Read https://graph.microsoft.com/Mail.ReadWrite "
                           "https://graph.microsoft.com/Mail.Send")]
    _run(lambda: _start_and_finish(calendar=False))
    assert "Calendars" not in parse_qs(ms.requests[0].content.decode())["scope"][0]
    [box] = mb.accounts(OWNER)
    assert not box.calendar


@pytest.mark.parametrize(("answer", "state"), [
    ({"error": "authorization_declined"}, "declined"),
    ({"error": "expired_token"}, "expired"),
    ({"error": "invalid_grant", "error_codes": [65001], "error_description": "AADSTS65001: consent"}, "consent_needed"),
    ({"error": "invalid_grant", "error_description": "AADSTS90094: admin approval required"}, "consent_needed"),
    ({"error": "server_error"}, "failed"),
])
def test_a_sign_in_that_ends_without_a_mailbox_says_why(ms: Microsoft, answer: dict[str, Any], state: str) -> None:
    ms.polls = [answer]
    _started, done = _run(lambda: _start_and_finish())
    assert done["state"] == state and done["message"] == login.MESSAGES[state]
    assert mb.accounts(OWNER) == []


def test_a_code_that_runs_out_expires(ms: Microsoft, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    ms.code_body["expires_in"] = 60
    real_now = login._now
    monkeypatch.setattr(login, "_now", lambda: real_now() + timedelta(minutes=5))
    _started, done = _run(lambda: _start_and_finish(now=real_now()))
    assert done["state"] == "expired" and mb.accounts(OWNER) == []


def test_the_executives_own_mailbox_is_refused(ms: Microsoft) -> None:
    ms.address = "Exec@co.example"
    ms.polls = [ms.success()]
    _started, done = _run(lambda: _start_and_finish())
    assert done["state"] == "not_allowed" and mb.accounts(OWNER) == []


def test_a_reconnect_must_sign_in_to_the_same_mailbox(ms: Microsoft) -> None:
    mb.save_account(OWNER, address=ACME, refresh_token="old", client_id="app-id", tenant=TID, personal=False,
                    scopes=["Mail.Send"], label="Acme")
    other = mb.save_account(OWNER, address="olivia@beta.example", refresh_token="b", client_id="app-id",
                            tenant=TID, personal=False, scopes=[])
    ms.address = "olivia@beta.example"
    ms.polls = [ms.success()]
    _s, done = _run(lambda: _start_and_finish(account_id=email_key(ACME)))
    assert done["state"] == "wrong_account"
    assert json.loads(other.path.read_text())["microsoft"]["refresh_token"] == "b"
    # The right mailbox: its sign-in is replaced, its label kept.
    ms.address = ACME
    ms.polls = [ms.success()]
    _s, done = _run(lambda: _start_and_finish(account_id=email_key(ACME)))
    assert done["state"] == "connected"
    box = mb.find(OWNER, email_key(ACME))
    assert box is not None and box.label == "Acme"
    assert json.loads(box.path.read_text())["microsoft"]["refresh_token"] == "RT"


def test_reconnecting_a_mailbox_they_dont_have_is_refused(ms: Microsoft) -> None:
    with pytest.raises(login.SignInRefused) as err:
        _run(lambda: login.start(OWNER, account_id="0" * 16))
    assert err.value.code == "not_found" and ms.requests == []


def test_one_pending_sign_in_per_person(ms: Microsoft) -> None:
    async def body() -> None:
        await login.start(OWNER)
        with pytest.raises(login.SignInBusy):
            await login.start(OWNER)
        # Another person isn't held up.
        await login.start("dana@co.example")
        assert login.cancel(OWNER) and login.status(OWNER) == {"state": "none", "message": ""}
        await login.start(OWNER)  # free again
        login._reset()

    _run(body)


def test_two_starts_at_once_make_one_sign_in(ms: Microsoft, monkeypatch: pytest.MonkeyPatch) -> None:
    """Security review: the slot is taken before Microsoft is asked, so two
    clicks racing each other can't leave two sign-ins polling."""
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return ms(request)

    monkeypatch.setattr(login, "_transport", httpx.MockTransport(slow))

    async def body() -> list[Any]:
        found = await asyncio.gather(login.start(OWNER), login.start(OWNER), return_exceptions=True)
        login._reset()
        return list(found)

    found = _run(body)
    assert sum(isinstance(f, dict) for f in found) == 1
    assert sum(isinstance(f, login.SignInBusy) for f in found) == 1
    assert [r.url.path for r in ms.requests].count("/organizations/oauth2/v2.0/devicecode") == 1
    assert OWNER not in login._STARTING


def test_a_sign_in_cancelled_while_microsoft_answers_saves_nothing(ms: Microsoft, monkeypatch: pytest.MonkeyPatch) -> None:
    def cancelled_meanwhile(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.microsoft.com":
            login._SIGN_INS.pop(OWNER, None)
        return ms(request)

    monkeypatch.setattr(login, "_transport", httpx.MockTransport(cancelled_meanwhile))
    ms.polls = [ms.success()]
    _run(lambda: _start_and_finish())
    assert mb.accounts(OWNER) == [] and ms.notes == [] and ms.audits == []


def test_a_mailbox_removed_during_its_reconnect_is_not_brought_back(
    ms: Microsoft, monkeypatch: pytest.MonkeyPatch,
) -> None:
    box = mb.save_account(OWNER, address=ACME, refresh_token="old", client_id="app-id", tenant=TID,
                          personal=False, scopes=["Mail.Send"])

    def removed_meanwhile(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.microsoft.com":
            mb.remove(OWNER, box.id)
        return ms(request)

    monkeypatch.setattr(login, "_transport", httpx.MockTransport(removed_meanwhile))
    ms.polls = [ms.success()]
    _s, done = _run(lambda: _start_and_finish(account_id=box.id))
    assert done["state"] == "failed" and "removed" in done["message"]
    assert mb.accounts(OWNER) == [] and not box.path.exists()


def test_removing_a_mailbox_cancels_only_its_own_reconnect(ms: Microsoft) -> None:
    box = mb.save_account(OWNER, address=ACME, refresh_token="old", client_id="app-id", tenant=TID,
                          personal=False, scopes=["Mail.Send"])

    async def body() -> None:
        await login.start(OWNER, account_id=box.id)
        assert not login.cancel_reconnect(OWNER, "0" * 16)
        assert login.status(OWNER)["state"] == "pending"
        assert login.cancel_reconnect(OWNER, box.id)
        assert login.status(OWNER)["state"] == "none"
        await login.start(OWNER)  # a new mailbox being added isn't a reconnect of it
        assert not login.cancel_reconnect(OWNER, box.id)
        login._reset()

    _run(body)


def test_without_the_app_it_says_so(ms: Microsoft, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MS365_MCP_CLIENT_ID")
    with pytest.raises(login.SignInRefused) as err:
        _run(lambda: login.start(OWNER))
    assert err.value.code == "app_not_set_up" and ms.requests == []
    monkeypatch.setenv("MS365_MCP_CLIENT_ID", "app-id")
    ms.code_status, ms.code_body = 400, {"error": "unauthorized_client"}
    with pytest.raises(login.SignInRefused) as err:
        _run(lambda: login.start(OWNER))
    assert err.value.code == "app_not_set_up"


def test_a_strange_link_from_microsoft_is_not_passed_on(ms: Microsoft) -> None:
    ms.code_body["verification_uri"] = "https://evil.example/devicelogin"

    async def body() -> dict[str, Any]:
        started = await login.start(OWNER)
        login.cancel(OWNER)
        return started

    assert _run(body)["verification_uri"] == "https://microsoft.com/devicelogin"


def test_the_authority_setting_is_used_and_checked(ms: Microsoft, monkeypatch: pytest.MonkeyPatch) -> None:
    for value, expected in (("common", "common"), ("../../evil", "organizations"), (TID, TID)):
        monkeypatch.setenv("DELEGATION_MS_AUTHORITY", value)
        assert login._authority() == expected


def test_a_fresh_process_has_no_sign_in() -> None:
    login._reset()
    assert login.status(OWNER) == {"state": "none", "message": ""}


def test_token_tenant_reads_only_a_tenant_id() -> None:
    assert login.token_tenant(_id_token(TID)) == TID
    assert login.token_tenant(_id_token("../evil")) == ""
    assert login.token_tenant("garbage") == ""
