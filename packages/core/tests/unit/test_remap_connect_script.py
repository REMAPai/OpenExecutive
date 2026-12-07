"""REMAP: scripts/connect-own-outlook.py adds a mailbox instead of replacing
one, in the files delegation.mailboxes reads."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from openexecutive.delegation import gmail as gm
from openexecutive.delegation import mailboxes as mb
from openexecutive.delegation.gmail import email_key

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "connect-own-outlook.py"
OWNER = "olivia@co.example"
ACME = "olivia@acme.example"
TID = "11111111-2222-3333-4444-555555555555"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("connect_own_outlook_remap", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connect(directory: Path, mailbox: str, *, label: str = "", token: str = "r") -> Path:
    script = _script()
    payload = script.credential_payload(OWNER, token, "cid", TID, personal=False, mailbox=mailbox)
    payload["connected_at"] = "2026-12-07T10:00:00+00:00"
    path: Path = script.write_credential(directory, OWNER, payload, path=script.target_path(directory, OWNER, mailbox))
    if label:
        script.write_label(directory, OWNER, mailbox, label)
    return path


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "creds"
    monkeypatch.setattr(gm, "credentials_dir", lambda: path)
    return path


def test_the_first_mailbox_goes_in_the_upstream_file(folder: Path) -> None:
    path = _connect(folder, OWNER)
    assert path == mb.legacy_path(OWNER)
    [box] = mb.accounts(OWNER)
    assert box.legacy and box.default and box.connected_at == "2026-12-07T10:00:00+00:00"


def test_another_mailbox_is_added_beside_it_and_the_same_one_signs_in_again(folder: Path) -> None:
    first = _connect(folder, OWNER)
    added = _connect(folder, ACME, label="  Acme   Ltd ")
    assert added == mb.account_path(OWNER, ACME)
    assert first.exists()
    found = mb.accounts(OWNER)
    assert [(b.address, b.label, b.default) for b in found] == [(OWNER, "", True), (ACME, "Acme Ltd", False)]
    # Signing in to Acme again rewrites its own file, nothing else.
    again = _connect(folder, ACME, token="r2")
    assert again == added and len(mb.accounts(OWNER)) == 2
    assert json.loads(added.read_text())["microsoft"]["refresh_token"] == "r2"
    assert json.loads(first.read_text())["microsoft"]["refresh_token"] == "r"
    assert mb.accounts(OWNER)[1].label == "Acme Ltd"  # the label is kept
    assert not [p for p in folder.iterdir() if p.name.endswith(".tmp")]


def test_the_upstream_mailbox_signed_in_again_rewrites_the_upstream_file(folder: Path) -> None:
    first = _connect(folder, ACME)
    assert first == mb.legacy_path(OWNER)
    again = _connect(folder, ACME, token="r2")
    assert again == first and json.loads(first.read_text())["microsoft"]["refresh_token"] == "r2"


def test_a_gmail_file_for_the_same_address_is_replaced_as_upstream(folder: Path) -> None:
    folder.mkdir(parents=True)
    legacy = mb.legacy_path(OWNER)
    legacy.write_text(json.dumps({"version": 1, "email": OWNER, "authorized_user": {"refresh_token": "g"}}))
    assert _connect(folder, OWNER) == legacy
    assert json.loads(legacy.read_text())["provider"] == "microsoft"


def test_the_script_names_files_the_way_the_store_does(folder: Path) -> None:
    script = _script()
    assert script.email_key(" Olivia@Co.Example ") == email_key(OWNER)
    _connect(folder, OWNER)
    assert script.target_path(folder, OWNER, ACME) == mb.account_path(OWNER, ACME)
    assert script.target_path(folder, OWNER, OWNER) == mb.legacy_path(OWNER)
