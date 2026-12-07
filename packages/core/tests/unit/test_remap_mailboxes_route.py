"""REMAP: /delegation/mailboxes (api/routes/mailboxes.py): only the signed-in
person, on their own mailboxes, and never a token in a response."""
from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from openexecutive.api import caller as api_caller
from openexecutive.api.caller import Caller
from openexecutive.api.routes import delegation as route
from openexecutive.api.routes import mailboxes as mailboxes_route
from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation import ms_device_login
from openexecutive.delegation.gmail import email_key
from openexecutive.memory import episodic
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

OWNER_EMAIL = "olivia@co.example"
OWNER = {"x-caller-email": OWNER_EMAIL}
TEAMMATE = {"x-caller-email": "ben@co.example"}
ACME = "olivia@acme.example"
BETA = "olivia@beta.example"


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "episodic.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(people_store, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    for var in ("OE_LOCAL_LOGIN", "OE_PUBLIC_DEPLOYMENT", "CALLER_ASSERTION_PUBLIC_KEYS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(gm, "credentials_dir", lambda: tmp_path / "creds")
    people_store.upsert_person(full_name="Olivia Owner", is_principal=True, email=OWNER_EMAIL)
    people_store.upsert_person(full_name="Ben Teammate", email="ben@co.example")
    people_registry.invalidate()
    ms_device_login._reset()
    yield path
    ms_device_login._reset()
    people_registry.invalidate()


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda et, summary, **kw: events.append((et, kw)))
    return events


@pytest.fixture
def client(audit: list[Any], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def status(email: str | None, *, gmail: Any = None) -> str:
        return "connected"

    monkeypatch.setattr(route, "gmail_status", status)
    app = FastAPI()
    app.include_router(route.router)
    app.include_router(mailboxes_route.router)
    return TestClient(app)


@pytest.fixture
def signed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signed callers on: the header stands for a verified sign-in."""
    monkeypatch.setattr(api_caller, "signing_on", lambda: True)

    def who(request: Request) -> Caller:
        email = request.headers.get("x-caller-email", "")
        return Caller("user", email) if email else Caller("open", "")

    monkeypatch.setattr(api_caller, "caller", who)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def start(person: str, **kw: Any) -> dict[str, Any]:
        calls.append({"person": person, **kw})
        if len(calls) > 1 and kw.get("account_id") is None and calls[-2].get("account_id") is None:
            raise ms_device_login.SignInBusy(person)
        return {"state": "pending", "message": "Open the link", "user_code": "ABCD-EFGH",
                "verification_uri": "https://microsoft.com/devicelogin", "expires_at": "2026-12-07T12:15:00+00:00"}

    monkeypatch.setattr(ms_device_login, "start", start)
    return calls


def _two() -> tuple[mb.Mailbox, mb.Mailbox]:
    acme = mb.save_account(OWNER_EMAIL, address=ACME, refresh_token="SECRET-A", client_id="c", tenant="t-a",
                           personal=False, scopes=["Mail.Send", "Calendars.ReadWrite"], label="Acme",
                           now=datetime(2026, 12, 1, tzinfo=UTC))
    beta = mb.save_account(OWNER_EMAIL, address=BETA, refresh_token="SECRET-B", client_id="c", tenant="t-b",
                           personal=False, scopes=["Mail.Send"], now=datetime(2026, 12, 2, tzinfo=UTC))
    return acme, beta


def _no_secret(resp: Any) -> None:
    text = resp.text
    assert "SECRET" not in text and "refresh" not in text.lower() and "creds" not in text and "device_code" not in text


# ── who may ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/delegation/mailboxes/connect", {}),
    ("GET", "/delegation/mailboxes/connect", None),
    ("DELETE", "/delegation/mailboxes/connect", None),
    ("PUT", f"/delegation/mailboxes/{email_key(ACME)}/default", None),
    ("PUT", f"/delegation/mailboxes/{email_key(ACME)}/label", {"label": "x"}),
    ("DELETE", f"/delegation/mailboxes/{email_key(ACME)}", None),
])
def test_signed_out_is_refused(client: TestClient, method: str, path: str, body: Any) -> None:
    resp = client.request(method, path, json=body)
    assert resp.status_code == 403 and resp.json()["detail"]["code"] == "sign_in_required"


def test_without_signed_sign_ins_a_server_never_adds_a_mailbox_or_changes_the_default(
    client: TestClient, started: list[Any],
) -> None:
    acme, beta = _two()
    resp = client.post("/delegation/mailboxes/connect", json={"label": "Gamma"}, headers=OWNER)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "caller_signing_required"
    resp = client.put(f"/delegation/mailboxes/{beta.id}/default", headers=OWNER)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "caller_signing_required"
    resp = client.post("/delegation/mailboxes/connect", json={"account_id": acme.id}, headers=OWNER)
    assert resp.status_code == 409
    assert started == [] and mb.default_account(OWNER_EMAIL).id == acme.id  # type: ignore[union-attr]
    # Narrowing stays possible: status, rename, remove.
    assert client.get("/delegation/mailboxes/connect", headers=OWNER).json()["state"] == "none"
    assert client.put(f"/delegation/mailboxes/{beta.id}/label", json={"label": "Beta"}, headers=OWNER).status_code == 200
    assert client.delete(f"/delegation/mailboxes/{beta.id}", headers=OWNER).status_code == 200


def test_signed_in_someone_else_is_not_yours(
    client: TestClient, signed: None, started: list[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = people_store.find_principal_person().id  # type: ignore[union-attr]
    monkeypatch.setattr("openexecutive.api.routes.chat._resolve_caller_person_id", lambda request: owner_id)
    resp = client.post("/delegation/mailboxes/connect", json={}, headers=TEAMMATE)
    assert resp.status_code == 403 and resp.json()["detail"]["code"] == "not_yours"
    assert started == []


def test_a_teammate_cannot_touch_the_owners_mailboxes(client: TestClient, signed: None) -> None:
    acme, beta = _two()
    for method, path, body in (
        ("PUT", f"/delegation/mailboxes/{beta.id}/default", None),
        ("PUT", f"/delegation/mailboxes/{beta.id}/label", {"label": "Mine"}),
        ("DELETE", f"/delegation/mailboxes/{beta.id}", None),
    ):
        resp = client.request(method, path, json=body, headers=TEAMMATE)
        assert resp.status_code == 404 and resp.json()["detail"]["code"] == "not_found"
    assert len(mb.accounts(OWNER_EMAIL)) == 2 and beta.path.exists()


def test_a_bad_account_id_is_not_found(client: TestClient, signed: None) -> None:
    _two()
    for bad in ("..%2F..%2Fetc", "ZZZZ", "0" * 16):
        assert client.delete(f"/delegation/mailboxes/{bad}", headers=OWNER).status_code in (404, 405)


# ── what they do ─────────────────────────────────────────────────────────────


def test_add_starts_a_sign_in_and_shows_only_the_code(
    client: TestClient, signed: None, started: list[dict[str, Any]],
) -> None:
    resp = client.post("/delegation/mailboxes/connect", json={"label": "Gamma", "calendar": False}, headers=OWNER)
    assert resp.status_code == 202
    body = resp.json()
    assert body["state"] == "pending" and body["user_code"] == "ABCD-EFGH"
    assert body["verification_uri"] == "https://microsoft.com/devicelogin"
    assert started[0]["person"] == OWNER_EMAIL and started[0]["label"] == "Gamma" and started[0]["calendar"] is False
    assert isinstance(started[0]["person_id"], int)
    _no_secret(resp)
    again = client.post("/delegation/mailboxes/connect", json={}, headers=OWNER)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "sign_in_pending"


def test_reconnect_needs_a_mailbox_of_theirs(client: TestClient, signed: None, started: list[dict[str, Any]]) -> None:
    acme, _beta = _two()
    resp = client.post("/delegation/mailboxes/connect", json={"account_id": "0" * 16}, headers=OWNER)
    assert resp.status_code == 404 and started == []
    resp = client.post("/delegation/mailboxes/connect", json={"account_id": acme.id}, headers=OWNER)
    assert resp.status_code == 202 and started[0]["account_id"] == acme.id


def test_a_refused_start_says_why(client: TestClient, signed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def start(person: str, **kw: Any) -> dict[str, Any]:
        raise ms_device_login.SignInRefused("app_not_set_up", ms_device_login.APP_NOT_SET_UP)

    monkeypatch.setattr(ms_device_login, "start", start)
    resp = client.post("/delegation/mailboxes/connect", json={}, headers=OWNER)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "app_not_set_up"


def test_the_state_lists_each_mailbox_without_a_token(client: TestClient) -> None:
    acme, beta = _two()
    resp = client.get("/delegation", headers=OWNER)
    listed = resp.json()["mailboxes"]
    assert [(m["address"], m["label"], m["default"], m["calendar"], m["status"]) for m in listed] == [
        (ACME, "Acme", True, True, "ok"), (BETA, "", False, False, "ok"),
    ]
    assert listed[1]["tenant"] == "t-b" and listed[0]["id"] == acme.id
    _no_secret(resp)


def test_a_broken_mailbox_says_needs_reconnect(client: TestClient) -> None:
    from openexecutive.delegation import sign_in_notice

    _acme, beta = _two()
    sign_in_notice._claim(f"{OWNER_EMAIL}#{beta.id}", datetime(2026, 12, 7, tzinfo=UTC), None)
    listed = client.get("/delegation", headers=OWNER).json()["mailboxes"]
    assert [m["status"] for m in listed] == ["ok", "needs_reconnect"]


def test_make_default_rename_and_remove(
    client: TestClient, signed: None, audit: list[tuple[str, dict[str, Any]]],
) -> None:
    acme, beta = _two()
    body = client.put(f"/delegation/mailboxes/{beta.id}/default", headers=OWNER).json()
    assert body["mailboxes"][0]["address"] == BETA and body["mailboxes"][0]["default"] is True
    body = client.put(f"/delegation/mailboxes/{beta.id}/label", json={"label": " Beta‮ Co "}, headers=OWNER).json()
    assert body["mailboxes"][0]["label"] == "Beta Co"
    long = client.put(f"/delegation/mailboxes/{beta.id}/label", json={"label": "x" * 201}, headers=OWNER)
    assert long.status_code == 422
    resp = client.delete(f"/delegation/mailboxes/{beta.id}", headers=OWNER)
    assert resp.status_code == 200 and not beta.path.exists()
    assert [m["address"] for m in resp.json()["mailboxes"]] == [ACME] and resp.json()["mailboxes"][0]["default"]
    assert [d["details"]["action"] for kind, d in audit if kind == "delegation_mailboxes_changed"] == [
        "default", "rename", "remove",
    ]
    assert all(d["private"] for _kind, d in audit)
    assert "SECRET" not in json.dumps([d for _k, d in audit])


def test_cancel_drops_the_pending_sign_in(client: TestClient, signed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled: list[str] = []
    monkeypatch.setattr(ms_device_login, "cancel", lambda person: cancelled.append(person) or True)
    assert client.delete("/delegation/mailboxes/connect", headers=OWNER).json()["state"] == "none"
    assert cancelled == [OWNER_EMAIL]


def test_removing_a_mailbox_cancels_its_pending_reconnect(
    client: TestClient, signed: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    acme, beta = _two()
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(ms_device_login, "cancel_reconnect", lambda person, account: dropped.append((person, account)) or True)
    assert client.delete(f"/delegation/mailboxes/{beta.id}", headers=OWNER).status_code == 200
    assert dropped == [(OWNER_EMAIL, beta.id)]


def test_none_of_it_is_a_model_tool() -> None:
    from pathlib import Path as _P

    root = _P(__file__).resolve().parents[2] / "openexecutive" / "orchestrator"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "ms_device_login" not in text and "mailboxes/connect" not in text, path
        assert "save_account" not in text and "set_default(" not in text, path
