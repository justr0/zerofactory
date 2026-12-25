import assert from "node:assert/strict";
import test from "node:test";

import { registerModal } from "../dashboard/src/components/modalStack.mjs";

function createDocument(overflow = "") {
  let nextPosition = 0;
  return Object.assign(new EventTarget(), {
    body: { style: { overflow } },
    createBackdrop() {
      return {
        ownerDocument: this,
        isConnected: true,
        position: nextPosition++,
        DOCUMENT_POSITION_PRECEDING: 2,
        DOCUMENT_POSITION_FOLLOWING: 4,
        compareDocumentPosition(other) {
          if (this === other) return 0;
          return this.position < other.position
            ? this.DOCUMENT_POSITION_FOLLOWING
            : this.DOCUMENT_POSITION_PRECEDING;
        },
      };
    },
  });
}

function press(ownerDocument, key = "Escape", { repeat = false } = {}) {
  const event = Object.assign(new Event("keydown", { cancelable: true }), {
    key,
    repeat,
  });
  ownerDocument.dispatchEvent(event);
  return event;
}

function open(backdrop, dismissed, name) {
  const modal = registerModal(backdrop, () => {
    dismissed.push(name);
    modal.unregister();
  });
  return modal;
}

test("nested Escape dismisses in LIFO order and ignores held-key repeats", () => {
  const ownerDocument = createDocument();
  const { style } = ownerDocument.body;
  const dismissed = [];
  open(ownerDocument.createBackdrop(), dismissed, "edit");
  open(ownerDocument.createBackdrop(), dismissed, "confirmation");
  assert.equal(style.overflow, "hidden");

  press(ownerDocument);
  assert.deepEqual(dismissed, ["confirmation"]);
  assert.equal(style.overflow, "hidden");

  press(ownerDocument, "Escape", { repeat: true });
  assert.deepEqual(dismissed, ["confirmation"]);
  assert.equal(style.overflow, "hidden");

  press(ownerDocument);
  assert.deepEqual(dismissed, ["confirmation", "edit"]);
  assert.equal(style.overflow, "");
});

test("only the top backdrop can dismiss its modal", () => {
  const ownerDocument = createDocument();
  const dismissed = [];
  const lower = open(ownerDocument.createBackdrop(), dismissed, "edit");
  const upper = open(ownerDocument.createBackdrop(), dismissed, "confirmation");

  lower.dismiss();
  assert.deepEqual(dismissed, []);
  upper.dismiss();
  assert.deepEqual(dismissed, ["confirmation"]);
  upper.dismiss();
  assert.deepEqual(dismissed, ["confirmation"]);
  lower.dismiss();
  assert.deepEqual(dismissed, ["confirmation", "edit"]);
});

test("the last DOM backdrop wins over the last registered backdrop", () => {
  const ownerDocument = createDocument("auto");
  const taskBackdrop = ownerDocument.createBackdrop();
  const settingsBackdrop = ownerDocument.createBackdrop();
  const dismissed = [];
  open(settingsBackdrop, dismissed, "settings");
  const task = open(taskBackdrop, dismissed, "task");

  task.dismiss();
  assert.deepEqual(dismissed, []);
  press(ownerDocument);
  assert.deepEqual(dismissed, ["settings"]);
  assert.equal(ownerDocument.body.style.overflow, "hidden");

  task.dismiss();
  assert.deepEqual(dismissed, ["settings", "task"]);
  assert.equal(ownerDocument.body.style.overflow, "auto");
});

test("removing a lower modal keeps the original overflow lease alive", () => {
  const ownerDocument = createDocument("scroll");
  const { style } = ownerDocument.body;
  const dismissed = [];
  const lower = open(ownerDocument.createBackdrop(), dismissed, "edit");
  open(ownerDocument.createBackdrop(), dismissed, "confirmation");

  lower.unregister();
  lower.unregister();
  assert.deepEqual(dismissed, []);
  assert.equal(style.overflow, "hidden");

  press(ownerDocument);
  assert.deepEqual(dismissed, ["confirmation"]);
  assert.equal(style.overflow, "scroll");
});

test("a single dialog dismisses on Escape without intercepting other keys", () => {
  const ownerDocument = createDocument();
  const dismissed = [];
  open(ownerDocument.createBackdrop(), dismissed, "edit");

  assert.equal(press(ownerDocument, "Enter").defaultPrevented, false);
  assert.deepEqual(dismissed, []);
  assert.equal(ownerDocument.body.style.overflow, "hidden");

  press(ownerDocument);
  press(ownerDocument);
  assert.deepEqual(dismissed, ["edit"]);
  assert.equal(ownerDocument.body.style.overflow, "");
});

test("Escape and scroll locking stay within the owning document", () => {
  const first = createDocument("auto");
  const second = createDocument("scroll");
  const dismissed = [];
  open(first.createBackdrop(), dismissed, "first");
  open(second.createBackdrop(), dismissed, "second");

  press(first);
  assert.deepEqual(dismissed, ["first"]);
  assert.equal(first.body.style.overflow, "auto");
  assert.equal(second.body.style.overflow, "hidden");

  press(second);
  assert.deepEqual(dismissed, ["first", "second"]);
  assert.equal(second.body.style.overflow, "scroll");
});
