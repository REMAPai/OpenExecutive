// REMAP: several own mailboxes for Act as me (Settings → Act as me →
// Mailboxes). Pure helpers for MailboxesCard, tested by
// scripts/mailboxes.test.mjs.

export type ConnectStateName =
  | "none"
  | "pending"
  | "connected"
  | "expired"
  | "declined"
  | "consent_needed"
  | "wrong_account"
  | "not_allowed"
  | "failed";

export interface ConnectStatus {
  state: ConnectStateName | string;
  message: string;
  user_code?: string;
  verification_uri?: string;
  expires_at?: string;
  mailbox?: string;
  account_id?: string;
}

export interface MailboxAccount {
  id: string;
  address: string;
  label: string;
  provider: "microsoft" | "google" | string;
  tenant: string;
  calendar: boolean;
  default: boolean;
  connected_at: string;
  status: "ok" | "needs_reconnect" | string;
}

/** How often the card asks whether the sign-in finished. */
export const CONNECT_POLL_MS = 3000;

/** A sign-in that is over, one way or another: stop asking. */
export function isFinished(status: ConnectStatus | null): boolean {
  return status !== null && status.state !== "pending";
}

/** Whole seconds left on a pending code (0 once it ran out or with no expiry). */
export function secondsLeft(status: ConnectStatus | null, now: number): number {
  if (!status || status.state !== "pending" || !status.expires_at) return 0;
  const until = Date.parse(status.expires_at);
  if (Number.isNaN(until)) return 0;
  return Math.max(0, Math.floor((until - now) / 1000));
}

/** "14:05" left on the code, or "0:09". */
export function countdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** The pending status, as expired once its code ran out on this screen. */
export function withExpiry(status: ConnectStatus | null, now: number): ConnectStatus | null {
  if (status?.state === "pending" && status.expires_at && secondsLeft(status, now) === 0) {
    return { state: "expired", message: EXPIRED_MESSAGE };
  }
  return status;
}

export const EXPIRED_MESSAGE = "The code expired before the sign-in finished. Start again to get a new one.";

/** What the card says about a finished sign-in: good news or a problem. */
export function outcome(status: ConnectStatus | null): { tone: "ok" | "problem"; text: string } | null {
  if (!status || status.state === "none" || status.state === "pending") return null;
  if (status.state === "connected") {
    return { tone: "ok", text: status.message || `Connected ${status.mailbox ?? ""}.`.trim() };
  }
  return { tone: "problem", text: status.message || "The sign-in didn't finish. Try again." };
}

/** A mailbox's name on screen: its label, else its address. */
export function mailboxName(box: Pick<MailboxAccount, "label" | "address">): string {
  return box.label.trim() || box.address;
}

/** "to Acme · brian@acme.com" for a card, or "" when it says nothing new. */
export function cardAccountLine(label?: string, address?: string): string {
  const name = (label ?? "").trim();
  const where = (address ?? "").trim();
  if (!name && !where) return "";
  if (name && where && name.toLowerCase() !== where.toLowerCase()) return `to ${name} · ${where}`;
  return `to ${name || where}`;
}

/** The label typed in: trimmed, inner spaces collapsed, at most 40 characters. */
export function cleanLabel(text: string): string {
  return text.replace(/\s+/g, " ").trim().slice(0, 40);
}

/** Only an https link at Microsoft's own sign-in pages is shown as a link. */
export function safeSignInLink(uri: string | undefined): string {
  const fallback = "https://microsoft.com/devicelogin";
  if (!uri) return fallback;
  try {
    const url = new URL(uri);
    const host = url.hostname.toLowerCase();
    const ours =
      host === "microsoft.com" ||
      host.endsWith(".microsoft.com") ||
      host === "microsoftonline.com" ||
      host.endsWith(".microsoftonline.com");
    return url.protocol === "https:" && ours ? url.toString() : fallback;
  } catch {
    return fallback;
  }
}
