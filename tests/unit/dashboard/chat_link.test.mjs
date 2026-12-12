import assert from "node:assert/strict";
import test from "node:test";
import { createChatLink } from "../../../dashboard/src/host/chatLink.mjs";

const sessionId = "session/42?run#1";
const profile = "zf builder";
const encodedId = encodeURIComponent(sessionId);
const encodedProfile = encodeURIComponent(profile);

test("legacy and standalone links preserve the legacy chat URL", () => {
  delete globalThis.window;
  const legacy = createChatLink(sessionId, profile, null);
  assert.equal(legacy.href, `/chat?resume=${encodedId}&profile=${encodedProfile}`);
  assert.equal(legacy.target, "_blank");
  assert.equal(legacy.rel, "noreferrer");

  // Standalone has no Hermes base path and keeps the same legacy URL.
  assert.equal(createChatLink(sessionId, profile, null).href, legacy.href);
});

test("legacy links preserve the Hermes base path", () => {
  globalThis.window = { __HERMES_BASE_PATH__: "/zerofactory/" };
  const prefixed = createChatLink(sessionId, profile, null);
  assert.equal(prefixed.href, `/zerofactory/chat?resume=${encodedId}&profile=${encodedProfile}`);
  delete globalThis.window;
});

test("Desktop links navigate to the encoded session route with its profile", () => {
  delete globalThis.window;
  let destination = null;
  const desktop = createChatLink(sessionId, profile, (path) => { destination = path; });
  const expectedRoute = `/${encodedId}?${new URLSearchParams({ profile }).toString()}`;
  assert.equal(desktop.href, expectedRoute);

  let prevented = false;
  desktop.onClick({ preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(destination, expectedRoute);
});

test("empty session ids keep the no-link fallback", () => {
  assert.equal(createChatLink("", profile, null), null);
  assert.equal(createChatLink(null, profile, () => {}), null);
});
