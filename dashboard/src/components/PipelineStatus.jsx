import React from "react";
import { STAGE_META } from "../constants.js";

const UNCONFIRMED = { key: "unknown", label: "Status unconfirmed", next_action: "Refresh the task status." };
const CHECK_PR = { key: "check_pr", label: "Check PR", next_action: "Check the PR on GitHub." };

export function usePipelineStatus(task) {
  const status = task?.pipeline_status;
  const { valid_until: validUntil, observed_at: observedAt } = status || UNCONFIRMED;
  const requestedAt = task?.pipelineStatusRequestedAt;
  // Start the server's remaining lifetime at request start so network delay
  // can only shorten the display, never keep a stale claim visible longer.
  const deadline = Number.isFinite(validUntil) && Number.isFinite(observedAt) && Number.isFinite(requestedAt)
    ? requestedAt + (validUntil - observedAt) * 1000
    : NaN;
  const [, refresh] = React.useState(0);
  React.useEffect(() => {
    if (!Number.isFinite(deadline)) return;
    let timer;
    const expire = () => {
      const remaining = deadline - performance.now();
      if (remaining > 0) {
        timer = setTimeout(expire, Math.min(Math.ceil(remaining), 2 ** 31 - 1));
      } else {
        refresh(n => n + 1);
      }
    };
    expire();
    return () => clearTimeout(timer);
  }, [deadline]);
  if (!status) return UNCONFIRMED;
  if (validUntil === null && !status.activity) return status;
  if (Number.isFinite(deadline) && deadline > performance.now()) return status;
  return status.activity ? UNCONFIRMED : CHECK_PR;
}

export function PipelineStatus({ task, onStop, stopping }) {
  const shown = usePipelineStatus(task);
  const executionId = shown.worker_execution_id;
  const style = STAGE_META[task.stage] || STAGE_META.triage;
  const stopLabel = stopping ? "Stopping current task worker…" : "Stop current task worker";
  return React.createElement(
    "div", { className: "p-1.5 rounded-md border text-xs space-y-1 " + style.badgeClass, "data-pipeline-status": shown.key },
    React.createElement("div", { className: "flex items-center justify-between gap-2" },
      React.createElement("span", { className: "font-semibold" }, style.icon + " " + shown.label),
      shown.activity === "worker" && executionId && React.createElement("button", {
        type: "button",
        disabled: stopping,
        "aria-label": stopLabel,
        title: stopLabel,
        className: "grid h-5 w-6 shrink-0 place-items-center rounded border border-rose-800/70 bg-rose-950/70 text-[10px] font-semibold leading-none text-rose-300 shadow-xs transition-colors enabled:cursor-pointer enabled:hover:border-rose-800/60 enabled:hover:bg-rose-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-rose-500 disabled:cursor-wait disabled:opacity-50",
        onClick: e => { e.stopPropagation(); onStop(task.id, executionId); },
      }, React.createElement("span", { "aria-hidden": true }, stopping ? "..." : "⏹"))),
    shown.reason && React.createElement("p", { className: "break-words" }, shown.reason),
    shown.next_action && React.createElement("p", null, shown.next_action),
  );
}
