"use client";

// REMAP: Settings → Act as me → Mailboxes. Every mailbox of the signed-in
// person (Microsoft 365, across tenants; a Gmail one connected from the
// terminal is listed too), the default first: add one with a Microsoft
// sign-in code, make one the default, rename, reconnect or remove one.
// The API acts only on the caller's own mailboxes; no token reaches here.

import { useEffect, useRef, useState } from "react";

import SettingsCard from "@/components/settings/SettingsCard";
import Button from "@/components/ui/Button";
import OverflowMenu from "@/components/ui/OverflowMenu";
import {
  cancelMailboxConnect,
  getDelegation,
  getMailboxConnect,
  removeMailbox,
  renameMailbox,
  setDefaultMailbox,
  startMailboxConnect,
  type DelegationSettings,
} from "@/lib/api";
import {
  CONNECT_POLL_MS,
  cleanLabel,
  countdown,
  mailboxName,
  outcome,
  safeSignInLink,
  secondsLeft,
  withExpiry,
  type ConnectStatus,
  type MailboxAccount,
} from "@/lib/mailboxes";

function connectedOn(iso: string): string {
  const when = Date.parse(iso);
  return Number.isNaN(when) ? "" : new Date(when).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

export default function MailboxesCard({
  settings,
  onSettings,
}: {
  settings: DelegationSettings;
  onSettings: (next: DelegationSettings) => void;
}) {
  const boxes = settings.mailboxes ?? [];
  const [adding, setAdding] = useState(false);
  const [reconnecting, setReconnecting] = useState<MailboxAccount | null>(null);
  const [label, setLabel] = useState("");
  const [calendar, setCalendar] = useState(true);
  const [status, setStatus] = useState<ConnectStatus | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [renameText, setRenameText] = useState("");
  const [removing, setRemoving] = useState<MailboxAccount | null>(null);
  const [copied, setCopied] = useState(false);
  const refreshed = useRef(false);

  const shown = withExpiry(status, now);
  const waiting = shown?.state === "pending";

  // While a code waits: tick the countdown, and ask the API how it went.
  useEffect(() => {
    if (!waiting) return;
    const tick = setInterval(() => setNow(Date.now()), 1000);
    const poll = setInterval(() => {
      getMailboxConnect()
        .then((next) => setStatus(next))
        .catch(() => {
          // Keep the code on screen; the next poll tries again.
        });
    }, CONNECT_POLL_MS);
    return () => {
      clearInterval(tick);
      clearInterval(poll);
    };
  }, [waiting]);

  // Once it connected, show the new list.
  useEffect(() => {
    if (shown?.state !== "connected" || refreshed.current) return;
    refreshed.current = true;
    getDelegation()
      .then((next) => {
        if (next) onSettings(next);
      })
      .catch(() => {});
  }, [shown?.state, onSettings]);

  const run = async (work: () => Promise<DelegationSettings>) => {
    setBusy(true);
    setError(null);
    try {
      onSettings(await work());
    } catch (e) {
      setError(e instanceof Error ? e.message : "That didn't work. Try again.");
    } finally {
      setBusy(false);
    }
  };

  const start = async (account?: MailboxAccount) => {
    setBusy(true);
    setError(null);
    setCopied(false);
    refreshed.current = false;
    try {
      const next = await startMailboxConnect(
        account ? { account_id: account.id, calendar: account.calendar } : { label: cleanLabel(label), calendar },
      );
      setNow(Date.now());
      setStatus(next);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't start the sign-in.");
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    try {
      await cancelMailboxConnect();
    } catch {
      // Gone already; close the panel anyway.
    }
    close();
  };

  const close = () => {
    setAdding(false);
    setReconnecting(null);
    setStatus(null);
    setLabel("");
    setCalendar(true);
    setError(null);
  };

  const copy = async (code: string) => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  const result = outcome(shown);
  const panelOpen = adding || reconnecting !== null;

  return (
    <SettingsCard
      title="Mailboxes"
      description="Each mailbox it reads, drafts and sends in as you. Replies go from the mailbox the email reached; new emails go from the default."
    >
      {boxes.length === 0 ? (
        <p className="text-sm text-fg-muted">No mailbox connected yet.</p>
      ) : (
        <ul className="divide-y divide-line rounded-xl border border-line">
          {boxes.map((box) => (
            <li key={box.id} className="flex items-start gap-3 px-4 py-3">
              <span
                className={`mt-2 h-2 w-2 flex-none rounded-full ${box.status === "ok" ? "bg-emerald-500" : "bg-amber-500"}`}
                aria-hidden="true"
              />
              <div className="min-w-0 flex-1">
                {renaming === box.id ? (
                  <form
                    className="flex flex-wrap items-center gap-2"
                    onSubmit={(e) => {
                      e.preventDefault();
                      void run(() => renameMailbox(box.id, cleanLabel(renameText))).then(() => setRenaming(null));
                    }}
                  >
                    <input
                      autoFocus
                      value={renameText}
                      maxLength={40}
                      onChange={(e) => setRenameText(e.target.value)}
                      aria-label={`Name for ${box.address}`}
                      className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-surface px-3 text-sm text-fg"
                    />
                    <Button size="sm" variant="primary" type="submit" disabled={busy}>
                      Save
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setRenaming(null)}>
                      Cancel
                    </Button>
                  </form>
                ) : (
                  <p className="flex flex-wrap items-baseline gap-x-2 text-[15px] text-fg">
                    <span className="font-semibold break-words">{mailboxName(box)}</span>
                    {box.label && <span className="text-sm text-fg-muted break-all">{box.address}</span>}
                    {box.default && (
                      <span className="rounded-full bg-accent/10 px-2 py-0.5 text-xs font-medium text-accent">Default</span>
                    )}
                  </p>
                )}
                <p className="mt-0.5 text-sm text-fg-muted">
                  {box.provider === "microsoft" ? "Outlook" : "Gmail"}
                  {box.calendar ? " · Calendar" : " · No calendar"}
                  {connectedOn(box.connected_at) && ` · Connected ${connectedOn(box.connected_at)}`}
                  {box.status !== "ok" && <span className="font-medium text-amber-700 dark:text-amber-300"> · Needs reconnecting</span>}
                </p>
              </div>
              <OverflowMenu
                size="sm"
                label={`More for ${mailboxName(box)}`}
                items={[
                  ...(box.default
                    ? []
                    : [{ label: "Make default", disabled: busy, onSelect: () => void run(() => setDefaultMailbox(box.id)) }]),
                  {
                    label: "Rename",
                    onSelect: () => {
                      setRenameText(box.label);
                      setRenaming(box.id);
                    },
                  },
                  ...(box.provider === "microsoft"
                    ? [{
                        label: "Reconnect",
                        disabled: busy || panelOpen,
                        onSelect: () => {
                          setReconnecting(box);
                          void start(box);
                        },
                      }]
                    : []),
                  { label: "Remove", danger: true, onSelect: () => setRemoving(box) },
                ]}
              />
            </li>
          ))}
        </ul>
      )}

      {removing && (
        <div className="mt-3 rounded-xl border border-line px-4 py-3" role="alertdialog" aria-label="Remove mailbox">
          <p className="text-[15px] text-fg">
            Remove <span className="font-semibold">{mailboxName(removing)}</span>? Its saved sign-in is deleted from this
            server, and cards waiting from it can&apos;t be sent.
          </p>
          <div className="mt-3 flex gap-2">
            <Button
              variant="danger"
              size="sm"
              disabled={busy}
              onClick={() => void run(() => removeMailbox(removing.id)).then(() => setRemoving(null))}
            >
              Remove
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setRemoving(null)}>
              Keep it
            </Button>
          </div>
        </div>
      )}

      {!panelOpen ? (
        <div className="mt-4">
          <Button variant="secondary" onClick={() => setAdding(true)}>
            Add Microsoft account
          </Button>
        </div>
      ) : (
        <div className="mt-4 rounded-xl border border-line px-4 py-4">
          {reconnecting && (
            <p className="text-[15px] font-semibold text-fg">Reconnect {mailboxName(reconnecting)}</p>
          )}
          {adding && !shown && (
            <div className="space-y-3">
              <label className="block text-sm text-fg-muted">
                Name (optional)
                <input
                  value={label}
                  maxLength={40}
                  onChange={(e) => setLabel(e.target.value)}
                  placeholder="e.g. Acme"
                  className="mt-1 block h-10 w-full rounded-lg border border-line bg-surface px-3 text-[15px] text-fg"
                />
              </label>
              <label className="flex cursor-pointer items-center gap-2 text-sm text-fg">
                <input
                  type="checkbox"
                  checked={calendar}
                  onChange={(e) => setCalendar(e.target.checked)}
                  className="h-4 w-4 accent-indigo-500"
                />
                Include its calendar
              </label>
              <div className="flex gap-2">
                <Button variant="primary" disabled={busy} onClick={() => void start()}>
                  {busy ? "Starting…" : "Get a sign-in code"}
                </Button>
                <Button variant="ghost" onClick={close}>
                  Cancel
                </Button>
              </div>
            </div>
          )}

          {waiting && shown && (
            <div className="space-y-3">
              <p className="text-sm text-fg-muted">
                Open the link, enter this code, and sign in to the mailbox you want
                {reconnecting ? " to reconnect" : " to add"}. Any browser works.
              </p>
              <div className="flex flex-wrap items-center gap-3">
                <code className="rounded-lg border border-line bg-surface px-3 py-2 font-mono text-lg tracking-widest text-fg">
                  {shown.user_code}
                </code>
                <Button size="sm" onClick={() => void copy(shown.user_code ?? "")}>
                  {copied ? "Copied" : "Copy"}
                </Button>
              </div>
              <a
                href={safeSignInLink(shown.verification_uri)}
                target="_blank"
                rel="noopener noreferrer"
                className="text-sm font-medium text-accent hover:underline break-all"
              >
                {safeSignInLink(shown.verification_uri)}
              </a>
              <p className="text-sm text-fg-subtle tabular-nums">
                Waiting for you to sign in… the code works for {countdown(secondsLeft(shown, now))} more.
              </p>
              <Button variant="ghost" size="sm" onClick={() => void cancel()}>
                Cancel
              </Button>
            </div>
          )}

          {result && (
            <div className="space-y-3">
              <p className={`text-[15px] ${result.tone === "ok" ? "text-fg" : "text-amber-700 dark:text-amber-300"}`}>
                {result.text}
              </p>
              <div className="flex gap-2">
                {result.tone === "problem" && (
                  <Button
                    variant="primary"
                    disabled={busy}
                    onClick={() => {
                      setStatus(null);
                      void start(reconnecting ?? undefined);
                    }}
                  >
                    Try again
                  </Button>
                )}
                <Button variant={result.tone === "ok" ? "primary" : "ghost"} onClick={close}>
                  Done
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      {error && <p className="mt-3 text-sm text-red-500">{error}</p>}
    </SettingsCard>
  );
}
