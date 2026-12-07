# Several Microsoft 365 mailboxes for Act as me — setup

This lets one person (for example an owner who runs three businesses, each on
its own Microsoft 365 tenant) connect every one of their mailboxes to Act as
me, with one of them as the default. Open Executive reads every connected
mailbox and calendar. Replies always go from the mailbox the email arrived in,
and new emails go from the default unless the person names another.

There are three parts:

1. Set up the Entra app once.
2. Have each tenant's admin approve it once.
3. Have the person add each mailbox from Settings.

No data paths or existing environment variables change.

## 1. The Entra app (once)

Use the app Open Executive already uses for Microsoft 365 (the one whose
Application (client) ID is in `MS365_MCP_CLIENT_ID`). In the Microsoft Entra
admin center (<https://entra.microsoft.com>), go to **Identity → Applications
→ App registrations** and open that app.

1. **Authentication**
   - **Supported account types:** choose **Accounts in any organizational
     directory (Any Microsoft Entra ID tenant — Multitenant)**. If personal
     Outlook.com accounts should work too, choose the option that also
     includes **personal Microsoft accounts**, and set
     `DELEGATION_MS_AUTHORITY=common` (see step 3).
   - **Advanced settings → Allow public client flows:** set it to **Yes**.
     The sign-in uses a device code, which needs this.
   - Optional, but recommended: under **Platform configurations → Add a
     platform → Mobile and desktop applications**, tick
     `https://login.microsoftonline.com/common/oauth2/nativeclient`. This lets
     the admin-consent link in part 2 finish on a clean page.
   - Click **Save**.
2. **API permissions → Add a permission → Microsoft Graph → Delegated
   permissions.** Add each of these, then click **Add permissions**:
   - `User.Read`
   - `Mail.ReadWrite`
   - `Mail.Send`
   - `Calendars.ReadWrite`
   - `offline_access`
3. **Certificates & secrets:** nothing to add. The sign-in is a public-client
   flow, and Open Executive never stores a client secret in a person's file.

## 2. Each tenant's admin approves the app (once per tenant)

Most organizations only let an admin approve an app that reads mail. For each
tenant whose mailboxes will be connected, a Global Administrator, Cloud
Application Administrator or Application Administrator of **that** tenant
opens this link, signs in and clicks **Accept**:

```
https://login.microsoftonline.com/<TENANT>/adminconsent?client_id=<MS365_MCP_CLIENT_ID>
```

For `<TENANT>`, use the tenant's ID (a GUID) or its primary domain, such as
`acme.onmicrosoft.com` or `acme.com`. For `<MS365_MCP_CLIENT_ID>`, use the
app's Application (client) ID.

- If you skipped the optional redirect URI in part 1, the page may show an
  error *after* **Accept**. The approval is still recorded. You can check it
  in that tenant's **Enterprise applications**: open the app, then
  **Permissions**, which should list the five permissions as granted for the
  organization.
- Instead of the link, the admin can add the mailbox themselves (part 4) and
  tick **Consent on behalf of your organization** on Microsoft's approval
  screen.

If nobody has approved the app, adding a mailbox from that tenant ends with:
"That organization hasn't approved Open Executive yet. Ask its Microsoft 365
admin to approve it once (the setup guide has the link), then try again."

## 3. Environment variables

These go on the API service (Dokploy → the API app → **Environment**). None of
the existing names or paths change.

| Variable | Value | Notes |
|---|---|---|
| `MS365_MCP_CLIENT_ID` | the app's client ID | Already set if the Executive's own Outlook is connected. |
| `DELEGATION_MS_AUTHORITY` | `organizations` | **New and optional.** This is the default: any work or school tenant. Use `common` to also allow personal Outlook.com accounts, or a single tenant ID to allow only that tenant. It is separate from `MS365_MCP_TENANT_ID`, which may pin the Executive's own tenant. |
| `DELEGATION_GOOGLE_CREDENTIALS_DIR` | `/data/delegation_google` | Unchanged. Every mailbox's file lives here (0600). |
| `CALLER_ASSERTION_PUBLIC_KEYS` (API) and `CALLER_ASSERTION_PRIVATE_KEY` (UI) | from `scripts/make-caller-keys.py` | Needed on a server for **Add Microsoft account**, **Reconnect** and **Make default**, the same requirement as **Send** on a reply card. Without them those three answer "This needs signed sign-ins on this server". See `docs/auth.md`. |

The API must keep running as **one** worker (the Dockerfile's default). A
pending sign-in code is held in that process's memory only. A restart drops
it, and the person simply starts again.

Redeploy the API after changing variables. No migration is needed: an
existing single mailbox keeps working as it is and becomes the default.

## 4. Adding mailboxes (the person, from Settings)

1. Sign in to Open Executive as yourself.
2. In the left menu, open **Handled**, then click the **Your email** card.
   Right under **How far it goes as you**, find the **Mailboxes** card. It lists any mailbox already
   connected, the default first.
3. Click **Add Microsoft account**.
4. Optionally type a **Name** (for example `Acme`). Leave **Include its
   calendar** ticked to let it read that calendar and answer invites from it.
5. Click **Get a sign-in code**. The card shows a code, a **Copy** button, a
   link to `https://microsoft.com/devicelogin` and how long the code lasts
   (about 15 minutes).
6. Open the link in any browser (a phone works too), paste the code, and sign
   in to **the mailbox you want to add**, then approve the permissions.
7. Back in Open Executive, the card says **Connected <name>.** within a few
   seconds. Click **Done**. The new mailbox appears in the list.
8. Repeat for each mailbox.

Each row's **⋯** menu:

- **Make default:** new emails (and anything not tied to one mailbox) go
  from this one.
- **Rename:** change the name shown on cards and in chat.
- **Reconnect:** a fresh sign-in for that mailbox. It must be the same
  mailbox; signing in to a different one changes nothing.
- **Remove:** deletes that mailbox's saved sign-in from the server. Cards
  waiting from it can then no longer be sent.

A mailbox whose sign-in stops working shows **Needs reconnecting** in the
list. Home shows **Your mailbox <name> (<address>) needs reconnecting**, with
**Reconnect**.

If a sign-in doesn't finish, the card says why in plain words, with **Try
again**:

- the code expired;
- you cancelled;
- the organization hasn't approved the app (part 2);
- it was the Executive's own mailbox, which is refused;
- you signed in to a different mailbox than the one you were reconnecting.

## Using it

- **Inbox:** it checks every connected mailbox. Each reply card says which
  mailbox the email came to ("to Acme · brian@acme.com"), and its reply is
  drafted and sent from that mailbox only.
- **Chat:** it reads all mailboxes unless you name one: "search my Acme
  email for the lease", "write to Dana from Beta". New emails go from the
  default.
- **Calendar:** it reads every connected calendar. An invite is answered from
  the mailbox it arrived in. Its clash check covers all calendars, and if
  any calendar can't be read it waits for you instead of accepting on its own.
  Meetings the Executive books still go on its own calendar.

## Terminal alternative

`scripts/connect-own-outlook.py` still works. It now **adds** the mailbox you
sign in to, rather than replacing one, and takes `--label` to name it:

```bash
MS365_MCP_CLIENT_ID=<app id> MS365_MCP_TENANT_ID=organizations \
  uv run python scripts/connect-own-outlook.py --email you@example.com --calendar --label Acme
```

Copy the file it writes into `/data/delegation_google/` as before. No restart
is needed.

## What stays private

- Refresh tokens never leave the credential files on the API's volume. They
  never reach the browser or the model.
- The sign-in's device code never leaves the API process.
- Each mailbox's address is checked against Microsoft's directory on every
  use.
- Only the signed-in person can add, change or remove their own mailboxes.
  None of these actions is available to the model as a tool.
