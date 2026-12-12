function legacyBasePath() {
  return (typeof window !== "undefined" && window.__HERMES_BASE_PATH__)
    ? ("/" + String(window.__HERMES_BASE_PATH__).replace(/^\/|\/$/g, ""))
    : "";
}

// Hermes v1.0.0 sessionRoute() is `/<encoded-session-id>?profile=...`
// (apps/desktop/src/app/routes.ts:256-277); its SDK exposes host.navigate for
// hash-route navigation (apps/desktop/src/sdk/index.ts:630-642).
export function createChatLink(sessionId, agentRole, navigate, basePath = legacyBasePath()) {
  if (!sessionId) return null;

  const encodedSessionId = encodeURIComponent(sessionId);
  if (typeof navigate === "function") {
    const query = agentRole ? "?" + new URLSearchParams({ profile: agentRole }).toString() : "";
    const href = "/" + encodedSessionId + query;
    return {
      href,
      onClick: (event) => {
        event.preventDefault();
        navigate(href);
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
