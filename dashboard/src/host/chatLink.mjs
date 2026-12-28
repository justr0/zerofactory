import { navigate } from "../sdk.js";

export function chatLink({ sessionId, profile, connectionId, legacyProfile = profile }) {
  if (!sessionId) return null;
  const sid = encodeURIComponent(sessionId);

  if (navigate) {
    const params = new URLSearchParams();
    const connection = connectionId?.trim();
    const sessionProfile = profile?.trim();
    if (connection && connection !== "local") {
      params.set("connection", connection);
      params.set("profile", sessionProfile || "default");
    } else if (sessionProfile) {
      params.set("profile", sessionProfile);
    }
    const route = `/${sid}${params.size ? `?${params}` : ""}`;
    return {
      href: `#${route}`,
      onClick(event) {
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        navigate(route);
      },
    };
  }

  const basePath = typeof window === "undefined" ? null : window.__HERMES_BASE_PATH__;
  if (typeof basePath !== "string") return null;
  const prefix = basePath ? `/${basePath.replace(/^\/|\/$/g, "")}` : "";
  const profileQuery = legacyProfile ? `&profile=${encodeURIComponent(legacyProfile)}` : "";
  return { href: `${prefix}/chat?resume=${sid}${profileQuery}` };
}
