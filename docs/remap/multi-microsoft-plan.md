# Multiple Microsoft 365 mailboxes for Act as me — plan


## Context
Brian runs three businesses, and each one has its own Microsoft 365 tenant. He wants Open Executive to read, draft and send in all three mailboxes and to read all three calendars. One account is the **default**, and he adds the others himself from **Settings** with no terminal access. In v0.8.3, Act as me holds exactly **one** credential file per person (`<sha256(person email)[:16]>.json` in `DELEGATION_GOOGLE_CREDENTIALS_DIR`). Only a CLI script mints it, and every reader resolves "the" mailbox from that one file through `gmail.credential_path` → `gmail_for` / `mailbox_of` / `credential_provider` / `gmail_status`.

Decisions already made with you:
- Meetings the Executive books stay on its own calendar, unchanged. No new event-creation power goes into Act as me.
- The booking-time clash check also reads the principal's connected calendars, as an advisory only.

## 1. Design decision: extend Act as me (confirmed)
We extend Act as me from one mailbox per person to many, rather than running several `microsoft_365` MCP servers. The code supports this for five reasons:
- **Whose mailbox it is.** The `microsoft_365` MCP server is the Executive's own identity. It is pinned by `MS365_MCP_EXPECTED_USERNAME` and is the inbound poller's mailbox. Brian's business mailboxes are *his*, which is exactly what Act as me models: drafts as him, his inbox watcher, invite cards, Read my calendar.
- **Safety.** Through the gateway, the model can call any MCP tool by name. `delegation/outlook.py:1-9` keeps a person's own mailbox off the gateway on purpose, so only typed handlers behind the send gates can touch it. Putting business mailboxes behind MCP would undo that.
- **Sign-in.** An MCP server can only be signed in from the CLI (`ms365-mcp-launch.sh --login`), and the gateway blocks the login/select-account tools (`mcp_gateway.py:306`). Settings would have no way to sign one in, and the brief says to keep that block.
- **Cost.** Each extra MCP server adds a Node child process and a full tool set to the cached tool block (prompt-caching cost, `cache_manager.py`).
- **Reuse.** Act as me already has everything Brian needs: the inbox watcher, reply and invite cards, the send gates, calendar reads and the reconnect notices. What is new is storage, routing and the connect UI.

## 2. Data model and on-disk format
Everything stays in `DELEGATION_GOOGLE_CREDENTIALS_DIR` (`/data/delegation_google`). No path or env var name changes. Below, `pk = email_key(person email)` and `ak = email_key(mailbox address)` (16 hex characters), so no address appears in a file name.

| File | Content | Writer |
|---|---|---|
| `<pk>.json` (**legacy**, unchanged v1) | today's format | old script, `connect-own-gmail.py`, `_store_rotated` |
| `<pk>.<ak>.json` (**new account file**) | the same v1 format as today (`provider:"microsoft"`, `email`=person, `mailbox`=account address always set, `account`, `scopes`, `microsoft{refresh_token,client_id,tenant}`) plus `connected_at` | Settings connect, the new script |
| `<pk>.mailboxes.json` (**prefs, no secrets**) | `{"version":1,"default":"<ak>","labels":{"<ak>":"Acme"}}` | Make default, Rename |

Every write uses the `_store_rotated` pattern: `mkstemp` in the same directory, `os.replace`, file mode 0600 and directory mode 0700. Labels live in the prefs file, so a rename never rewrites a file that holds a token. That avoids racing a token rotation.

**Account fields.** `Mailbox` is a dataclass with no tokens: `id` (=ak), `address`, `provider`, `tenant`, `label`, `calendar` (read granted), `calendar_write`, `connected_at`, `default`, `legacy`, `status` (`ok`/`needs_reconnect`, read from the per-account sign-in notice record).

**Default.**
- The default is `prefs.default` when it names an existing account.
- Otherwise it is the legacy file's account.
- Otherwise it is the earliest `connected_at`.
- The first account ever connected is written as the default. Removing the default promotes the next-earliest account.

**Migration from the single file needs no action.**
- The legacy `<pk>.json` is discovered as an account with id `email_key(its mailbox)` and becomes the default. No file is moved or rewritten, so a rollback to upstream still reads it.
- Records created before the upgrade carry no account. They resolve to the legacy file's account, never to whatever the default is now, because that file is where they came from. If the legacy file is gone, they fail closed as `not_configured`.
- Connecting an address that is already present (the same `ak`, or the legacy file's mailbox) **replaces** that account's credential (this is Reconnect) and keeps its label and default flag.

**Gmail.** Behaviour is unchanged. A legacy Gmail file is simply listed as an account with `provider:"google"`, which costs nothing because the same discovery path covers it. Settings can only add Microsoft accounts. `connect-own-gmail.py` is untouched.

## 3. Routing core: `delegation/mailboxes.py` (new) plus small `# REMAP:` hooks
- **Scope.** A ContextVar holds `(person email, account id)`. `with mailboxes.using(email, acct):` sets it with a token and resets it afterwards, so no value leaks between tests. Helpers: `for_record(email, payload_or_row)` (no account → the legacy account), `current_id(email)`, `resolve(email, "acme" | "brian@acme.com")` → id, or a refusal that lists the labels.
- **Hook 1: `gmail.credential_path(email)`.** Inside a scope for that person it returns the account's file. With no scope it returns the default account's file, and otherwise the legacy path as today. This one hook makes `load_credential` (Gmail and Outlook), `credential_provider`, `mailbox_of`, `mailbox_link`, `_store_rotated`, `needs_reconnecting` and `activity_labels` account-aware.
- **Hook 2: `gmail.gmail_for(email)`.**
  - In a scope, or when the person has one account, it returns the same single client as today. **With 0 or 1 account, behaviour is byte-for-byte upstream.**
  - With no scope and 2 or more accounts, it returns a `MultiMailbox` (in `mailboxes.py`) with the same method surface:
    - **Reads that list** (`search_threads`, `inbox_message_ids`, `received_since`, `list_sent`, `recent_from`, `has_written_to`, `list_events`) merge every account, and each item gains a new `account` field (default `""`).
    - **Reads and writes by id** (`get_thread`, `get_message`, `get_draft`, attachments, `update_draft_text`, `delete_draft`, `send_draft`, `answer_invite`, a reply `create_draft`) are routed to the account that holds that id. **A draft can only be sent from the mailbox it lives in, so a send can never cross mailboxes.**
    - A new `create_draft` with no thread goes to the default account, or to the account named in the request.
    - `send_as_addresses` is the union of all accounts. `profile_email` is the default's.
    - An account that fails is skipped and recorded on its own notice.
- **Hook 3: `DelegateOutlook` pins its account file at construction** (a `path=` keyword reaches `load_credential` and `_store_rotated`; `mailbox` comes from that file). A client never drifts if a later call runs in another scope. The token is refreshed against **that account's stored tenant** (`{LOGIN_BASE}/{tid}/…`), which is already how it works once the file holds the `tid`.
- **Hook 4: `gmail_status`.** The memo and `sign_in_notice` keys become per account. The legacy account keeps the plain person email as its key, so existing rows keep their meaning; other accounts use `email#ak`. The expected address is the pinned account's. The notice text names the account's label and address.
- New optional fields `account: str = ""` go on `ThreadSummary`, `MailMessage` and `CalendarEvent` (gmail.py), and the composite fills them in.

## 4. Every place that reads a mailbox or calendar, and what changes
- **Inbox watcher** (`inbox.scan_person`):
  - It becomes a short loop: for each account, `with using(email, acct)` runs the original body, renamed `_scan_account`. `_SCANNING` stays per person.
  - The watch's status, backoff, failures and last poll become per account. They live in a new table, `delegation_mailbox_watch(person_id, mailbox, …)`. `get_watch` and `_update_watch` lay these over the person row when a scope is set. The person row keeps the switch, `watch_since` and `mailbox_drafts`, plus an aggregate (the earliest `backoff_until`) so `_due` keeps working.
  - `inbox.open_cards` and `invites.open_cards` only return the current account's cards while a scope is set. This filters `_scan`, `reconcile` (which would otherwise close another mailbox's cards as `thread_gone`), `settle_sends`, joins and `card_threads`.
  - `follow_ups._LAST_LOOK` is keyed by (person, account).
- **Stamping.** Every record stores `"mailbox": <ak>` when it is created:
  - in `inbox._create_card` (reply and follow-up cards) and `invites.create_card` (invite cards);
  - in new `mailbox` columns on `delegation_drafts` (via `drafts.record`) and `delegation_noticed` (via `noticed.note`), added with the schema's `_add_*` PRAGMA pattern.
- **Acting on a record.** These run in `for_record(...)` scope, by renaming each function and adding a 3-line wrapper:
  - `reply_send.send_approved_reply` and `_send_chat_draft`
  - `replies.dismiss`
  - `card_drafts._edit` and `_remade`
  - `card_work._run` and `_save`
  - `invites.answer`
  - `redrafts.clear_after_send`
  - `chat_draft_card._client`
  - `send_from.send`
  - `drafts.settle_waiting`, grouped by mailbox

  This is how **replies and drafts go out from the mailbox the mail arrived in, and invites are answered from the account they arrived on**. Every existing gate runs unchanged inside the scope.
- **Chat tools** (`delegation_tools.py`, `mail_read_tools.py`):
  - Add an optional `account` property (an address or label) to `ghostwrite_email` (new email only), `search_my_email`, `my_calendar`, `my_email_awaiting_reply` and `what_came_in`. The tool schemas stay static text, so caching is not affected.
  - Handlers that take an id (`read_my_email`, attachments, ghostwrite replies) run in the scope of the account that owns the thread. That keeps `threads.mine` / `plan_reply` using the right "own" address.
  - Results and events carry `account` (the label, or the address when there is no label).
- **Calendar.**
  - `calendar.events_for(mailbox, …)` widens to all calendar-granted accounts of that person. Accounts without a calendar grant are skipped; if none has one, it raises `CalendarNotGranted`.
  - This covers `invites.clashes` (strict: any read failure returns None, so Handle it for me will not accept on its own), `answers.free_slots`, `my_calendar`, `top_three._read_own_calendar`, `first_week` and `contact_keeper`.
  - The approval-time conflict check in `decisions.py:575` also ORs in the principal's busy times. It stays advisory and only logs.
  - The single per-person "Read my calendar" switch stays.
- **Default-reading paths** need no edits, because the composite covers them: `top_three`, `first_week`, `waiting_on`, `contact_keeper`, `monitoring/sources/mailbox.py`, `mail_context`, `voice.learn_from_sent_mail`, `GET /delegation/mail`, and Home's Reply (`inbox.draft_on_request`, routed by thread id).
- **Reconnect.** `needs_reconnecting.mailbox_rows` returns one row per broken account (key `reconnect:mailbox:<ak>`, title "Acme (brian@acme.com) needs reconnecting"). `today.py:3894` uses it, and the setup check `your_gmail` lists each account's status.
- **Labels on items.** Reply and invite cards gain `account_label` and `account_address` (`replies.cards`, the invite view), and the mailbox link and "Outlook/Gmail" name come from the card's own account. The first-week inbox lines and the reconnect rows carry the label too.

## 5. API routes
New file `api/routes/mailboxes.py`, registered in `main.py` with one `# REMAP:` line. It reuses `_signed_caller`, `_state` and `_audit` from `api/routes/delegation.py`. Every route acts only on the signed-in caller's own person. None of them is a model tool.

| Route | Caller check | Result |
|---|---|---|
| `POST /delegation/mailboxes/connect` `{label?, calendar=true, account_id?}` | `_signed_caller(narrowing=False)` | 202 `{state:"pending", user_code, verification_uri, expires_at}`; 409 `sign_in_pending` when one is already pending (this keeps it to one per person). `account_id` means Reconnect: the address signed in to must match. |
| `GET /delegation/mailboxes/connect` | `_signed_caller(narrowing=True)` | `{state: none\|pending\|connected\|expired\|declined\|consent_needed\|wrong_account\|failed, message, mailbox?}` |
| `DELETE /delegation/mailboxes/connect` | narrowing | cancels the pending sign-in |
| `PUT /delegation/mailboxes/{id}/default` | `narrowing=False` | `DelegationOut` |
| `PUT /delegation/mailboxes/{id}/label` `{label}` | narrowing | `DelegationOut` (label: control characters stripped, at most 40 characters) |
| `DELETE /delegation/mailboxes/{id}` | narrowing | `DelegationOut` (deletes the file, clears its notice, promotes a new default) |

`DelegationOut` gains `mailboxes: list[MailboxOut]`, which has no tokens. The existing `gmail` field stays and describes the default account.

**Device-code engine** (`delegation/ms_device_login.py`, new; httpx, no MSAL dependency):
- It posts to `{LOGIN_BASE}/{authority}/oauth2/v2.0/devicecode`. The authority comes from a new optional env var, `DELEGATION_MS_AUTHORITY` (default `organizations`). `MS365_MCP_TENANT_ID` is not used, because it may pin the Executive's own tenant.
- The client id is the existing `MS365_MCP_CLIENT_ID`.
- An asyncio task on the server polls the token endpoint, honouring `interval` and `slow_down`, until `expires_in` runs out.
- On success it:
  - reads `tid` from the id_token (checked against `_TENANT_RE`);
  - reads the address from Graph `/me` (directory `mail`/UPN, as today);
  - refuses `EXEC_EMAIL_ADDRESS`;
  - writes the account file;
  - sets the default and label;
  - clears that account's notice and writes a private audit row.
- Errors map to plain messages: `authorization_declined`, `expired_token`, AADSTS65001/90094 (consent required: "ask your IT admin to approve Open Executive (link in setup doc)"), `invalid_client`/`unauthorized_client` (app not set up), and anything else.
- **Pending state is in memory only**: `person_id → (device_code, user_code, uri, expiry, state)`. The `device_code` is never returned, logged or written. A restart drops it. Finished states are purged after 10 minutes. This relies on the API running one uvicorn worker, which is today's Dockerfile `CMD`.

## 6. UI (packages/ui)
- `components/settings/MailboxesCard.tsx` (new) is placed inside `ActAsMeCard` with one `{/* REMAP */}` line. It lists each account: label, address, a Default badge, calendar yes/no, connected date, and a status dot with "Needs reconnecting".
- Each row has an `OverflowMenu` with **Make default**, **Rename** (inline input), **Reconnect** and **Remove** (asks to confirm).
- **Add Microsoft account** opens a panel with a label field and an "Include calendar" box (on by default), then shows the code with a **Copy** button, the link (opens in a new tab) and an expiry countdown. It polls `GET …/connect` every 3 s, the same way `ActAsMeCard`'s `CHECK_POLL_MS` does, and shows a plain message on every terminal state.
- `lib/api.ts` gets the new calls and types. `lib/mailboxes.ts` holds a pure poll-state reducer and label formatting, tested by `scripts/mailboxes.test.mjs` with `node --test`.
- The reply and invite card components show "to **Acme** · brian@acme.com" when the account is set.

## 7. Script `scripts/connect-own-outlook.py`
It now **adds** an account instead of replacing one:
- It writes `<pk>.<ak>.json`.
- When the legacy `<pk>.json` is for the same mailbox, it rewrites that file instead (a reconnect).
- New options: `--label`, and `connected_at` is written.
- It still prints device-code instructions and keeps `MS365_MCP_TENANT_ID` with a default of `common`.

A parity test checks that the script's file naming and payload match `mailboxes.account_path` and the loader.

## 8. Security
- Tokens never leave the credential files and the in-process clients. `MailboxOut`, the connect responses, audit rows and model tool results never hold a token or a `device_code`.
- The routes accept only the signed-in person acting for themselves:
  - Add, Make default and Reconnect require the same signed-caller bar as Send (`caller_refusal`).
  - Rename, Remove and Cancel only narrow what the Executive can do.
  - A teammate gets 403 `not_yours`.
- Nothing is exposed as a model tool. The gateway's `_BLOCKED_M365_AUTH_TOOLS` is untouched.
- Files are 0600 in a 0700 directory, written atomically. File names are hashes. Labels are cleaned before they reach the model, since they appear in tool results.
- Each account's address comes from the Microsoft directory and is re-checked on every use (the existing `mismatch` check, now per account). The Executive's own address is refused.
- Every send, approval, caps, Handle it for me and verified-caller gate runs unchanged. Multi-mailbox only decides *which* pinned client those gates run against. Id routing makes a cross-mailbox send impossible.
- The `security-reviewer` agent reviews the diff before I hand it back (CLAUDE.md requires this for `api/` changes).

## 9. Files
- **New:**
  - `delegation/mailboxes.py`
  - `delegation/ms_device_login.py`
  - `api/routes/mailboxes.py`
  - `ui/src/components/settings/MailboxesCard.tsx`
  - `ui/src/lib/mailboxes.ts`
  - `ui/scripts/mailboxes.test.mjs`
  - `docs/remap/multi-microsoft-plan.md`
  - `docs/remap/multi-microsoft-setup.md`
  - the tests listed in section 10
- **Small `# REMAP:` edits:**
  - Credentials and clients: `delegation/gmail.py` (credential_path, gmail_for, gmail_status, three dataclass fields), `delegation/outlook.py` (path pin)
  - Notices and calendar: `delegation/sign_in_notice.py` (key and wording), `delegation/calendar.py` (events_for)
  - Inbox, drafts and cards: `delegation/inbox.py` (scan loop, watch overlay, open_cards, stamp), `delegation/invites.py` (open_cards, stamp, answer scope, strict clashes), `delegation/schema.py` (two columns and one table), `drafts.py`, `noticed.py`, `replies.py`
  - Send and edit paths: `reply_send.py`, `card_drafts.py`, `card_work.py`, `redrafts.py`, `chat_draft_card.py`, `send_from.py`, `follow_ups.py`
  - Chat tools: `orchestrator/delegation_tools.py`, `orchestrator/mail_read_tools.py`
  - Briefing, routes and setup: `briefing/needs_reconnecting.py`, `api/routes/today.py`, `api/routes/delegation.py` (DelegationOut), `api/routes/decisions.py` (advisory clash), `api/main.py`, `api/setup_checks.py`, `config.py` (one optional setting)
  - UI: `ActAsMeCard.tsx`, `lib/api.ts`, the reply and invite card components
  - Script: `scripts/connect-own-outlook.py`
- **Docs gates:**
  - `architecture/prebuilt/delegation.json` and `api.json`
  - `architecture-facts.yaml` (delegation notes)
  - `guide/prebuilt/delegate.json`
  - `.env.example` (`DELEGATION_MS_AUTHORITY`)
  - `docs/deployment.md` (the "one mailbox per person" paragraph)

## 10. Test plan (mocked httpx and Graph only; no real credentials)
- `test_remap_mailboxes.py`:
  - **Store:** the legacy file is listed and is the default; add, Make default, Rename and Remove; the first account connected is the default; removing the default promotes another; reconnecting the same address replaces it and keeps its label; files are 0600 with no temp left; the prefs file has no tokens.
  - **Scope:** the scope resolves `credential_path`, `mailbox_of` and `credential_provider`; `gmail_for` returns the pinned client or the composite.
  - **Routing:** the composite routes by id; a new draft goes to the default unless an account or label is named; a draft that lives in B can't be sent through A; a refresh uses the account's own tenant.
- `test_remap_mailbox_routing.py`, with two fake Graph mailboxes:
  - a scan stamps each card with its own mailbox;
  - `reconcile` leaves the other mailbox's cards alone;
  - `send_approved_reply` sends from the card's mailbox;
  - `invites.answer` uses the invite's account;
  - a card from before the upgrade resolves to the legacy account;
  - one broken account doesn't stop the others and gets its own reconnect row.
- `test_remap_calendar_across.py`: `invites.clashes` finds a clash on a second calendar; `free_slots` merges calendars; an account without a calendar grant is skipped; strict clashes return None when a read fails.
- `test_remap_ms_device_login.py`:
  - **States:** start → pending → connected, with `slow_down` handled; expired, declined, consent needed, wrong account on reconnect, and the Executive's own address refused.
  - **Pending sign-ins:** only one per person; the public state never contains `device_code`; a fresh module has no pending state.
  - **Saved credential:** the `tid` is taken from the id_token and stored.
- `test_remap_mailboxes_route.py`: 403 when signed out; teammate gets `not_yours`; 409 `caller_signing_required` on a server without signing; all routes work in open and local test mode; no token in any response.
- Existing files must pass unchanged: `test_delegation_outlook.py`, `test_delegation_route.py`, `test_outlook_parity.py`, plus `test_delegation_gmail.py` and the inbox and invite tests as a regression run.

**Verify**, once each, no retry loops:
- pytest on the files above, run on Linux (WSL or `docker run` on the api image), never the full suite on Windows;
- `ruff check` on the changed files;
- `npm run build` in `packages/ui`, plus `node --test scripts/mailboxes.test.mjs`;
- `docker build -f docker/Dockerfile .` if Docker is available.

**Commits** (small, local only, nothing pushed):
1. plan doc
2. mailbox store, scope and hooks
3. device-code engine
4. inbox loop, stamping and send/invite routing
5. calendars across mailboxes and the advisory clash check
6. chat tool `account` and item labels
7. API routes, reconnect rows and setup check
8. UI
9. script add-not-replace
10. arch/guide docs and `multi-microsoft-setup.md`

## 11. Open questions
1. **Signed callers on production.** Add, Make default and Reconnect need `CALLER_ASSERTION_PRIVATE_KEY` / `CALLER_ASSERTION_PUBLIC_KEYS` set on the server, the same bar as Send. Without them they return 409 `caller_signing_required`. Is that set on Brian's deployment? If not, that is a one-time setup step in the setup doc.
2. **The same email reaching two of Brian's mailboxes** produces two cards, each replying from its own mailbox. The alternative is to dedupe by RFC Message-ID and keep the first. I recommend two cards for v1.
3. **One "Read my calendar" switch** covers every calendar-granted account; each account's grant shows in the list. Is a per-account switch needed?
4. **First look** (the one-time learning) has already run for Brian, so mailboxes added later are not "first-looked". The voice and contacts still learn from them through the regular readers.
5. **`organizations` excludes personal Outlook.com accounts.** Setting `DELEGATION_MS_AUTHORITY=common` allows them.
6. **Removing an account** leaves its open cards, which then refuse to send ("not connected"). Should Remove also dismiss them?
