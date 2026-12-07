// REMAP: several own mailboxes (src/lib/mailboxes.ts).
import assert from "node:assert/strict";
import test from "node:test";
import {
  cardAccountLine,
  cleanLabel,
  countdown,
  isFinished,
  mailboxName,
  outcome,
  safeSignInLink,
  secondsLeft,
  withExpiry,
} from "../src/lib/mailboxes.ts";

const NOW = Date.parse("2026-12-07T12:00:00Z");
const pending = {
  state: "pending",
  message: "Open the link",
  user_code: "ABCD-EFGH",
  verification_uri: "https://microsoft.com/devicelogin",
  expires_at: "2026-12-07T12:15:00Z",
};

test("a pending sign-in keeps being asked about; any other state stops", () => {
  assert.equal(isFinished(null), false);
  assert.equal(isFinished(pending), false);
  for (const state of ["connected", "expired", "declined", "consent_needed", "wrong_account", "failed", "none"]) {
    assert.equal(isFinished({ state, message: "" }), true, state);
  }
});

test("the code counts down and expires on screen", () => {
  assert.equal(secondsLeft(pending, NOW), 900);
  assert.equal(countdown(900), "15:00");
  assert.equal(countdown(9), "0:09");
  assert.equal(withExpiry(pending, NOW), pending);
  const later = Date.parse("2026-12-07T12:15:01Z");
  assert.equal(secondsLeft(pending, later), 0);
  assert.equal(withExpiry(pending, later).state, "expired");
  assert.equal(secondsLeft({ state: "connected", message: "" }, NOW), 0);
});

test("a finished sign-in says how it went in plain words", () => {
  assert.equal(outcome(pending), null);
  assert.equal(outcome({ state: "none", message: "" }), null);
  assert.deepEqual(outcome({ state: "connected", message: "Connected Acme." }), { tone: "ok", text: "Connected Acme." });
  assert.equal(outcome({ state: "declined", message: "Cancelled." }).tone, "problem");
  assert.equal(outcome({ state: "failed", message: "" }).text, "The sign-in didn't finish. Try again.");
});

test("names and card lines", () => {
  assert.equal(mailboxName({ label: " Acme ", address: "b@acme.com" }), "Acme");
  assert.equal(mailboxName({ label: "", address: "b@acme.com" }), "b@acme.com");
  assert.equal(cardAccountLine("Acme", "b@acme.com"), "to Acme · b@acme.com");
  assert.equal(cardAccountLine("", "b@acme.com"), "to b@acme.com");
  assert.equal(cardAccountLine("", ""), "");
  assert.equal(cardAccountLine(undefined, undefined), "");
});

test("labels are trimmed and kept short", () => {
  assert.equal(cleanLabel("  Acme   Ltd  "), "Acme Ltd");
  assert.equal(cleanLabel("x".repeat(60)).length, 40);
});

test("only Microsoft's own https sign-in page is linked", () => {
  assert.equal(safeSignInLink("https://microsoft.com/devicelogin"), "https://microsoft.com/devicelogin");
  assert.equal(safeSignInLink("https://login.microsoftonline.com/common/oauth2/deviceauth"),
    "https://login.microsoftonline.com/common/oauth2/deviceauth");
  for (const bad of ["http://microsoft.com/devicelogin", "https://evil.example/devicelogin",
    "https://microsoft.com.evil.example/", "javascript:alert(1)", "", undefined]) {
    assert.equal(safeSignInLink(bad), "https://microsoft.com/devicelogin", String(bad));
  }
});
