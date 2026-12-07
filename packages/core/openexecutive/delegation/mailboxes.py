"""REMAP: several own mailboxes per person for Act as me, one of them the default.

Upstream Act as me holds one credential file per person
(``<email_key(person)>.json`` in ``DELEGATION_GOOGLE_CREDENTIALS_DIR``), and
everything finds "the" mailbox through ``gmail.credential_path``. This module
lets a person hold more, each a Microsoft 365 mailbox of their own, in any
tenant, with one of them the default. Nothing else on disk changes:

* ``<pk>.json`` — the **legacy** file, exactly as before (Gmail or Outlook).
  It is listed as an account and, unless another is chosen, is the default.
* ``<pk>.<ak>.json`` — one more account each, in the same format as an
  Outlook legacy file, with ``mailbox`` always set and ``connected_at``
  (``ak`` = ``email_key(mailbox address)``, so no address is in a file name).
* ``<pk>.mailboxes.json`` — no secrets: which account is the default, and
  the labels the person gave them.

**Which mailbox a call uses.** A scope (:func:`using`, a ContextVar set and
reset around a block) names one account of one person. Inside it,
``gmail.credential_path`` gives that account's file and ``gmail.gmail_for``
a client pinned to it, so every existing step (status check, send gates,
"is this my message") works on that mailbox alone. The inbox watcher scans
each account in its own scope, and a card, draft or invite records the
account it came from (``"mailbox"``) and is acted on in that account's scope
(:func:`for_record`), so a reply always goes out from the mailbox the email
reached. With no scope, a person with one mailbox gets exactly the upstream
client, and a person with several gets a :class:`MultiMailbox`: its reads
cover every mailbox, and anything by id goes to the one mailbox that holds
that id, so a draft can only ever be sent from the mailbox it lives in.

Tokens never leave the credential files and the clients: nothing here
returns one, and :class:`Mailbox` holds none.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from openexecutive.delegation import gmail as _gmail
from openexecutive.delegation.gmail import (
    CALENDAR_READ_SCOPES,
    CALENDAR_WRITE_SCOPES,
    CalendarNotGranted,
    GmailAuthError,
    GmailError,
    GmailNotConfigured,
    GmailNotFound,
    email_key,
    normalize_email,
)
from openexecutive.utils import db

logger = logging.getLogger(__name__)

T = TypeVar("T")
C = TypeVar("C")

PREFS_NAME = "mailboxes"
PREFS_VERSION = 1
LABEL_MAX = 40
WATCH_TABLE = "delegation_mailbox_watch"
_ID_RE = re.compile(r"[0-9a-f]{16}")
# Control characters and the invisible ones that can reorder or hide text: a
# label is shown to the model beside the mail, so it is kept to plain words.
_HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁠-⁩﻿]")
_MS_CALENDAR_READ = frozenset({"calendars.read", "calendars.readwrite"})
_MS_CALENDAR_WRITE = "calendars.readwrite"


@dataclass(frozen=True)
class Mailbox:
    """One connected mailbox of a person's (no token: only what it is)."""

    id: str
    address: str
    provider: str
    path: Path = field(repr=False, compare=False)
    tenant: str = ""
    label: str = ""
    calendar: bool = False
    calendar_write: bool = False
    connected_at: str = ""
    default: bool = False
    legacy: bool = False

    @property
    def name(self) -> str:
        """How the person and the model see it: its label, else its address."""
        return self.label or self.address


def valid_account_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def clean_label(value: object) -> str:
    text = _HIDDEN.sub(" ", str(value or ""))
    return " ".join(text.split())[:LABEL_MAX].strip()


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def _directory(directory: Path | None) -> Path:
    # Looked up on the module each time, so a test's patch of it holds here too.
    return Path(directory) if directory is not None else _gmail.credentials_dir()


def legacy_path(person: str, *, directory: Path | None = None) -> Path:
    """The upstream single file (never through ``credential_path``, which
    this module steers)."""
    return _directory(directory) / f"{email_key(person)}.json"


def account_path(person: str, address: str, *, directory: Path | None = None) -> Path:
    return _directory(directory) / f"{email_key(person)}.{email_key(address)}.json"


def prefs_path(person: str, *, directory: Path | None = None) -> Path:
    return _directory(directory) / f"{email_key(person)}.{PREFS_NAME}.json"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_private(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` to ``path`` atomically, owner-only (0700 directory,
    0600 file): a fresh, unpredictable temp name created exclusively, then
    renamed over the target, as ``outlook._store_rotated`` does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        logger.debug("mailboxes: couldn't tighten %s", path.parent.name)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _scopes(data: dict[str, Any]) -> list[str]:
    raw = data.get("scopes")
    return [s.strip() for s in raw if isinstance(s, str) and s.strip()] if isinstance(raw, list) else []


def _mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
    except OSError:
        return ""


def _from_file(path: Path, person: str, *, legacy: bool) -> Mailbox | None:
    data = _read(path)
    if data is None or normalize_email(str(data.get("email") or "")) != person:
        return None
    provider = "microsoft" if data.get("provider") == "microsoft" else "google"
    address = normalize_email(str(data.get("mailbox") or "")) or person
    scopes = _scopes(data)
    if provider == "microsoft":
        ms = data.get("microsoft")
        tenant = str(ms.get("tenant") or "").strip().lower() if isinstance(ms, dict) else ""
        granted = {s.lower() for s in scopes}
        calendar, write = bool(_MS_CALENDAR_READ & granted), _MS_CALENDAR_WRITE in granted
    else:
        tenant = ""
        calendar, write = bool(CALENDAR_READ_SCOPES & set(scopes)), bool(CALENDAR_WRITE_SCOPES & set(scopes))
    return Mailbox(
        id=email_key(address),
        address=address,
        provider=provider,
        path=path,
        tenant=tenant,
        calendar=calendar,
        calendar_write=write,
        connected_at=str(data.get("connected_at") or "") or _mtime(path),
        legacy=legacy,
    )


def _files(person: str, directory: Path | None) -> list[tuple[Path, bool]]:
    folder = _directory(directory)
    key = email_key(person)
    out: list[tuple[Path, bool]] = []
    legacy = folder / f"{key}.json"
    if legacy.is_file():
        out.append((legacy, True))
    try:
        extra = sorted(folder.glob(f"{key}.*.json"))
    except OSError:
        extra = []
    for path in extra:
        if valid_account_id(path.name[len(key) + 1:-len(".json")]) and path.is_file():
            out.append((path, False))
    return out


def read_prefs(person: str, *, directory: Path | None = None) -> tuple[str, dict[str, str]]:
    """``(default account id or "", {account id: label})``."""
    data = _read(prefs_path(person, directory=directory)) or {}
    default = data.get("default")
    labels_raw = data.get("labels")
    labels = {
        k: clean_label(v) for k, v in (labels_raw.items() if isinstance(labels_raw, dict) else ())
        if valid_account_id(k) and clean_label(v)
    }
    return (str(default) if valid_account_id(default) else ""), labels


def _write_prefs(person: str, default: str, labels: dict[str, str], directory: Path | None) -> None:
    write_private(
        prefs_path(person, directory=directory),
        {"version": PREFS_VERSION, "default": default, "labels": dict(sorted(labels.items()))},
    )


def accounts(person: str, *, directory: Path | None = None) -> list[Mailbox]:
    """Every mailbox ``person`` connected, the default first, then by when
    each was connected. Never raises; an unreadable file is left out."""
    person = normalize_email(person)
    if not person:
        return []
    found: dict[str, Mailbox] = {}
    try:
        for path, legacy in _files(person, directory):
            box = _from_file(path, person, legacy=legacy)
            if box is not None and box.id not in found:
                found[box.id] = box
        if not found:
            return []
        chosen, labels = read_prefs(person, directory=directory)
    except Exception:
        logger.warning("mailboxes: couldn't list the mailboxes", exc_info=True)
        return []
    if chosen not in found:
        legacy_ids = [b.id for b in found.values() if b.legacy]
        chosen = legacy_ids[0] if legacy_ids else min(found.values(), key=lambda b: (b.connected_at, b.id)).id
    out = [replace(b, label=labels.get(b.id, ""), default=b.id == chosen) for b in found.values()]
    return sorted(out, key=lambda b: (not b.default, not b.legacy, b.connected_at, b.id))


def default_account(person: str, *, directory: Path | None = None) -> Mailbox | None:
    found = accounts(person, directory=directory)
    return found[0] if found else None


def find(person: str, account_id: str, *, directory: Path | None = None) -> Mailbox | None:
    return next((b for b in accounts(person, directory=directory) if b.id == account_id), None)


def upstream_only(found: list[Mailbox]) -> bool:
    """No mailbox, or only the legacy file: everything behaves as upstream."""
    return not found or (len(found) == 1 and found[0].legacy)


def save_account(
    person: str, *, address: str, refresh_token: str, client_id: str, tenant: str, personal: bool,
    scopes: list[str], label: str = "", now: datetime | None = None, directory: Path | None = None,
) -> Mailbox:
    """Save a Microsoft mailbox ``person`` signed in to. The same address
    again replaces its sign-in (a reconnect: label and default kept, the
    legacy file rewritten in place when it is that mailbox's). The first
    mailbox a person connects is their default."""
    person, address = normalize_email(person), normalize_email(address)
    if "@" not in person or "@" not in address:
        raise ValueError("an address is missing")
    before = accounts(person, directory=directory)
    same = next((b for b in before if b.id == email_key(address)), None)
    target = same.path if same is not None else account_path(person, address, directory=directory)
    if same is not None and same.provider != "microsoft":
        # A Gmail legacy file for the same address: the new sign-in is kept
        # beside it, never written over it.
        target = account_path(person, address, directory=directory)
    payload: dict[str, Any] = {
        "version": 1,
        "provider": "microsoft",
        "email": person,
        "mailbox": address,
        "account": "personal" if personal else "work",
        "scopes": list(scopes),
        "connected_at": (now or datetime.now(UTC)).isoformat(),
        "microsoft": {"refresh_token": refresh_token, "client_id": client_id, "tenant": tenant},
    }
    write_private(target, payload)
    default, labels = read_prefs(person, directory=directory)
    account = email_key(address)
    if label:
        labels[account] = clean_label(label)
    if not default:
        default = next((b.id for b in before if b.default), account)
    _write_prefs(person, default, labels, directory)
    saved = find(person, account, directory=directory)
    if saved is None:  # pragma: no cover - just written
        raise OSError("the saved mailbox couldn't be read back")
    return saved


def set_default(person: str, account_id: str, *, directory: Path | None = None) -> Mailbox:
    box = find(person, account_id, directory=directory)
    if box is None:
        raise KeyError(account_id)
    _default, labels = read_prefs(person, directory=directory)
    _write_prefs(normalize_email(person), box.id, labels, directory)
    return replace(box, default=True)


def set_label(person: str, account_id: str, label: str, *, directory: Path | None = None) -> Mailbox:
    box = find(person, account_id, directory=directory)
    if box is None:
        raise KeyError(account_id)
    default, labels = read_prefs(person, directory=directory)
    cleaned = clean_label(label)
    if cleaned:
        labels[box.id] = cleaned
    else:
        labels.pop(box.id, None)
    _write_prefs(normalize_email(person), default or next(
        (b.id for b in accounts(person, directory=directory) if b.default), box.id,
    ), labels, directory)
    return replace(box, label=cleaned)


def remove(person: str, account_id: str, *, directory: Path | None = None) -> Mailbox:
    """Forget one mailbox: its file goes (the sign-in with it), and when it
    was the default the next one connected becomes the default."""
    box = find(person, account_id, directory=directory)
    if box is None:
        raise KeyError(account_id)
    _forget_access_token(person, box)
    box.path.unlink(missing_ok=True)
    default, labels = read_prefs(person, directory=directory)
    labels.pop(box.id, None)
    rest = [b for b in accounts(person, directory=directory) if b.id != box.id]
    if box.default or default not in {b.id for b in rest}:
        legacy = [b.id for b in rest if b.legacy]
        default = legacy[0] if legacy else (min(rest, key=lambda b: (b.connected_at, b.id)).id if rest else "")
    if rest or labels:
        _write_prefs(normalize_email(person), default, labels, directory)
    else:
        prefs_path(person, directory=directory).unlink(missing_ok=True)
    return box


def _forget_access_token(person: str, box: Mailbox) -> None:
    """Drop the access token this process cached for ``box``, so a removed
    mailbox can't be read with it until it would have run out."""
    if box.provider != "microsoft":
        return
    try:
        from openexecutive.delegation import outlook

        cred = outlook.load_credential(person, path=box.path)
        if cred is not None:
            outlook._TOKENS.pop(outlook._token_key(cred), None)
    except Exception:
        logger.warning("mailboxes: couldn't drop a removed mailbox's access token", exc_info=True)


# --------------------------------------------------------------------------- #
# Scope
# --------------------------------------------------------------------------- #


_SCOPE: ContextVar[tuple[str, str] | None] = ContextVar("remap_mailbox_scope", default=None)
# Set while the person named the one mailbox (a chat tool's ``account``):
# their calendar reads stay in it too (``widen_calendar``).
_NAMED: ContextVar[bool] = ContextVar("remap_mailbox_named", default=False)


@contextmanager
def using(person: str, account_id: str, *, named: bool = False) -> Iterator[None]:
    """Every mailbox step of ``person``'s inside this block uses the one
    account ``account_id`` (an unknown one: none, so every step refuses).
    ``named``: the person asked for this mailbox by name."""
    if not valid_account_id(account_id):
        raise ValueError("not an account id")
    token = _SCOPE.set((normalize_email(person), account_id))
    named_token = _NAMED.set(named)
    try:
        yield
    finally:
        _NAMED.reset(named_token)
        _SCOPE.reset(token)


def scoped_id(person: str) -> str | None:
    scope = _SCOPE.get()
    return scope[1] if scope is not None and scope[0] == normalize_email(person) else None


def current_account(person: str) -> str | None:
    """The mailbox a record ``person``'s made now belongs to: the scoped one,
    else their only mailbox when it isn't the upstream file. None when the
    upstream behaviour already picks it (no mailbox, or only the upstream
    file), or when nothing says which of several it is."""
    account = scoped_id(person)
    if account:
        return account
    found = accounts(person)
    return found[0].id if len(found) == 1 and not found[0].legacy else None


def _unstamped_id(person: str) -> str | None:
    """Where a record with no stamp came from: the legacy file's mailbox
    while there is one (records made before the upgrade), else the mailbox
    connected first (the only one there was when it was made). Never the
    default, which the person can change."""
    found = accounts(person)
    legacy = [b.id for b in found if b.legacy]
    if legacy:
        return legacy[0]
    return min(found, key=lambda b: (b.connected_at, b.id)).id if found else None


def record_id(person: str, record: Any) -> str | None:
    """The account a card, draft row or invite belongs to, or None when
    the upstream behaviour already picks it (no mailbox, or only one)."""
    value = record.get("mailbox") if isinstance(record, dict) else getattr(record, "mailbox", None)
    if valid_account_id(value):
        return str(value)
    if len(accounts(person)) < 2:
        return None
    return _unstamped_id(person)


def for_record(person: str, record: Any) -> AbstractContextManager[None]:
    """The scope a step on ``record`` runs in: the mailbox it came from."""
    account = record_id(person, record)
    return using(person, account) if account else nullcontext()


def stamp(person: str) -> dict[str, str]:
    """``{"mailbox": id}`` for a record made now (see ``current_account``),
    else nothing (upstream records stay as they were)."""
    account = current_account(person)
    return {"mailbox": account} if account else {}


def only_in_scope(items: list[T], payload_of: Callable[[T], dict[str, Any]]) -> list[T]:
    """``items`` (cards) that belong to the scoped mailbox; all of them
    outside a scope. A card with no ``mailbox`` came from the legacy one."""
    scope = _SCOPE.get()
    if scope is None:
        return items
    person, account = scope
    fallback: list[str | None] = []

    def unstamped() -> str | None:
        if not fallback:
            fallback.append(_unstamped_id(person))
        return fallback[0]

    out: list[T] = []
    for item in items:
        value = payload_of(item).get("mailbox")
        owner = value if valid_account_id(value) else unstamped()
        if owner == account:
            out.append(item)
    return out


# --------------------------------------------------------------------------- #
# Acting on a record: in the scope of the mailbox it came from
# --------------------------------------------------------------------------- #

DRAFTS_TABLE = "delegation_draft_mailboxes"
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def _person_email(person_id: object) -> str:
    if not isinstance(person_id, int):
        return ""
    try:
        from openexecutive.people.store import get_person

        person = get_person(person_id)
    except Exception:
        logger.warning("mailboxes: couldn't read the person", exc_info=True)
        return ""
    return normalize_email(getattr(person, "email", "") or "") if person is not None else ""


def _card_payload(card: Any) -> dict[str, Any]:
    try:
        payload = json.loads(getattr(card, "proposed_payload_json", "") or "")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def for_card(card: Any) -> AbstractContextManager[None]:
    """The scope a step on a reply or invite card runs in."""
    payload = _card_payload(card)
    email = _person_email(payload.get("person_id")) or _person_email(getattr(card, "approver_person_id", None))
    return for_record(email, payload) if email else nullcontext()


def card_scoped(fn: F) -> F:
    """REMAP decorator: ``fn(card, ...)`` runs in the scope of the mailbox
    the card's mail reached, so it is read, edited, answered and sent there."""
    @functools.wraps(fn)
    async def wrapper(card: Any, *args: Any, **kwargs: Any) -> Any:
        with for_card(card):
            return await fn(card, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def card_id_scoped(fn: F) -> F:
    """REMAP decorator: ``fn(person, card_id, ...)`` in the card's scope."""
    @functools.wraps(fn)
    async def wrapper(person: Any, card_id: int, *args: Any, **kwargs: Any) -> Any:
        from openexecutive.memory.decision_ledger import get_decision_instance

        try:
            card = get_decision_instance(card_id)
        except Exception:
            card = None
        with for_card(card) if card is not None else nullcontext():
            return await fn(person, card_id, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def label_cards(email: str, cards: list[C], instances: list[Any]) -> list[C]:
    """Reply or invite cards (``replies.cards``, ``invites.cards``) with the
    mailbox each came to: ``account_label`` / ``account_address``, and its
    "open in Outlook" link and mailbox name from that mailbox. As they were
    with one mailbox or none."""
    from openexecutive.delegation.gmail import mailbox_link

    person = normalize_email(email)
    found = accounts(person) if person else []
    if len(found) < 2:
        return cards
    by_id = {getattr(i, "id", None): i for i in instances}
    out: list[C] = []
    for card in cards:
        instance = by_id.get(getattr(card, "decision_id", None))
        account = record_id(person, _card_payload(instance)) if instance is not None else None
        box = next((b for b in found if b.id == account), None)
        if box is None:
            out.append(card)
            continue
        changes: dict[str, Any] = {"account_label": box.label, "account_address": box.address}
        if getattr(card, "gmail_link", ""):
            with using(person, box.id):
                changes["gmail_link"] = mailbox_link(
                    person, thread_id=getattr(card, "thread_id", "") or None,
                    draft_id=getattr(card, "draft_id", "") or None,
                )
        if getattr(card, "mailbox", None) in ("Outlook", "Gmail"):
            changes["mailbox"] = "Outlook" if box.provider == "microsoft" else "Gmail"
        out.append(replace(card, **changes))  # type: ignore[type-var]
    return out


def _drafts_db(db_path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db.company_path(db_path)))
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {DRAFTS_TABLE} (row_id INTEGER PRIMARY KEY, mailbox TEXT NOT NULL)"  # noqa: S608
    )
    return conn


def note_draft(row_id: int, person_id: int, *, db_path: Path | None = None) -> None:
    """Record which mailbox ``person_id``'s chat draft row
    (``delegation_drafts``) was saved in (see ``current_account``).
    Nothing when upstream picks it (upstream rows stay as they were)."""
    if not row_id:
        return
    email = _person_email(person_id)
    account = current_account(email) if email else None
    if account is None:
        return
    conn = _drafts_db(db_path)
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO {DRAFTS_TABLE} (row_id, mailbox) VALUES (?, ?)",  # noqa: S608
            (int(row_id), account),
        )
        conn.commit()
    finally:
        conn.close()


def draft_mailbox(row_id: int, *, db_path: Path | None = None) -> str | None:
    """The mailbox a chat draft row was saved in, or None. Never raises."""
    try:
        conn = _drafts_db(db_path)
        try:
            row = conn.execute(f"SELECT mailbox FROM {DRAFTS_TABLE} WHERE row_id = ?", (int(row_id),)).fetchone()  # noqa: S608
        finally:
            conn.close()
    except Exception:
        logger.warning("mailboxes: couldn't read a draft's mailbox", exc_info=True)
        return None
    return str(row[0]) if row and valid_account_id(row[0]) else None


def row_scoped(fn: F) -> F:
    """REMAP decorator: ``fn(person, row_id, ...)`` (a chat draft) in the
    scope of the mailbox the draft was saved in."""
    @functools.wraps(fn)
    async def wrapper(person: Any, row_id: int, *args: Any, **kwargs: Any) -> Any:
        email = normalize_email(getattr(person, "email", "") or "")
        account = draft_mailbox(row_id) if email and isinstance(row_id, int) else None
        scope = using(email, account) if account else for_record(email, {}) if email else nullcontext()
        with scope:
            return await fn(person, row_id, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def thread_scoped(fn: F) -> F:
    """REMAP decorator: ``fn(person, thread_id, ...)`` in the scope of the
    mailbox that holds the thread, when they have several (found by reading
    it; a thread in none of them is left to ``fn`` to report)."""
    @functools.wraps(fn)
    async def wrapper(person: Any, thread_id: str, *args: Any, **kwargs: Any) -> Any:
        email = normalize_email(getattr(person, "email", "") or "")
        found = accounts(email) if email and kwargs.get("gmail") is None and scoped_id(email) is None else []
        if len(found) < 2:
            return await fn(person, thread_id, *args, **kwargs)
        try:
            box, _thread = await MultiMailbox(email, found)._route(
                thread_id, lambda c: c.get_thread(thread_id),
            )
        except GmailNotFound:
            return await fn(person, thread_id, *args, **kwargs)
        with using(email, box.id):
            return await fn(person, thread_id, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Hooks for gmail.py
# --------------------------------------------------------------------------- #


def path_for(email: str, directory: Path | None = None) -> Path | None:
    """``gmail.credential_path``'s answer: the scoped account's file, else
    the default's; None leaves the upstream path."""
    person = normalize_email(email)
    if not person:
        return None
    found = accounts(person, directory=directory)
    account = scoped_id(person)
    if account is not None:
        box = next((b for b in found if b.id == account), None)
        return box.path if box is not None else _directory(directory) / f"{email_key(person)}.{account}.json"
    if upstream_only(found):
        return None
    return found[0].path


def _single(person: str, box: Mailbox) -> Any:
    from openexecutive.delegation.gmail import DelegateGmail
    from openexecutive.delegation.outlook import DelegateOutlook

    if box.provider == "microsoft":
        return DelegateOutlook(person, path=box.path)
    return DelegateGmail(person)  # Gmail is only ever the legacy file


def client_for(email: str) -> Any | None:
    """``gmail.gmail_for``'s answer, or None for the upstream client."""
    from openexecutive.delegation.outlook import DelegateOutlook

    person = normalize_email(email)
    if not person:
        return None
    found = accounts(person)
    account = scoped_id(person)
    if account is not None:
        box = next((b for b in found if b.id == account), None)
        if box is None:  # gone: a client that finds no sign-in
            return DelegateOutlook(person, path=_directory(None) / f"{email_key(person)}.{account}.json")
        return _single(person, box)
    if upstream_only(found):
        return None
    if len(found) == 1:
        return _single(person, found[0])
    return MultiMailbox(person, found)


def default_client(email: str) -> Any | None:
    """A client pinned to ``email``'s default mailbox when they have several
    (a new email nobody pointed elsewhere), else None for ``gmail_for``'s."""
    found = accounts(email)
    return _single(normalize_email(email), found[0]) if len(found) > 1 else None


def account_of(email: str, client: Any = None) -> Mailbox | None:
    """The account ``client`` (or, with none, the current call) uses."""
    person = normalize_email(email)
    if isinstance(client, MultiMailbox):
        return client.default_account
    pinned = getattr(client, "account_path", None) if client is not None else None
    found = accounts(person)
    if isinstance(pinned, Path):
        return next((b for b in found if b.path == pinned), None)
    account = scoped_id(person)
    if account is not None:
        return next((b for b in found if b.id == account), None)
    return found[0] if found else None


def is_multi(email: str, client: Any = None) -> bool:
    """Whether a status check of ``email`` covers several mailboxes at once."""
    if isinstance(client, MultiMailbox):
        return True
    if client is not None or scoped_id(email) is not None:
        return False
    return len(accounts(email)) > 1


def notice_key(email: str, client: Any = None) -> str:
    """The key a mailbox's status is kept under (the status memo, and
    ``sign_in_notice``): the person's address for the legacy mailbox, as
    upstream, ``person#account`` for every other one."""
    person = normalize_email(email)
    if is_multi(person, client):
        return f"{person}#all"
    box = account_of(person, client)
    if box is None or box.legacy:
        return person
    return f"{person}#{box.id}"


def split_key(key: str) -> tuple[str, str | None]:
    person, _sep, account = key.partition("#")
    return person, (account if valid_account_id(account) else None)


def expected_address(email: str, client: Any = None) -> str | None:
    box = account_of(email, client)
    return box.address if box is not None else None


def widen_calendar(mailbox: Any, *, strict: bool = False) -> Any:
    """The calendar reads for ``mailbox``'s owner: every connected calendar
    of theirs when they have several mailboxes, else ``mailbox`` itself (or
    when they named this one, unless ``strict``: a clash check)."""
    from openexecutive.delegation.gmail import DelegateGmail
    from openexecutive.delegation.outlook import DelegateOutlook

    if isinstance(mailbox, MultiMailbox):
        return mailbox if mailbox.strict == strict else MultiMailbox(mailbox.email, mailbox.accounts, strict=strict)
    if not isinstance(mailbox, (DelegateGmail, DelegateOutlook)):
        return mailbox  # a test's own client
    if _NAMED.get() and not strict:
        return mailbox  # "my Acme calendar": that one only (a clash check still reads them all)
    found = accounts(mailbox.email)
    return MultiMailbox(mailbox.email, found, strict=strict) if len(found) > 1 else mailbox


def resolve(email: str, wanted: str) -> Mailbox | str:
    """The mailbox ``wanted`` names (its address, label or id), the default
    when it names none, or why there is none (for the model)."""
    found = accounts(email)
    if not found:
        return "Their mailbox isn't connected."
    text = " ".join(str(wanted or "").split()).lower()
    if not text:
        return found[0]
    for box in found:
        if text in (box.address, box.id) or (box.label and box.label.lower() == text):
            return box
    names = "; ".join(f"{b.label} ({b.address})" if b.label else b.address for b in found)
    return f"None of their mailboxes is called {clean_label(wanted)!r}. Their mailboxes: {names}."


def describe(email: str) -> list[dict[str, Any]]:
    """Their mailboxes as the model may see them (no ids, no tokens)."""
    return [
        {"address": b.address, **({"label": b.label} if b.label else {}), "default": b.default}
        for b in accounts(email)
    ]


def setup_line(email: str) -> str:
    """Settings → Setup status, with several mailboxes: each one, and which
    need reconnecting ("" with one mailbox or none, as upstream)."""
    from openexecutive.delegation import sign_in_notice

    person = normalize_email(email)
    found = accounts(person)
    if len(found) < 2:
        return ""
    names = []
    for box in found:
        key = person if box.legacy else f"{person}#{box.id}"
        broken = sign_in_notice.broken_since(key) is not None
        names.append(f"{box.name}{' (default)' if box.default else ''}{' (needs reconnecting)' if broken else ''}")
    return f"{len(found)} mailboxes: " + ", ".join(names) + "."


def _moment(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def principal_busy(start: str, end: str, *, timeout: float = 10.0) -> bool | None:
    """Whether anything on the principal's own connected calendars overlaps
    ``start``–``end``: an advisory check when a meeting is booked
    (``api/routes/decisions._book``). None when it can't tell: no principal,
    Read my calendar off, nothing connected, or a read failed."""
    from openexecutive.delegation import calendar
    from openexecutive.delegation.gmail import gmail_for
    from openexecutive.people.store import find_principal_person

    person = find_principal_person()
    email = normalize_email(getattr(person, "email", "") or "") if person is not None else ""
    if not email or person is None or not calendar.enabled(person.id) or not accounts(email):
        return None
    first, last = _moment(start), _moment(end)
    if first is None or last is None or last <= first:
        return None
    try:
        events = await asyncio.wait_for(calendar.events_for(gmail_for(email), first, last), timeout=timeout)
    except Exception:
        logger.info("mailboxes: couldn't read the principal's calendars for a booking", exc_info=True)
        return None
    for event in events:
        s, e = _moment(getattr(event, "start", "")), _moment(getattr(event, "end", ""))
        if getattr(event, "all_day", False) or getattr(event, "response", "") == "declined" or s is None or e is None:
            continue
        if s < last and e > first:
            return True
    return False


# --------------------------------------------------------------------------- #
# Several mailboxes read as one
# --------------------------------------------------------------------------- #


def _not_here(exc: GmailError) -> bool:
    """Whether a by-id step failed only because this mailbox has no such id."""
    if isinstance(exc, GmailNotFound):
        return True
    if type(exc) is not GmailError or getattr(exc, "maybe_done", False):
        return False
    text = str(exc)
    return text.startswith("invalid") or "returned 400" in text or "returned 404" in text


def _when(value: Any, *names: str) -> str:
    for name in names:
        found = str(getattr(value, name, "") or "")
        if found:
            return found
    return ""


def _tag(item: T, box: Mailbox) -> T:
    try:
        return replace(item, account=box.name)  # type: ignore[type-var]
    except (TypeError, ValueError):
        return item


class MultiMailbox:
    """All of one person's mailboxes behind the client methods
    (``DelegateOutlook`` / ``DelegateGmail``). Reads that list cover every
    mailbox, each item tagged with its ``account``; anything by id goes to the
    mailbox that holds it; a new email goes to the default (or ``target``).
    Every call to one mailbox runs in that mailbox's scope."""

    def __init__(
        self, person: str, found: list[Mailbox], *, target: Mailbox | None = None, strict: bool = False,
    ) -> None:
        self.email = normalize_email(person)
        self.accounts = list(found)
        self.default_account = next((b for b in found if b.default), found[0])
        self.target = target
        self.strict = strict
        self._clients = {b.id: _single(self.email, b) for b in found}
        self._owner: dict[str, str] = {}
        self._live: set[str] | None = None

    # -- what callers read off a client -------------------------------------
    @property
    def provider(self) -> str:
        return self.default_account.provider

    @property
    def mailbox(self) -> str:
        return self.default_account.address

    @property
    def personal(self) -> bool:
        return bool(getattr(self._clients[self.default_account.id], "personal", False))

    def valid_id(self, value: object) -> bool:
        return any(c.valid_id(value) for c in self._clients.values())

    def box(self, account_id: str) -> Mailbox | None:
        return next((b for b in self.accounts if b.id == account_id), None)

    def owner(self, ident: str) -> Mailbox | None:
        """The mailbox an id was last seen in (by a list or a read)."""
        account = self._owner.get(ident)
        return self.box(account) if account else None

    # -- plumbing -----------------------------------------------------------
    async def _on(self, box: Mailbox, call: Callable[[Any], Awaitable[T]]) -> T:
        with using(self.email, box.id):
            return await call(self._clients[box.id])

    def _reading(self) -> list[Mailbox]:
        live = self._live
        return [b for b in self.accounts if live is None or b.id in live]

    async def _each(self, call: Callable[[Any], Awaitable[T]]) -> list[tuple[Mailbox, T]]:
        async def one(box: Mailbox) -> tuple[Mailbox, T | None, GmailError | None]:
            try:
                return box, await self._on(box, call), None
            except GmailError as exc:
                return box, None, exc

        done = await asyncio.gather(*(one(b) for b in self._reading()))
        errors = [e for _b, _r, e in done if e is not None]
        good = [(b, r) for b, r, e in done if e is None]
        if errors and (self.strict or not good):
            raise errors[0]
        for _box, _r, exc in done:
            if exc is not None:
                logger.info("mailboxes: one mailbox couldn't be read (%s)", type(exc).__name__)
        return good  # type: ignore[return-value]

    def _remember(self, box: Mailbox, *ids: str) -> None:
        for ident in ids:
            if ident:
                self._owner[ident] = box.id

    async def _route(
        self, ident: str, call: Callable[[Any], Awaitable[T]], *, none_is_missing: bool = False,
    ) -> tuple[Mailbox, T]:
        first = self.owner(ident)
        order = ([first] if first else []) + [b for b in self._reading() if b is not first]
        for box in order:
            if not self._clients[box.id].valid_id(ident):
                continue
            try:
                result = await self._on(box, call)
            except GmailError as exc:
                if _not_here(exc):
                    continue
                raise
            if none_is_missing and result is None:
                continue
            self._remember(box, ident)
            return box, result
        raise GmailNotFound("not in any of their mailboxes")

    async def locate(self, ident: str, *, message: bool = False) -> Mailbox:
        """The mailbox that holds a thread (or, with ``message``, a message);
        ``GmailNotFound`` when none does."""
        call: Callable[[Any], Awaitable[Any]] = (
            (lambda c: c.get_message(ident)) if message else (lambda c: c.get_thread(ident))
        )
        box, _found = await self._route(ident, call)
        return box

    async def _draft_owner(self, draft_id: str) -> Mailbox | None:
        try:
            box, _draft = await self._route(draft_id, lambda c: c.get_draft(draft_id), none_is_missing=True)
        except GmailNotFound:
            return None
        return box

    def _tag_message(self, box: Mailbox, message: Any) -> Any:
        self._remember(box, getattr(message, "id", ""), getattr(message, "thread_id", ""))
        return _tag(message, box)

    def _merge(self, rows: list[tuple[Mailbox, list[Any]]], *, key: Callable[[Any], str], limit: int) -> list[Any]:
        items = [self._tag_message(box, item) for box, found in rows for item in found]
        return sorted(items, key=key, reverse=True)[: max(0, limit)]

    # -- status -------------------------------------------------------------
    async def profile_email(self) -> str:
        """The default's address while any of their mailboxes opens (each one
        is checked, and a broken one is told about on its own); otherwise the
        reason none opens."""
        from openexecutive.delegation.gmail import gmail_status

        statuses = await asyncio.gather(
            *(self._on(b, lambda c: gmail_status(self.email, gmail=c)) for b in self.accounts)
        )
        self._live = {b.id for b, s in zip(self.accounts, statuses, strict=True) if s == "connected"}
        if self._live:
            return self.mailbox
        if any(s in ("needs_reconnect", "mismatch") for s in statuses):
            raise GmailAuthError("unauthorized")
        if all(s == "not_configured" for s in statuses):
            raise GmailNotConfigured(self.email)
        raise GmailError("none of their mailboxes answered")

    async def send_as_addresses(self) -> list[str]:
        rows = await self._each(lambda c: c.send_as_addresses())
        return list(dict.fromkeys(a for _b, found in rows for a in found))

    async def send_as_signature(self) -> str:
        result: str = await self._on(self.default_account, lambda c: c.send_as_signature())
        return result

    # -- reads that list ----------------------------------------------------
    async def search_threads(self, query: str, *, max_results: int = 5) -> list[Any]:
        rows = await self._each(lambda c: c.search_threads(query, max_results=max_results))
        out = []
        for box, found in rows:
            for summary in found:
                self._remember(box, summary.id)
                out.append(_tag(summary, box))
        return sorted(out, key=lambda s: s.date, reverse=True)[: max(1, max_results)]

    async def list_sent(self, limit: int = 40) -> list[Any]:
        rows = await self._each(lambda c: c.list_sent(limit))
        return self._merge(rows, key=lambda m: _when(m, "date", "received_at"), limit=limit)

    async def list_message_ids(self, query: str, *, max_results: int = 25) -> list[tuple[str, str]]:
        rows = await self._each(lambda c: c.list_message_ids(query, max_results=max_results))
        return self._ids(rows, max_results)

    async def inbox_message_ids(self, *, after: datetime, max_results: int = 25) -> list[tuple[str, str]]:
        rows = await self._each(lambda c: c.inbox_message_ids(after=after, max_results=max_results))
        return self._ids(rows, max_results)

    def _ids(self, rows: list[tuple[Mailbox, list[tuple[str, str]]]], limit: int) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for box, found in rows:
            for message_id, thread_id in found:
                self._remember(box, message_id, thread_id)
                out.append((message_id, thread_id))
        return out  # each mailbox's own cap already applied

    async def has_written_to(self, address: str) -> bool:
        rows = await self._each(lambda c: c.has_written_to(address))
        return any(found for _b, found in rows)

    async def recent_from(self, address: str, *, days: int = 90, limit: int = 5) -> list[Any]:
        rows = await self._each(lambda c: c.recent_from(address, days=days, limit=limit))
        return self._merge(rows, key=lambda m: _when(m, "received_at", "date"), limit=limit)

    async def latest_from(self, address: str, *, days: int = 90) -> Any:
        found = await self.recent_from(address, days=days, limit=1)
        return found[0] if found else None

    async def received_since(self, after: datetime, *, before: datetime | None = None, limit: int = 25) -> list[Any]:
        rows = await self._each(lambda c: c.received_since(after, before=before, limit=limit))
        return self._merge(rows, key=lambda m: _when(m, "received_at", "date"), limit=limit)

    # -- reads by id --------------------------------------------------------
    async def get_thread(self, thread_id: str) -> Any:
        box, thread = await self._route(thread_id, lambda c: c.get_thread(thread_id))
        thread.messages = [self._tag_message(box, m) for m in thread.messages]
        return thread

    async def get_message(self, message_id: str) -> Any:
        box, message = await self._route(message_id, lambda c: c.get_message(message_id))
        return self._tag_message(box, message)

    async def list_attachments(self, message_id: str) -> Any:
        _box, found = await self._route(message_id, lambda c: c.list_attachments(message_id))
        return found

    async def attachment_bytes(self, message_id: str, index: int) -> Any:
        _box, found = await self._route(message_id, lambda c: c.attachment_bytes(message_id, index))
        return found

    async def get_draft(self, draft_id: str) -> Any:
        try:
            box, draft = await self._route(draft_id, lambda c: c.get_draft(draft_id), none_is_missing=True)
        except GmailNotFound:
            return None
        draft.message = self._tag_message(box, draft.message)
        return draft

    # -- writes: only ever in the one mailbox that holds the id -------------
    # No send here: every send goes through one mailbox's own client, pinned
    # by the card, draft or workflow it is for (``for_record``,
    # ``default_client``), never through all of them at once.

    async def delete_draft(self, draft_id: str) -> bool:
        box = await self._draft_owner(draft_id)
        if box is None:
            return False
        result: bool = await self._on(box, lambda c: c.delete_draft(draft_id))
        return result

    async def update_draft_text(self, draft_id: str, expected_version: str, text: str, **kwargs: Any) -> str:
        box = await self._draft_owner(draft_id)
        if box is None:
            raise GmailNotFound("no such draft")
        result: str = await self._on(box, lambda c: c.update_draft_text(draft_id, expected_version, text, **kwargs))
        return result

    async def create_draft(self, spec: Any) -> Any:
        """A reply or forward in the mailbox that holds what it answers; a new
        email in ``target``, else the default."""
        box = self.target or self.default_account
        if spec.forward is not None:
            box, _m = await self._route(spec.forward.message_id, lambda c: c.get_message(spec.forward.message_id))
        elif spec.thread_id:
            box = self.owner(spec.thread_id) or (await self._route(
                spec.thread_id, lambda c: c.get_thread(spec.thread_id),
            ))[0]
        created = await self._on(box, lambda c: c.create_draft(spec))
        self._remember(box, created.draft_id, created.thread_id)
        return created

    # -- calendar -----------------------------------------------------------
    async def calendar_granted(self) -> bool | None:
        rows = await self._each(lambda c: c.calendar_granted())
        answers = [found for _b, found in rows]
        return True if any(answers) else (None if all(a is None for a in answers) else False)

    async def calendar_write_granted(self) -> bool | None:
        rows = await self._each(lambda c: c.calendar_write_granted())
        answers = [found for _b, found in rows]
        return True if any(answers) else (None if all(a is None for a in answers) else False)

    async def list_events(self, start: datetime, end: datetime, *, max_results: int = 100) -> list[Any]:
        """Every calendar of theirs that was granted, merged by start time.
        One with no calendar access is passed over; strict, any other failure
        fails the read (a clash check never trusts a partial calendar)."""
        async def read(c: Any) -> list[Any] | None:
            try:
                events: list[Any] = await c.list_events(start, end, max_results=max_results)
            except CalendarNotGranted:
                return None
            return events

        rows = await self._each(read)
        granted = [(box, found) for box, found in rows if found is not None]
        if not granted:
            raise CalendarNotGranted("no calendar of theirs is shared")
        events = []
        for box, found in granted:
            for event in found:
                self._remember(box, event.id)
                events.append(_tag(event, box))
        return sorted(events, key=lambda e: e.start)[: max(1, max_results)]

    async def find_invite(self, message: Any) -> Any:
        box, event = await self._route(message.id, lambda c: c.find_invite(message))
        if event is not None:
            self._remember(box, event.id)
            return _tag(event, box)
        return event

    async def answer_invite(self, event_id: str, *, accept: bool) -> None:
        box = self.owner(event_id)
        if box is None:
            raise GmailNotFound("that invite isn't in a mailbox read here")
        await self._on(box, lambda c: c.answer_invite(event_id, accept=accept))


# --------------------------------------------------------------------------- #
# The inbox watcher: one scan per mailbox
# --------------------------------------------------------------------------- #

_WATCH_FIELDS = frozenset({"status", "last_poll_at", "backoff_until", "failures"})


def _watch_db(db_path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db.company_path(db_path)))
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {WATCH_TABLE} ("  # noqa: S608 — constant table name
        "  person_id INTEGER NOT NULL,"
        "  mailbox TEXT NOT NULL,"
        "  status TEXT,"
        "  last_poll_at TEXT,"
        "  backoff_until TEXT,"
        "  failures INTEGER NOT NULL DEFAULT 0,"
        "  PRIMARY KEY (person_id, mailbox)"
        ")"
    )
    return conn


def overlay_watch(watch: Any, *, db_path: Path | None = None) -> Any:
    """``inbox.get_watch`` inside a mailbox's scope: the person's switch,
    with that mailbox's own health (status, last poll, back-off)."""
    scope = _SCOPE.get()
    if scope is None:
        return watch
    try:
        conn = _watch_db(db_path)
        try:
            row = conn.execute(
                f"SELECT * FROM {WATCH_TABLE} WHERE person_id = ? AND mailbox = ?",  # noqa: S608
                (watch.person_id, scope[1]),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        logger.warning("mailboxes: couldn't read a mailbox's watch", exc_info=True)
        row = None
    if row is None:
        return replace(
            watch, status="waiting" if watch.enabled else "off", last_poll_at=None, backoff_until=None, failures=0,
        )
    return replace(
        watch, status=row["status"] or ("waiting" if watch.enabled else "off"), last_poll_at=row["last_poll_at"],
        backoff_until=row["backoff_until"], failures=int(row["failures"] or 0),
    )


def divert_watch(person_id: int, fields: dict[str, Any], *, db_path: Path | None = None) -> dict[str, Any]:
    """``inbox._update_watch`` inside a mailbox's scope: that mailbox's
    health is kept on its own row; the rest goes on to the person's."""
    scope = _SCOPE.get()
    if scope is None:
        return fields
    mine = {k: v for k, v in fields.items() if k in _WATCH_FIELDS}
    if mine:
        names = sorted(mine)
        conn = _watch_db(db_path)
        try:
            conn.execute(
                f"INSERT INTO {WATCH_TABLE} (person_id, mailbox, {', '.join(names)}) "  # noqa: S608
                f"VALUES (?, ?, {', '.join('?' for _ in names)}) ON CONFLICT(person_id, mailbox) DO UPDATE SET "
                + ", ".join(f"{n} = excluded.{n}" for n in names),
                (person_id, scope[1], *(mine[n] for n in names)),
            )
            conn.commit()
        finally:
            conn.close()
    return {k: v for k, v in fields.items() if k not in _WATCH_FIELDS}


def watch_rows(person_id: int, *, db_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Each mailbox's own watch health, by account id. Never raises."""
    try:
        conn = _watch_db(db_path)
        try:
            rows = conn.execute(f"SELECT * FROM {WATCH_TABLE} WHERE person_id = ?", (person_id,)).fetchall()  # noqa: S608
        finally:
            conn.close()
    except Exception:
        logger.warning("mailboxes: couldn't read the watch rows", exc_info=True)
        return {}
    return {str(r["mailbox"]): dict(r) for r in rows}


def forget_watch(person_id: int, account_id: str, *, db_path: Path | None = None) -> None:
    conn = _watch_db(db_path)
    try:
        conn.execute(f"DELETE FROM {WATCH_TABLE} WHERE person_id = ? AND mailbox = ?", (person_id, account_id))  # noqa: S608
        conn.commit()
    finally:
        conn.close()


_QUIET = frozenset({"ok", "waiting"})


async def scan_each(
    person: Any, scan_one: Callable[..., Awaitable[Any]], *, gmail: Any = None, now: datetime | None = None,
) -> Any:
    """``inbox.scan_person``: the upstream scan for a person with one
    mailbox (or a test's own client); otherwise one scan per mailbox, each in
    its scope, skipping one still backing off, then one summary row."""
    from openexecutive.delegation import inbox

    email = normalize_email(getattr(person, "email", "") or "")
    found = accounts(email) if email and gmail is None and getattr(person, "id", None) is not None else []
    if upstream_only(found):
        return await scan_one(person, gmail=gmail, now=now)
    moment = now or datetime.now(UTC)
    results = []
    for box in found:
        with using(email, box.id):
            watch = inbox.get_watch(person.id)
            until = inbox._parse(watch.backoff_until)
            if watch.enabled and until is not None and until > moment:
                results.append(inbox.ScanResult(watch.status))
                continue
            result = await scan_one(person, now=moment)
        results.append(result)
        if result.status in ("checking", "off", "act_as_me_off", "client_slot"):
            break  # the same for every mailbox: no point asking the others
    combined = inbox.ScanResult(next((r.status for r in results if r.status not in _QUIET), results[0].status))
    for result in results:
        for name, value in result.counts().items():
            if name != "status":
                setattr(combined, name, getattr(combined, name) + value)
    _summarize_watch(person.id, [b.id for b in found], moment)
    return combined


def _summarize_watch(person_id: int, account_ids: list[str], moment: datetime) -> None:
    """The person's own watch row, from their mailboxes' rows: the first
    trouble (the default's first), and a back-off only while every mailbox
    is backing off, so ``inbox._due`` asks again when any one is due."""
    from openexecutive.delegation import inbox

    rows = watch_rows(person_id)
    mine = [rows.get(a, {}) for a in account_ids]
    status = next((str(r.get("status")) for r in mine if r.get("status") and r.get("status") not in _QUIET), "ok")
    backoffs = [inbox._parse(r.get("backoff_until")) for r in mine]
    waiting = [b for b in backoffs if b is not None and b > moment]
    until = min(waiting).isoformat() if waiting and len(waiting) == len(mine) else None
    try:
        inbox._update_watch(
            person_id, status=status, last_poll_at=moment.isoformat(), backoff_until=until,
            failures=min((int(r.get("failures") or 0) for r in mine), default=0),
        )
    except Exception:
        logger.warning("mailboxes: couldn't record the scan", exc_info=True)


__all__ = [
    "Mailbox", "MultiMailbox", "account_of", "account_path", "accounts", "clean_label", "client_for",
    "default_account", "describe", "expected_address", "find", "for_record", "is_multi", "legacy_path",
    "notice_key", "only_in_scope", "overlay_watch", "divert_watch", "path_for", "record_id", "remove",
    "resolve", "save_account", "scan_each", "scoped_id", "set_default", "set_label", "split_key", "stamp",
    "upstream_only", "using", "valid_account_id", "widen_calendar", "write_private",
]
