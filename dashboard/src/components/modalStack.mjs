const documentStacks = new WeakMap();

function topModal(modals) {
  let top;
  // Equal-z backdrops in the shared stacking layer paint in DOM order.
  for (const modal of modals) {
    const { backdrop } = modal;
    if (!backdrop.isConnected) continue;
    if (
      !top ||
      (top.backdrop.compareDocumentPosition(backdrop) & backdrop.DOCUMENT_POSITION_FOLLOWING)
    ) {
      top = modal;
    }
  }
  return top;
}

export function registerModal(backdrop, onDismiss) {
  const { ownerDocument } = backdrop;
  let state = documentStacks.get(ownerDocument);
  if (!state) {
    const modals = new Set();
    const style = ownerDocument.body.style;
    const previousOverflow = style.overflow;
    const handleKeyDown = (event) => {
      if (event.key === "Escape" && !event.repeat) {
        const dismiss = topModal(modals)?.onDismiss;
        dismiss?.();
      }
    };

    style.overflow = "hidden";
    ownerDocument.addEventListener("keydown", handleKeyDown);
    state = {
      modals,
      release() {
        ownerDocument.removeEventListener("keydown", handleKeyDown);
        style.overflow = previousOverflow;
        documentStacks.delete(ownerDocument);
      },
    };
    documentStacks.set(ownerDocument, state);
  }

  const { modals, release } = state;
  const modal = { backdrop, onDismiss };
  modals.add(modal);

  return {
    dismiss() {
      if (topModal(modals) === modal) onDismiss();
    },
    unregister() {
      if (modals.delete(modal) && modals.size === 0) release();
    },
  };
}
