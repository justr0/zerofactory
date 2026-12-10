// Desktop Plugin SDK host entry (built to desktop/plugin.js).
//
// The Hermes Desktop/Webapp runtime loader imports this ESM file uncompiled
// and calls `register(ctx)`; `react` and `@hermes/plugin-sdk` resolve to the
// host's live modules through the loader's shim map.
import React from "react";
import { ROUTES_AREA, SIDEBAR_NAV_AREA } from "@hermes/plugin-sdk";
import { bindDesktopSdk } from "./desktop-sdk.js";
import { ZeroFactoryKanbanApp } from "./App.jsx";

const STYLESHEET_HREF = "/dashboard-plugins/zerofactory/dist/style.css";
const STYLESHEET_SELECTOR = `link[rel="stylesheet"][href="${STYLESHEET_HREF}"]`;

function BoardRoute() {
  return <ZeroFactoryKanbanApp />;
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
      data: { path: "/zerofactory", label: "Zero Factory", codicon: "kanban" },
    });

    // Untracked DOM (the link a previous live copy added) survives disable
    // and every hot reload — replace it so exactly one link exists.
    document.querySelectorAll(STYLESHEET_SELECTOR).forEach((stale) => stale.remove());
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = STYLESHEET_HREF;
    document.head.appendChild(link);
    ctx.onDispose(() => link.remove());
  },
};
