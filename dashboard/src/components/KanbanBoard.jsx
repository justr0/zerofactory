import React from "react";
import { AGENT_META, COLUMNS, STAGE_META } from "../constants.js";
import { formatPrLabel, timeAgo } from "../utils/formatters.js";
import { renderPrIcon } from "../utils/icons.js";
import { PipelineStatus } from "./PipelineStatus.jsx";

export function KanbanBoard(props) {
  const {
    tasksByColumn,
    doneArchiveDays = 7,
    dragOverCol,
    handleDragOver,
    handleDragLeave,
    handleDrop,
    handleDragStart,
    loadTaskDetails,
    selectedBoard,
    currentBoard,
    stoppingSessionId,
    handleStopProjectedWorker,
    handleAdvanceTask,
    handleTriageTask
  } = props;

  const [openLaneInfo, setOpenLaneInfo] = React.useState({});
  const [showArchivedDone, setShowArchivedDone] = React.useState(false);
  const toggleLaneInfo = (colId) => {
    setOpenLaneInfo((prev) => ({ ...prev, [colId]: !prev[colId] }));
  };

  return (
                    React.createElement(
                      "div",
                      { className: "overflow-x-auto pb-4 -mx-1 px-1 zfk-scrollbar" },
                      React.createElement(
                        "div",
                        {
                          className: "grid grid-cols-4 gap-3.5 items-start min-w-[960px] w-full",
                          style: { display: "grid", gridTemplateColumns: "repeat(4, minmax(220px, 1fr))" }
                        },
                        COLUMNS.map((col) => {
                          const rawColTasks = tasksByColumn[col.id] || [];
                          const archiveDaysNum = Math.max(0, parseInt(doneArchiveDays, 10) || 0);
                          const archiveCutoff = archiveDaysNum > 0 ? Math.floor(Date.now() / 1000) - archiveDaysNum * 86400 : 0;
                          let colTasks = rawColTasks;
                          let archivedDoneCount = 0;
                          if (col.id === "done" && archiveDaysNum > 0) {
                            const recentTasks = [];
                            const archivedTasks = [];
                            rawColTasks.forEach((t) => {
                              const ts = Number(t.updated_at || t.created_at || 0);
                              if (ts > 0 && ts < archiveCutoff) {
                                archivedTasks.push(t);
                              } else {
                                recentTasks.push(t);
                              }
                            });
                            archivedDoneCount = archivedTasks.length;
                            colTasks = showArchivedDone ? recentTasks.concat(archivedTasks) : recentTasks;
                          }
                          const isOver = dragOverCol === col.id;
                          const isInfoOpen = Boolean(openLaneInfo[col.id]);

                          return React.createElement(
                            "div",
                            {
                              key: col.id,
                              className: "flex flex-col gap-2.5 bg-slate-900/50 backdrop-blur-md border rounded-xl p-2.5 min-h-[520px] transition-all duration-150 " + (isOver ? "border-indigo-500 bg-indigo-950/20 ring-2 ring-indigo-500/30" : "border-slate-800/80"),
                              onDragOver: (e) => handleDragOver(e, col.id),
                              onDragLeave: handleDragLeave,
                              onDrop: (e) => handleDrop(e, col.id)
                            },
                            React.createElement(
                              "div",
                              { className: "flex items-center justify-between px-1.5 py-1 select-none rounded-lg bg-slate-900" },
                              React.createElement(
                                "div",
                                { className: "flex items-center gap-2 min-w-0" },
                                React.createElement("div", { className: "w-2.5 h-2.5 rounded-full shrink-0 shadow-xs", style: { backgroundColor: col.dotColor, boxShadow: "0 0 6px " + col.dotColor + "88" } }),
                                React.createElement("h3", { className: "text-xs font-semibold uppercase tracking-wider text-slate-300 truncate m-0" }, col.title),
                                React.createElement(
                                  "button",
                                  {
                                    type: "button",
                                    "aria-label": `Toggle ${col.title} lane information`,
                                    "aria-expanded": isInfoOpen,
                                    title: isInfoOpen ? `Hide ${col.title} lane info` : `Show ${col.title} lane info`,
                                    onClick: () => toggleLaneInfo(col.id),
                                    className:
                                      "inline-flex items-center justify-center w-4 h-4 rounded-full text-[10px] font-serif italic font-bold leading-none border transition-colors cursor-pointer shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 " +
                                      (isInfoOpen
                                        ? "bg-indigo-500/25 text-indigo-200 border-indigo-400/60"
                                        : "bg-slate-800/80 text-slate-400 border-slate-700/70 hover:text-slate-200 hover:border-slate-500")
                                  },
                                  "i"
                                )
                              ),
                              React.createElement("span", { className: "text-[0.6875rem] font-bold px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700/60 text-slate-400 font-mono" }, colTasks.length)
                            ),

                            isInfoOpen &&
                            React.createElement(
                              "div",
                              {
                                role: "region",
                                "aria-label": `${col.title} lane information`,
                                className: "rounded-lg border border-slate-700/70 bg-slate-950/75 p-2.5 text-xs space-y-2 shadow-inner"
                              },
                              col.role &&
                              React.createElement(
                                "div",
                                { className: "text-[10px] font-semibold uppercase tracking-wider text-slate-300" },
                                col.role
                              ),
                              React.createElement(
                                "p",
                                { className: "text-[11px] text-slate-400 leading-relaxed m-0" },
                                col.desc
                              ),
                              col.stages && col.stages.length > 0 &&
                              React.createElement(
                                "div",
                                { className: "flex flex-wrap gap-1 pt-1 border-t border-slate-800/80" },
                                col.stages.map((stageKey) => {
                                  const stg = STAGE_META[stageKey];
                                  if (!stg) return null;
                                  return React.createElement(
                                    "span",
                                    {
                                      key: stageKey,
                                      className: "inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded border " + stg.badgeClass
                                    },
                                    stg.icon + " " + stg.label
                                  );
                                })
                              )
                            ),

                            React.createElement(
                              "div",
                              { className: "flex flex-col gap-2.5 flex-1 min-h-[120px]" },
                              colTasks.length === 0
                                ? React.createElement(
                                  "div",
                                  { className: "flex flex-col items-center justify-center p-6 text-center text-xs text-slate-500 border border-dashed border-slate-800/80 rounded-lg bg-slate-900/20 my-auto select-none" },
                                  "No " + col.title + " tasks",
                                  React.createElement("br", null),
                                  React.createElement("span", { className: "text-[0.6875rem] opacity-60 mt-1" }, "Drop tasks here")
                                )
                                : colTasks.map((t) => {
                                  const prioClass = t.priority === "P0"
                                    ? "bg-rose-500/15 text-rose-300 border-rose-500/30"
                                    : t.priority === "P1"
                                      ? "bg-amber-500/15 text-amber-300 border-amber-500/30"
                                      : t.priority === "P3"
                                        ? "bg-slate-700/40 text-slate-400 border-slate-600/30"
                                        : "bg-sky-500/15 text-sky-300 border-sky-500/30";

                                  const roleMeta = AGENT_META[t.assignee];
                                  const roleClass = roleMeta
                                    ? roleMeta.badgeClass
                                    : "bg-slate-700/30 text-slate-400 border-slate-700/40";

                                  return React.createElement(
                                    "div",
                                    {
                                      key: t.id,
                                      role: "button",
                                      tabIndex: 0,
                                      "aria-label": `Open task ${t.id}: ${t.title}`,
                                      className: "group bg-slate-800/70 hover:bg-slate-800/95 border rounded-lg p-3 space-y-2.5 shadow-xs hover:shadow-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 transition-all duration-150 cursor-grab active:cursor-grabbing hover:-translate-y-0.5 border-slate-700/60 hover:border-slate-600",
                                      draggable: true,
                                      onDragStart: (e) => handleDragStart(e, t),
                                      onClick: () => loadTaskDetails(t.id),
                                      onKeyDown: (e) => {
                                        if (e.target !== e.currentTarget) return;
                                        if (e.key === "Enter" || e.key === " ") {
                                          e.preventDefault();
                                          loadTaskDetails(t.id);
                                        }
                                      }
                                    },
                                    React.createElement(
                                      "div",
                                      { className: "flex items-center justify-between gap-2" },
                                      React.createElement("span", { className: "font-mono text-[0.6875rem] font-semibold text-slate-400 tracking-wider" }, t.id),
                                      React.createElement(
                                        "div",
                                        { className: "flex items-center gap-1.5 flex-wrap" },
                                        React.createElement(
                                          "span",
                                          { className: "text-[0.625rem] font-bold uppercase tracking-wider px-1.5 py-0.5 rounded border " + prioClass },
                                          t.priority || "P2"
                                        ),
                                        React.createElement(
                                          "span",
                                          { className: "text-[0.625rem] font-medium capitalize px-1.5 py-0.5 rounded border " + roleClass },
                                          t.assignee || "unassigned"
                                        )
                                      )
                                    ),
                                    React.createElement("h4", { className: "text-xs font-semibold text-slate-200 leading-snug line-clamp-2 m-0 group-hover:text-white" }, t.title),
                                    React.createElement(
                                      "div",
                                      { className: "flex items-center gap-2 text-[0.6875rem] text-slate-400 flex-wrap" },
                                      selectedBoard === "all" && t.board_slug && React.createElement("span", { className: "inline-flex items-center gap-1 text-sky-400 font-mono text-[0.625rem] bg-sky-950/50 border border-sky-800/50 px-1.5 py-0.5 rounded truncate max-w-[130px]" }, "📋 " + t.board_slug),
                                      t.target_repos && t.target_repos.length > 1 ?
                                        React.createElement(
                                          "span",
                                          {
                                            className: "inline-flex items-center gap-1 text-indigo-300 font-mono text-[0.625rem] bg-indigo-950/60 border border-indigo-800/60 px-1.5 py-0.5 rounded truncate max-w-[150px]",
                                            title: "Target Repos: " + t.target_repos.join(", ")
                                          },
                                          "🔀 " + t.target_repos.length + " repos (" + t.target_repos.join(", ") + ")"
                                        ) :
                                        (t.repo_alias && React.createElement("span", { className: "inline-flex items-center gap-1 text-teal-300 font-mono text-[0.625rem] bg-teal-950/60 border border-teal-800/60 px-1.5 py-0.5 rounded truncate max-w-[130px]" }, "📦 " + t.repo_alias)),
                                      t.tenant && !t.repo_alias && React.createElement("span", { className: "inline-flex items-center gap-1 truncate max-w-[140px]" }, "📁 " + t.tenant),
                                      t.branch_name && React.createElement("span", { className: "inline-flex items-center gap-1 text-indigo-300 font-mono truncate max-w-[120px]" }, "🌿 " + t.branch_name),
                                      t.pr_url &&
                                      React.createElement(
                                        "a",
                                        {
                                          href: t.pr_url,
                                          target: "_blank",
                                          rel: "noopener noreferrer",
                                          onClick: (e) => e.stopPropagation(),
                                          className: "inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[0.625rem] font-mono font-semibold bg-purple-500/15 hover:bg-purple-500/30 text-purple-300 hover:text-purple-100 border border-purple-500/30 transition-all duration-150 truncate max-w-[140px] shadow-xs cursor-pointer",
                                          title: "Pull Request: " + t.pr_url
                                        },
                                        renderPrIcon("w-2.5 h-2.5 shrink-0 text-purple-400"),
                                        formatPrLabel(t.pr_url)
                                      ),
                                      t.blocking_parent_count > 0 &&
                                      React.createElement(
                                        "span",
                                        { className: "text-[0.625rem] font-medium px-1.5 py-0.5 rounded bg-amber-500/10 text-amber-300 border border-amber-500/20" },
                                        "⏳ " + t.blocking_parent_count + " unfinished parent" + (t.blocking_parent_count > 1 ? "s" : "")
                                      ),
                                      (() => {
                                        const tags = Array.isArray(t.tags) ? t.tags : (typeof t.tags === "string" ? t.tags.split(",") : []);
                                        const cleanTags = tags.map(x => String(x).trim().toLowerCase());
                                        if (cleanTags.some(x => x === "hitl" || x === "manual-review" || x === "tag:hitl" || x === "tag:manual-review")) return null;
                                        const policyBadge = () => React.createElement(
                                          "span",
                                          { className: "inline-flex items-center gap-1 text-amber-300 font-mono text-[0.625rem] bg-amber-950/60 border border-amber-800/60 px-1.5 py-0.5 rounded truncate max-w-[120px] shadow-xs", title: "Auto-merge policy (not merge readiness)" },
                                          "⚡ Auto-merge"
                                        );
                                        if (cleanTags.some(x => x === "automerge" || x === "yolo" || x === "tag:automerge" || x === "tag:yolo")) return policyBadge();
                                        const meta = typeof t.metadata === "string" ? (() => { try { return JSON.parse(t.metadata); } catch(e) { return {}; } })() : (t.metadata || {});
                                        const issueLabels = (((meta && meta.external_issue && meta.external_issue.labels) || [])).map(x => String(x).trim().toLowerCase());
                                        if (issueLabels.some(x => x === "hitl" || x === "manual-review")) return null;
                                        return issueLabels.some(x => x === "automerge" || x === "yolo") || currentBoard?.automerge ? policyBadge() : null;
                                      })()
                                    ),
                                    React.createElement(PipelineStatus, {
                                      task: t, onStop: handleStopProjectedWorker, stopping: stoppingSessionId === t.id,
                                    }),
                                    t.session_progress?.sessions?.length > 0 &&
                                    (() => {
                                      const sessions = t.session_progress.sessions;
                                      const agents = Array.from(new Set(sessions.map(s => s.agent || t.assignee)));
                                      return React.createElement(
                                        "div",
                                        { className: "text-xs text-slate-400" },
                                        sessions.length + " AI session" + (sessions.length > 1 ? "s" : "") + ": " + agents.map(a => AGENT_META[a]?.icon || "🤖").join(" ")
                                      );
                                    })(),
                                    // Direct Triage Actions on Triage cards
                                    (t.stage === "triage" || (t.status === "triage" && !t.worker_pid && t.assignee !== "zf-orchestrator" && t.assignee !== "zf-goldfish")) &&
                                    (() => {
                                      const mStr = typeof t.metadata === "string" ? t.metadata : JSON.stringify(t.metadata || {});
                                      const isSpecAppr = t.stage === "spec_approval" || mStr.includes("human_approval") || mStr.includes("awaiting_approval");
                                      const isGrill = t.stage === "interview" || mStr.includes("awaiting_interview") || mStr.includes("Grill-with-Docs");
                                      if (isSpecAppr || isGrill) return null;
                                      return React.createElement(
                                        "div",
                                        { className: "flex items-center gap-1.5 pt-1 border-t border-slate-700/40" },
                                        React.createElement(
                                          "button",
                                          {
                                            type: "button",
                                            onClick: (e) => handleTriageTask && handleTriageTask(t.id, "grill", e),
                                            className: "flex-1 py-1 px-1.5 rounded text-[10px] font-semibold text-indigo-300 hover:text-white bg-indigo-950/60 hover:bg-indigo-900 border border-indigo-500/30 transition-all flex items-center justify-center gap-1 cursor-pointer truncate shadow-2xs",
                                            title: "Grill Me: fast 1-turn clarification & trade-offs interview"
                                          },
                                          React.createElement("span", null, "🧭"),
                                          React.createElement("span", null, "Grill Me")
                                        ),
                                        React.createElement(
                                          "button",
                                          {
                                            type: "button",
                                            onClick: (e) => handleTriageTask && handleTriageTask(t.id, "egm", e),
                                            className: "flex-1 py-1 px-1.5 rounded text-[10px] font-semibold text-purple-300 hover:text-white bg-purple-950/60 hover:bg-purple-900 border border-purple-500/30 transition-all flex items-center justify-center gap-1 cursor-pointer truncate shadow-2xs",
                                            title: "Run EGM Spec: 2-stage spec drafting and adversarial audit"
                                          },
                                          React.createElement("span", null, "🐘"),
                                          React.createElement("span", null, "Run EGM Spec")
                                        )
                                      );
                                    })(),
                                    React.createElement(
                                      "div",
                                      { className: "flex items-center justify-between pt-1 border-t border-slate-700/40 text-[0.6875rem] text-slate-400" },
                                      React.createElement(
                                        "span",
                                        { className: "text-[0.6875rem] text-slate-500" },
                                        timeAgo(t.updated_at || t.created_at)
                                      ),
                                      React.createElement(
                                        "div",
                                        { className: "flex items-center gap-1.5" },
                                        t.comment_count > 0 &&
                                        React.createElement(
                                          "span",
                                          { className: "inline-flex items-center px-1.5 py-0.5 rounded text-[0.6875rem] bg-slate-700/50 text-slate-300 hover:text-white cursor-pointer", title: t.comment_count + " comments" },
                                          "💬 " + t.comment_count
                                        ),
                                        t.status !== "done" && !t.spec_approval_required &&
                                        React.createElement(
                                          "button",
                                          {
                                            type: "button",
                                            "aria-label": `Advance task ${t.id} to next column`,
                                            className: "inline-flex items-center justify-center w-7 h-7 rounded-md bg-slate-700/60 hover:bg-indigo-600 text-slate-300 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 transition-colors cursor-pointer text-xs leading-none font-bold",
                                            onClick: (e) => handleAdvanceTask(t, e),
                                            title: "Move to next column"
                                          },
                                          "→"
                                        )
                                      )
                                    )
                                  );
                                }),
                              col.id === "done" && archivedDoneCount > 0 &&
                              React.createElement(
                                "button",
                                {
                                  type: "button",
                                  onClick: () => setShowArchivedDone((prev) => !prev),
                                  className: "w-full mt-1 px-2.5 py-1.5 rounded-lg text-[11px] font-medium text-slate-400 hover:text-slate-200 bg-slate-900/60 hover:bg-slate-800/80 border border-dashed border-slate-700/70 transition-colors cursor-pointer flex items-center justify-center gap-1.5"
                                },
                                showArchivedDone
                                  ? `📦 Hide ${archivedDoneCount} archived (>${archiveDaysNum}d)`
                                  : `📦 Show ${archivedDoneCount} archived (>${archiveDaysNum}d)`
                              )
                            )
                          );
                        })
                      )
                    )
  );
}
