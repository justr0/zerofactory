// Desktop Plugin SDK host entry (built to desktop/plugin.js).
//
// The Hermes Desktop/Webapp runtime loader imports this ESM file uncompiled
// and calls `register(ctx)`; `react` and `@hermes/plugin-sdk` resolve to the
// host's live modules through the loader's shim map.
import React from "react";
import { ROUTES_AREA, SIDEBAR_NAV_AREA } from "@hermes/plugin-sdk";
import { bindDesktopSdk } from "./desktop-sdk.js";
import { ZeroFactoryKanbanApp } from "./App.jsx";
// The compiled stylesheet text, embedded at build time. The Electron renderer
// is a file:// document, where the absolute link href below cannot resolve
// (file:///dashboard-plugins/... -> ERR_FILE_NOT_FOUND), so the board also
// carries its styles inline; on the gateway Webapp the same rules load twice
// identically (link + inline) and the @scope wrapper keeps them off the host.
import stylesheetText from "../dist/style.css?inline";

const STYLESHEET_HREF = "/dashboard-plugins/zerofactory/dist/style.css";
const STYLESHEET_SELECTOR = `link[rel="stylesheet"][href="${STYLESHEET_HREF}"]`;
const INLINE_STYLE_SELECTOR = "style[data-zerofactory-stylesheet]";

function BoardRoute() {
  return <ZeroFactoryKanbanApp hostLayout="desktop" />;
}

export default {
  id: "zerofactory",
  name: "Zero Factory",
  register(ctx) {
    bindDesktopSdk(ctx);

    ctx.register({
      id: "board-page",
      area: ROUTES_AREA,
      data: { path: "/zerofactory" },
      render: () => <BoardRoute />,
    });
    ctx.register({
      id: "board-nav",
      area: SIDEBAR_NAV_AREA,
      data: { path: "/zerofactory", label: "Zero Factory", codicon: "checklist" },
    });

    // Untracked DOM (elements a previous live copy added) survives disable
    // and every hot reload — replace them so exactly one link and one style
    // exist. The link is the spec'd path for HTTP hosts; the inline style is
    // what actually styles the board on the file:// Electron renderer.
    document.querySelectorAll(STYLESHEET_SELECTOR).forEach((stale) => stale.remove());
    document.querySelectorAll(INLINE_STYLE_SELECTOR).forEach((stale) => stale.remove());
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = STYLESHEET_HREF;
    document.head.appendChild(link);
    const style = document.createElement("style");
    style.dataset.zerofactoryStylesheet = "";
    style.textContent = stylesheetText;
    document.head.appendChild(style);
    ctx.onDispose(() => {
      link.remove();
      style.remove();
    });
  },
};
