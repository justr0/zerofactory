// Desktop Plugin SDK binding (selected by vite.desktop.config.mjs).
//
// On the Webapp/Desktop host `window.__HERMES_PLUGIN_SDK__` is the Desktop
// plugin SDK namespace, and it is captured during module evaluation — before
// `register(ctx)` runs. So unlike `sdk.js`, this module does not read the
// global: `fetchJSON` is bound to `ctx.rest` inside `register(ctx)`.
import { API_BASE } from "./constants.js";
import { host } from "@hermes/plugin-sdk";

let rest = null;

export function bindDesktopSdk(ctx) {
  rest = ctx.rest;
}

// `ctx.rest` paths are relative to /api/plugins/<id>; call sites still pass
// the full dashboard URL, so strip the namespace prefix.
const stripApiBase = (url) =>
  typeof url === "string" && url.startsWith(API_BASE) ? url.slice(API_BASE.length) : url;

// The desktop REST door rejects with `Error("<status>: <body text>")`. Keep
// the dashboard hosts' error contract (standalone.jsx throws the server's
// `detail || error || statusText`). On Hermes Desktop the rejection arrives
// wrapped by ipcRenderer as `Error invoking remote method 'hermes:api':
// Error: <status>: <body>`, so strip that wrapper before parsing the status
// prefix (the app's own error-page-text.ts does the same).
const restErrorMessage = (error) => {
  const message = error instanceof Error && error.message ? error.message : String(error);
  const unwrapped = message.replace(
    /^Error invoking remote method '[^']+': Error: /,
    ""
  );
  const body = unwrapped.replace(/^\d{3}:\s*/, "");
  if (body.startsWith("{")) {
    try {
      const data = JSON.parse(body);
      if (data && typeof data === "object" && (data.detail || data.error)) {
        return String(data.detail || data.error);
      }
    } catch {
      // Not a JSON body: fall through to the transport text.
    }
  }
  return body || message;
};

export const fetchJSON = async (url, options = {}) => {
  if (!rest) {
    throw new Error(
      "Zero Factory desktop SDK is not bound yet; register(ctx) must run first."
    );
  }
  try {
    return await rest(stripApiBase(url), {
      method: options.method,
      // ctx.rest serializes `body` itself (both transports run
      // JSON.stringify(request.body)), while call sites hand us an already
      // JSON.stringify'd string. Hand the object back so the wire body is
      // not a double-encoded string literal ("Input should be a valid
      // dictionary or object to extract fields from").
      body: options.body === undefined ? undefined : JSON.parse(options.body),
    });
  } catch (error) {
    throw new Error(restErrorMessage(error));
  }
};

// No host utils on Desktop; formatters.js falls back to its local helpers the
// same way the standalone host does.
export const utils = {};

// Delegate SPA navigation to the Desktop/Webapp renderer instead of loading a
// legacy /chat page that those hosts do not serve.
export const navigate = (path) => host.navigate(path);
