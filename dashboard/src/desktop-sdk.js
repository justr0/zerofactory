// Desktop Plugin SDK binding (selected by vite.desktop.config.mjs).
//
// On the Webapp/Desktop host `window.__HERMES_PLUGIN_SDK__` is the Desktop
// plugin SDK namespace, and it is captured during module evaluation — before
// `register(ctx)` runs. So unlike `sdk.js`, this module does not read the
// global: `fetchJSON` is bound to `ctx.rest` inside `register(ctx)`.
import * as pluginSdk from "@hermes/plugin-sdk";
import { API_BASE } from "./constants.js";

const host = pluginSdk.host;

export const navigate = host?.navigate;
export const getRequestConnectionId = () =>
  // Plugin REST uses the focused session's owner before ambient gateway scope.
  host?.state?.focusedSessionOwner?.get()?.connectionId || host?.activeConnectionId?.() || null;

let rest = null;

export function bindDesktopSdk(ctx) {
  rest = ctx.rest;
}

// `ctx.rest` paths are relative to /api/plugins/<id>; call sites still pass
// the full dashboard URL, so strip the namespace prefix.
const stripApiBase = (url) =>
  typeof url === "string" && url.startsWith(API_BASE) ? url.slice(API_BASE.length) : url;

// Conventional phrases from Node's http.STATUS_CODES for non-2xx responses
// that can fail a REST request. Keep the renderer free of Node dependencies.
const HTTP_REASONS = {
  300: "Multiple Choices",
  301: "Moved Permanently",
  302: "Found",
  303: "See Other",
  304: "Not Modified",
  305: "Use Proxy",
  307: "Temporary Redirect",
  308: "Permanent Redirect",
  400: "Bad Request",
  401: "Unauthorized",
  402: "Payment Required",
  403: "Forbidden",
  404: "Not Found",
  405: "Method Not Allowed",
  406: "Not Acceptable",
  407: "Proxy Authentication Required",
  408: "Request Timeout",
  409: "Conflict",
  410: "Gone",
  411: "Length Required",
  412: "Precondition Failed",
  413: "Payload Too Large",
  414: "URI Too Long",
  415: "Unsupported Media Type",
  416: "Range Not Satisfiable",
  417: "Expectation Failed",
  418: "I'm a Teapot",
  421: "Misdirected Request",
  422: "Unprocessable Entity",
  423: "Locked",
  424: "Failed Dependency",
  425: "Too Early",
  426: "Upgrade Required",
  428: "Precondition Required",
  429: "Too Many Requests",
  431: "Request Header Fields Too Large",
  451: "Unavailable For Legal Reasons",
  500: "Internal Server Error",
  501: "Not Implemented",
  502: "Bad Gateway",
  503: "Service Unavailable",
  504: "Gateway Timeout",
  505: "HTTP Version Not Supported",
  506: "Variant Also Negotiates",
  507: "Insufficient Storage",
  508: "Loop Detected",
  509: "Bandwidth Limit Exceeded",
  510: "Not Extended",
  511: "Network Authentication Required",
};

const restErrorMessage = (error) => {
  // Webapp's BrowserApiError carries response fields. Electron's IPC wrapper
  // preserves only the "<status>: <body>" message, not the reason phrase.
  let { status, body, statusText } = error ?? {};
  if (!Number.isInteger(status) || typeof body !== "string") {
    const message = error?.message || String(error);
    const unwrapped = message.replace(/^Error invoking remote method 'hermes:api': Error: /, "");
    const prefix = /^(\d{3}):\s*/.exec(unwrapped);
    if (!prefix) return unwrapped;
    status = Number(prefix[1]);
    body = unwrapped.slice(prefix[0].length);
    statusText = "";
  }

  // Match the other dashboard hosts: detail, then error, then the HTTP reason.
  if (body.trimStart().startsWith("{")) {
    try {
      const data = JSON.parse(body);
      const detail = data.detail || data.error;
      if (detail) return String(detail);
    } catch {
      // Invalid JSON is not a user-facing API message.
    }
  }
  return statusText || HTTP_REASONS[status] || `HTTP ${status}`;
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
      timeoutMs: options.timeoutMs,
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
