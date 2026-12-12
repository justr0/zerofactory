function legacyBasePath() {
  return (typeof window !== "undefined" && window.__HERMES_BASE_PATH__)
    ? ("/" + String(window.__HERMES_BASE_PATH__).replace(/^\/|\/$/g, ""))
    : "";
}

// Hermes v1.0.0 sessionRoute() is `/<encoded-session-id>?profile=...`
// (apps/desktop/src/app/routes.ts:256-277). The renderer uses HashRouter, so
// native links need `#` while host.navigate receives the bare route
// (apps/desktop/src/sdk/index.ts:630-642).
export function createChatLink(sessionId, agentRole, navigate, basePath = legacyBasePath()) {
  if (!sessionId) return null;

  const encodedSessionId = encodeURIComponent(sessionId);
  if (typeof navigate === "function") {
    const query = agentRole ? "?" + new URLSearchParams({ profile: agentRole }).toString() : "";
    const destination = "/" + encodedSessionId + query;
    return {
      href: "#" + destination,
      onClick: (event) => {
        event.preventDefault();
        navigate(destination);
      }
    };
  }

  const profile = agentRole ? "&profile=" + encodeURIComponent(agentRole) : "";
  return {
    href: (basePath || "") + "/chat?resume=" + encodedSessionId + profile,
    target: "_blank",
    rel: "noreferrer"
  };
}
