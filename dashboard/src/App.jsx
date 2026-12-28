import React, { useState, useEffect, useMemo, useCallback, useRef } from "react";
import { fetchJSON, getRequestConnectionId } from "./sdk.js";
import { API_BASE, COLUMNS, NEXT_STATUS_MAP, STAGE_META } from "./constants.js";
import { computeGitSlug } from "./utils/formatters.js";
import { Header } from "./components/Header.jsx";
import { StatsBar } from "./components/StatsBar.jsx";
import { FilterBar } from "./components/FilterBar.jsx";
import { SetupBanners } from "./components/SetupBanners.jsx";
import { KanbanBoard } from "./components/KanbanBoard.jsx";
import { EmptyBoardState } from "./components/EmptyBoardState.jsx";
import { Toast } from "./components/Toast.jsx";
import { ConfirmDialog } from "./components/ConfirmDialog.jsx";
import { ActivitiesView } from "./views/ActivitiesView.jsx";
import { SessionsView } from "./views/SessionsView.jsx";
import { InstructionsView } from "./views/InstructionsView.jsx";
import { TaskDetailModal } from "./modals/TaskDetailModal.jsx";
import { NewTaskModal } from "./modals/NewTaskModal.jsx";
import { NewBoardModal } from "./modals/NewBoardModal.jsx";
import { EditBoardModal } from "./modals/EditBoardModal.jsx";
import { SettingsModal } from "./modals/SettingsModal.jsx";
import { CronModal } from "./modals/CronModal.jsx";
import { AddMemoryModal } from "./modals/AddMemoryModal.jsx";

// Allow time for both the remote check and the clone.
const TEST_CLONE_TIMEOUT_MS = 150_000;
// A manual dispatch or cron run can wait for a cycle that includes packaging.
const DISPATCH_CYCLE_TIMEOUT_MS = 1_200_000;

function dispatchSkipMessage(reason) {
  return reason === "dispatcher_disabled"
    ? "Dispatch skipped: use the default-profile dashboard to run the dispatcher."
    : "Dispatch skipped: another cycle is already running.";
}

export function ZeroFactoryKanbanApp({ hostLayout } = {}) {
    const isDesktopLayout = hostLayout === "desktop";
    const [boards, setBoards] = useState([]);
    const [boardSelection, setBoardSelection] = useState(() => ({ slug: "all" }));
    const selectedBoard = boardSelection.slug;
    const boardsRef = useRef(boards);
    boardsRef.current = boards;
    const selectedBoardRef = useRef(boardSelection);
    const collectionSequence = useRef(0);
    const lastAppliedCollection = useRef(0);
    const [tasks, setTasks] = useState([]);
    const [stats, setStats] = useState(null);
    const [loading, setLoading] = useState(true);
    const [searchQuery, setSearchQuery] = useState("");
    const [assigneeFilter, setAssigneeFilter] = useState("all");
    const [priorityFilter, setPriorityFilter] = useState("all");
    const [prFilter, setPrFilter] = useState("all");
    const [autoRefresh, setAutoRefresh] = useState(true);
    const [isDispatching, setIsDispatching] = useState(false);
    const [dragOverCol, setDragOverCol] = useState(null);
    const [toast, setToast] = useState(null);

    // Modals
    const [selectedTask, setSelectedTask] = useState(null);
    const [detailVersion, setDetailVersion] = useState(0);
    const [commentPageBusy, setCommentPageBusy] = useState(false);
    const detailRequestRef = useRef(null);
    const [showNewTaskModal, setShowNewTaskModal] = useState(false);
    const [showNewBoardModal, setShowNewBoardModal] = useState(false);
    const [showEditBoardModal, setShowEditBoardModal] = useState(false);
    const [showCronModal, setShowCronModal] = useState(false);
    const [showSettingsModal, setShowSettingsModal] = useState(false);
    const [settingsForm, setSettingsForm] = useState({
      max_active_tasks: 10,
      max_concurrent_llm_workers: 10,
      max_diff_lines: 800,
      done_archive_days: 7,
      task_timeout_seconds: 3600,
      inactivity_timeout_seconds: 900,
      langfuse_enabled: false,
      langfuse_base_url: "https://cloud.langfuse.com",
      langfuse_public_key: "",
      langfuse_secret_key: "",
      langfuse_capture_mode: "sanitized",
      langfuse_env: "zerofactory",
      auto_record_memory: true,
      mem0_enabled: false,
      mem0_base_url: "",
      mem0_api_key: "",
      mem0_model: "",
      mem0_embedder_provider: "fastembed",
      mem0_embedder_model: "",
      auto_create_github_issues: false,
      auto_start_dispatcher: false
    });
    const [isSavingSettings, setIsSavingSettings] = useState(false);
    const [isSyncingProfiles, setIsSyncingProfiles] = useState(false);
    const [syncProfilesResult, setSyncProfilesResult] = useState(null);
    const [syncForce, setSyncForce] = useState(false);
    const [isTestingLangfuse, setIsTestingLangfuse] = useState(false);
    const [langfuseTestResult, setLangfuseTestResult] = useState(null);
    const [showLangfuseSecret, setShowLangfuseSecret] = useState(false);
    const [cronJobs, setCronJobs] = useState([]);
    const [cronSchedulerEnabled, setCronSchedulerEnabled] = useState(true);
    const [loadingCron, setLoadingCron] = useState(false);
    const [cronFilterTab, setCronFilterTab] = useState("all");
    const [runningCronId, setRunningCronId] = useState(null);
    const [editingCronId, setEditingCronId] = useState(null);
    const [cronEditForms, setCronEditForms] = useState({});
    const [cronSearchQuery, setCronSearchQuery] = useState("");
    const [newCommentText, setNewCommentText] = useState("");
    const [activeView, setActiveView] = useState("board"); // "board" | "activities" | "sessions" | "instructions"
    const [instructionTab, setInstructionTab] = useState("overview");
    const [selectedSessionIdx, setSelectedSessionIdx] = useState(0);

    // AI Sessions View State
    const [sessionsResult, setSessionsResult] = useState({ sessions: [], connectionId: null });
    const [sessionsLoading, setSessionsLoading] = useState(false);
    const [sessionsAgentFilter, setSessionsAgentFilter] = useState("all");
    const [sessionsStatusFilter, setSessionsStatusFilter] = useState("all");
    const [sessionsSearchQuery, setSessionsSearchQuery] = useState("");
    const [stoppingSessionId, setStoppingSessionId] = useState(null);

    // Agents & Memory View State
    const [agentsList, setAgentsList] = useState([]);
    const [agentsLoading, setAgentsLoading] = useState(false);
    const [agentsSubTab, setAgentsSubTab] = useState("sessions"); // "sessions" | "memory"
    const [boardMemories, setBoardMemories] = useState([]);
    const [memoriesLoading, setMemoriesLoading] = useState(false);
    const [memoriesTotal, setMemoriesTotal] = useState(0);
    const [memoryCategoryFilter, setMemoryCategoryFilter] = useState("all");
    const [memorySearchQuery, setMemorySearchQuery] = useState("");
    const [showAddMemoryModal, setShowAddMemoryModal] = useState(false);
    const [newMemoryForm, setNewMemoryForm] = useState({ category: "general", content: "", tags: "", author: "user", task_id: "" });
    const [submittingMemory, setSubmittingMemory] = useState(false);

    // Activities View State
    const [activities, setActivities] = useState([]);
    const [activitiesTotal, setActivitiesTotal] = useState(0);
    const [activitiesAgents, setActivitiesAgents] = useState([]);
    const [activitiesStats, setActivitiesStats] = useState(null);
    const [activitiesFilterOptions, setActivitiesFilterOptions] = useState({ actors: [], actions: [], boards: [], assignees: [] });
    const [activitiesLoading, setActivitiesLoading] = useState(false);
    const [activityActorFilter, setActivityActorFilter] = useState("all");
    const [activityActionFilter, setActivityActionFilter] = useState("all");
    const [activityBoardFilter, setActivityBoardFilter] = useState("all");
    const [activitySearchQuery, setActivitySearchQuery] = useState("");
    const [activityPage, setActivityPage] = useState(0);
    const [activityLimit, setActivityLimit] = useState(15);
    const [activityViewMode, setActivityViewMode] = useState("timeline"); // "timeline" | "agents"
    const [expandedActivityId, setExpandedActivityId] = useState(null);

    // Form States
    const [newTaskForm, setNewTaskForm] = useState({
      title: "",
      description: "",
      status: "triage",
      priority: "P2",
      assignee: "unassigned",
      tenant: "",
      pr_url: "",
      board_slug: "",
      repo_alias: "",
      target_repos: []
    });

    const [newBoardForm, setNewBoardForm] = useState({
      slug: "",
      git_url: "",
      description: "",
      target_branch: "main",
      repositories: [
        { repo_alias: "", git_url: "", target_branch: "main", additional_reviewer_usernames: "" }
      ],
      architecture: "",
      max_concurrent_running: 1,
      auto_record_memory: true,
      automerge: false,
      additional_reviewer_usernames: "",
      auto_setup_precommit: true
    });

    const [editBoardForm, setEditBoardForm] = useState({
      slug: "",
      git_url: "",
      description: "",
      target_branch: "main",
      architecture: "",
      repositories: [],
      max_concurrent_running: 1,
      auto_record_memory: true,
      automerge: false,
      additional_reviewer_usernames: ""
    });

    const [precommitStatus, setPrecommitStatus] = useState(null);
    const [precommitStatuses, setPrecommitStatuses] = useState({});
    const [isLoadingPrecommit, setIsLoadingPrecommit] = useState(false);
    const [isSettingUpPrecommit, setIsSettingUpPrecommit] = useState(false);

    const [openwikiStatus, setOpenwikiStatus] = useState(null);
    const [openwikiStatuses, setOpenwikiStatuses] = useState({});
    const [isLoadingOpenwiki, setIsLoadingOpenwiki] = useState(false);
    const [isSettingUpOpenwiki, setIsSettingUpOpenwiki] = useState(false);

    const [ghIssuesStatus, setGhIssuesStatus] = useState(null);
    const [ghIssuesStatuses, setGhIssuesStatuses] = useState({});
    const [isLoadingGhIssues, setIsLoadingGhIssues] = useState(false);
    const [isSettingUpGhIssues, setIsSettingUpGhIssues] = useState(false);
    const [isSyncingIssues, setIsSyncingIssues] = useState(false);
    const [setupStatus, setSetupStatus] = useState(null);
    const [isTogglingDispatcher, setIsTogglingDispatcher] = useState(false);

    const loadSetupStatus = useCallback(async () => {
      try {
        const res = await fetchJSON(API_BASE + "/setup/status");
        if (res && res.ok) setSetupStatus(res);
      } catch (e) {
        // Ignore transient status fetch errors
      }
    }, [fetchJSON]);

    const [createBoardError, setCreateBoardError] = useState("");
    const [isSubmittingBoard, setIsSubmittingBoard] = useState(false);
    const [isSubmittingTask, setIsSubmittingTask] = useState(false);
    const [isTestingClone, setIsTestingClone] = useState(false);
    const [cloneTestResult, setCloneTestResult] = useState(null);

    const handleOpenNewBoardModal = () => {
      setCreateBoardError("");
      setCloneTestResult(null);
      setNewBoardForm({
        git_url: "",
        description: "",
        target_branch: "",
        max_concurrent_running: 1,
        auto_record_memory: true,
        automerge: false,
        additional_reviewer_usernames: "",
        auto_setup_precommit: true
      });
      setShowNewBoardModal(true);
    };

    const loadSettings = useCallback(async () => {
      try {
        const data = await fetchJSON(API_BASE + "/settings");
        if (data && data.settings) {
          const isCronEnabled = data.settings.enable_cron_scheduler ?? true;
          setSettingsForm({
            max_active_tasks: data.settings.max_active_tasks ?? 10,
            max_concurrent_llm_workers: data.settings.max_concurrent_llm_workers ?? 10,
            max_diff_lines: data.settings.max_diff_lines ?? 800,
            done_archive_days: data.settings.done_archive_days ?? 7,
            task_timeout_seconds: data.settings.task_timeout_seconds ?? 3600,
            inactivity_timeout_seconds: data.settings.inactivity_timeout_seconds ?? 900,
            langfuse_enabled: Boolean(data.settings.langfuse_enabled),
            langfuse_base_url: data.settings.langfuse_base_url ?? "https://cloud.langfuse.com",
            langfuse_public_key: data.settings.langfuse_public_key ?? "",
            langfuse_secret_key: data.settings.langfuse_secret_key ?? "",
            langfuse_capture_mode: data.settings.langfuse_capture_mode ?? "sanitized",
            langfuse_env: data.settings.langfuse_env ?? "zerofactory",
            auto_record_memory: data.settings.auto_record_memory ?? true,
            mem0_enabled: data.settings.mem0_enabled ?? false,
            mem0_base_url: data.settings.mem0_base_url ?? "",
            mem0_api_key: data.settings.mem0_api_key ?? "",
            mem0_model: data.settings.mem0_model ?? "",
            mem0_embedder_provider: data.settings.mem0_embedder_provider ?? "fastembed",
            mem0_embedder_model: data.settings.mem0_embedder_model ?? "",
            auto_create_github_issues: Boolean(data.settings.auto_create_github_issues),
            auto_start_dispatcher: Boolean(data.settings.auto_start_dispatcher)
          });
          setCronSchedulerEnabled(isCronEnabled);
        }
      } catch (e) {
        console.error("Failed to load settings", e);
      }
    }, []);

    const handleSaveSettings = async (e) => {
      if (e && e.preventDefault) e.preventDefault();
      setIsSavingSettings(true);
      try {
        const payload = {
          max_active_tasks: Math.max(1, parseInt(settingsForm.max_active_tasks, 10) || 10),
          max_concurrent_llm_workers: Math.max(1, parseInt(settingsForm.max_concurrent_llm_workers, 10) || 10),
          max_diff_lines: Math.max(0, Number.isNaN(parseInt(settingsForm.max_diff_lines, 10)) ? 800 : parseInt(settingsForm.max_diff_lines, 10)),
          done_archive_days: Math.max(0, Number.isNaN(parseInt(settingsForm.done_archive_days, 10)) ? 7 : parseInt(settingsForm.done_archive_days, 10)),
          task_timeout_seconds: Math.max(1, parseInt(settingsForm.task_timeout_seconds, 10) || 3600),
          inactivity_timeout_seconds: Math.max(1, parseInt(settingsForm.inactivity_timeout_seconds, 10) || 900),
          langfuse_enabled: Boolean(settingsForm.langfuse_enabled),
          langfuse_base_url: String(settingsForm.langfuse_base_url || "").trim(),
          langfuse_public_key: String(settingsForm.langfuse_public_key || "").trim(),
          langfuse_secret_key: String(settingsForm.langfuse_secret_key || "").trim(),
          langfuse_capture_mode: String(settingsForm.langfuse_capture_mode || "sanitized").trim(),
          langfuse_env: String(settingsForm.langfuse_env || "zerofactory").trim(),
          auto_record_memory: Boolean(settingsForm.auto_record_memory !== false),
          mem0_enabled: Boolean(settingsForm.mem0_enabled),
          mem0_base_url: String(settingsForm.mem0_base_url || "").trim(),
          mem0_api_key: String(settingsForm.mem0_api_key || "").trim(),
          mem0_model: String(settingsForm.mem0_model || "").trim(),
          mem0_embedder_provider: String(settingsForm.mem0_embedder_provider || "fastembed").trim().toLowerCase(),
          mem0_embedder_model: String(settingsForm.mem0_embedder_model || "").trim(),
          auto_create_github_issues: Boolean(settingsForm.auto_create_github_issues),
          auto_start_dispatcher: Boolean(settingsForm.auto_start_dispatcher)
        };
        const res = await fetchJSON(API_BASE + "/settings", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (res && res.settings) {
          const isCronEnabled = res.settings.enable_cron_scheduler ?? true;
          setSettingsForm({
            max_active_tasks: res.settings.max_active_tasks ?? 10,
            max_concurrent_llm_workers: res.settings.max_concurrent_llm_workers ?? 10,
            max_diff_lines: res.settings.max_diff_lines ?? 800,
            done_archive_days: res.settings.done_archive_days ?? 7,
            task_timeout_seconds: res.settings.task_timeout_seconds ?? 3600,
            inactivity_timeout_seconds: res.settings.inactivity_timeout_seconds ?? 900,
            langfuse_enabled: Boolean(res.settings.langfuse_enabled),
            langfuse_base_url: res.settings.langfuse_base_url ?? "https://cloud.langfuse.com",
            langfuse_public_key: res.settings.langfuse_public_key ?? "",
            langfuse_secret_key: res.settings.langfuse_secret_key ?? "",
            langfuse_capture_mode: res.settings.langfuse_capture_mode ?? "sanitized",
            langfuse_env: res.settings.langfuse_env ?? "zerofactory",
            auto_record_memory: res.settings.auto_record_memory ?? true,
            mem0_enabled: res.settings.mem0_enabled ?? false,
            mem0_base_url: res.settings.mem0_base_url ?? "",
            mem0_api_key: res.settings.mem0_api_key ?? "",
            mem0_model: res.settings.mem0_model ?? "",
            mem0_embedder_provider: res.settings.mem0_embedder_provider ?? "fastembed",
            mem0_embedder_model: res.settings.mem0_embedder_model ?? "",
            auto_create_github_issues: Boolean(res.settings.auto_create_github_issues),
            auto_start_dispatcher: Boolean(res.settings.auto_start_dispatcher)
          });
        }
        showToast("Global settings saved successfully!", "success");
        setShowSettingsModal(false);
      } catch (err) {
        showToast("Failed to save settings: " + (err.message || String(err)), "error");
      } finally {
        setIsSavingSettings(false);
      }
    };

    const handleTestLangfuse = async () => {
      setIsTestingLangfuse(true);
      setLangfuseTestResult(null);
      try {
        const res = await fetchJSON(API_BASE + "/settings/langfuse/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            base_url: settingsForm.langfuse_base_url,
            public_key: settingsForm.langfuse_public_key,
            secret_key: settingsForm.langfuse_secret_key
          })
        });
        if (res && res.ok) {
          setLangfuseTestResult({ ok: true, message: res.message || "Connected successfully!" });
        } else {
          setLangfuseTestResult({ ok: false, message: (res && res.error) || "Connection failed" });
        }
      } catch (err) {
        setLangfuseTestResult({ ok: false, message: err.message || String(err) });
      } finally {
        setIsTestingLangfuse(false);
      }
    };

    const handleSyncProfiles = async () => {
      setIsSyncingProfiles(true);
      setSyncProfilesResult(null);
      try {
        const queryParams = syncForce ? "?force=true" : "";
        const res = await fetchJSON(API_BASE + "/settings/profiles/sync" + queryParams, {
          method: "POST"
        });
        if (res && res.ok) {
          const detail = res.result;
          let msg = res.message || "Profiles synced successfully!";
          if (detail) {
            const parts = [];
            if (detail.updated && detail.updated.length) parts.push("Updated: " + detail.updated.join(", "));
            if (detail.created && detail.created.length) parts.push("Created: " + detail.created.join(", "));
            if (detail.existing && detail.existing.length) parts.push("Verified: " + detail.existing.join(", "));
            if (parts.length) msg = parts.join(" | ");
          }
          setSyncProfilesResult({ ok: true, message: msg });
          showToast("Agent profiles synchronized successfully!", "success");
          loadSetupStatus();
        } else {
          const errMsg = (res && res.error) || "Failed to sync profiles";
          setSyncProfilesResult({ ok: false, message: errMsg });
          showToast(errMsg, "error");
        }
      } catch (err) {
        const errMsg = err.message || String(err);
        setSyncProfilesResult({ ok: false, message: errMsg });
        showToast("Error syncing profiles: " + errMsg, "error");
      } finally {
        setIsSyncingProfiles(false);
      }
    };

    // Toast helper (clears previous timer so rapid actions don't dismiss the latest toast)
    const toastTimerRef = useRef(null);
    const showToast = useCallback((msg, type = "info") => {
      if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
      setToast({ message: msg, msg, type });
      toastTimerRef.current = setTimeout(() => {
        setToast(null);
        toastTimerRef.current = null;
      }, 3500);
    }, []);

    // In-app Confirm / Prompt dialog replacing native window.confirm() and prompt()
    const [confirmDialogState, setConfirmDialogState] = useState(null);
    const confirmResolverRef = useRef(null);

    const openDialog = useCallback((opts) => {
      return new Promise((resolve) => {
        confirmResolverRef.current = resolve;
        setConfirmDialogState(opts);
      });
    }, []);

    const confirmAction = useCallback((opts) => openDialog({ mode: "confirm", ...opts }), [openDialog]);
    const promptAction = useCallback((opts) => openDialog({ mode: "prompt", ...opts }), [openDialog]);

    const handleResolveDialog = useCallback((result) => {
      const resolve = confirmResolverRef.current;
      confirmResolverRef.current = null;
      setConfirmDialogState(null);
      if (resolve) resolve(result);
    }, []);

    const selectBoard = useCallback((slug) => {
      if (selectedBoardRef.current.slug === slug) return;
      // Invalidate the old visit immediately, even if React batches a switch away and back.
      const selection = { slug };
      selectedBoardRef.current = selection;
      setBoardSelection(selection);
      if (!slug) {
        setTasks([]);
        setStats(null);
        setLoading(false);
      }
    }, []);

    // Load Boards
    const loadBoards = useCallback(async () => {
      try {
        const data = await fetchJSON(API_BASE + "/boards");
        if (data && data.boards) {
          setBoards(data.boards);
          const slug = selectedBoardRef.current.slug;
          if (data.boards.length === 0) {
            selectBoard("");
            setShowNewBoardModal(true);
          } else if (slug !== "all" && !data.boards.some(b => b.slug === slug)) {
            selectBoard("all");
          }
        }
      } catch (err) {
        console.error("Failed to fetch boards:", err);
      }
    }, [fetchJSON, selectBoard]);

    // Precommit status loader
    const loadPrecommitStatus = useCallback(async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoardRef.current.slug;
      if (!bSlug || bSlug === "all") {
        setPrecommitStatus(null);
        return;
      }
      setIsLoadingPrecommit(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/precommit-status"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/precommit-status";
        const res = await fetchJSON(url);
        if (res && res.ok) {
          if (!repoAlias) setPrecommitStatus(res);
          const alias = repoAlias || res.repo_alias;
          if (alias) {
            setPrecommitStatuses((prev) => ({ ...prev, [alias]: res }));
          }
        } else if (!repoAlias) {
          setPrecommitStatus(null);
        }
      } catch (err) {
        if (!repoAlias) setPrecommitStatus(null);
      } finally {
        setIsLoadingPrecommit(false);
      }
    }, [fetchJSON]);

    const handleTriggerPrecommitSetup = async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoard;
      if (!bSlug || bSlug === "all") return;
      setIsSettingUpPrecommit(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/setup-precommit"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/setup-precommit";
        const res = await fetchJSON(url, {
          method: "POST"
        });
        if (res && res.ok) {
          showToast(res.message || "Created setup task for .zerofactory/precommit.sh!", "success");
          await Promise.all([loadPrecommitStatus(bSlug, repoAlias), loadTasksAndStats(bSlug)]);
        } else {
          showToast((res && (res.detail || res.error || res.message)) || "Failed to trigger precommit setup", "error");
        }
      } catch (err) {
        showToast("Error initiating setup: " + (err.message || String(err)), "error");
      } finally {
        setIsSettingUpPrecommit(false);
      }
    };

    // OpenWiki status loader
    const loadOpenwikiStatus = useCallback(async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoardRef.current.slug;
      if (!bSlug || bSlug === "all") {
        setOpenwikiStatus(null);
        return;
      }
      setIsLoadingOpenwiki(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/openwiki-status"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/openwiki-status";
        const res = await fetchJSON(url);
        if (res && res.ok) {
          if (!repoAlias) setOpenwikiStatus(res);
          const alias = repoAlias || res.repo_alias;
          if (alias) {
            setOpenwikiStatuses((prev) => ({ ...prev, [alias]: res }));
          }
        } else if (!repoAlias) {
          setOpenwikiStatus(null);
        }
      } catch (err) {
        if (!repoAlias) setOpenwikiStatus(null);
      } finally {
        setIsLoadingOpenwiki(false);
      }
    }, [fetchJSON]);

    const handleTriggerOpenwikiSetup = async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoard;
      if (!bSlug || bSlug === "all") return;
      setIsSettingUpOpenwiki(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/setup-openwiki"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/setup-openwiki";
        const res = await fetchJSON(url, {
          method: "POST"
        });
        if (res && res.ok) {
          showToast(res.message || "Created setup task for OpenWiki!", "success");
          await Promise.all([loadOpenwikiStatus(bSlug, repoAlias), loadTasksAndStats(bSlug)]);
        } else {
          showToast((res && (res.detail || res.error || res.message)) || "Failed to trigger OpenWiki setup", "error");
        }
      } catch (err) {
        showToast("Error initiating setup: " + (err.message || String(err)), "error");
      } finally {
        setIsSettingUpOpenwiki(false);
      }
    };

    // GitHub Issues status loader
    const loadGhIssuesStatus = useCallback(async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoardRef.current.slug;
      if (!bSlug || bSlug === "all") {
        setGhIssuesStatus(null);
        return;
      }
      setIsLoadingGhIssues(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/gh-issues-status"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/gh-issues-status";
        const res = await fetchJSON(url);
        if (res && res.ok) {
          if (!repoAlias) setGhIssuesStatus(res);
          const alias = repoAlias || res.repo_alias;
          if (alias) {
            setGhIssuesStatuses((prev) => ({ ...prev, [alias]: res }));
          }
        } else if (!repoAlias) {
          setGhIssuesStatus(null);
        }
      } catch (err) {
        if (!repoAlias) setGhIssuesStatus(null);
      } finally {
        setIsLoadingGhIssues(false);
      }
    }, [fetchJSON]);

    const handleTriggerGhIssuesSetup = async (boardSlug, repoAlias) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoard;
      if (!bSlug || bSlug === "all") return;
      setIsSettingUpGhIssues(true);
      try {
        const url = repoAlias
          ? API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/repositories/" + encodeURIComponent(repoAlias) + "/setup-gh-issues"
          : API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/setup-gh-issues";
        const res = await fetchJSON(url, {
          method: "POST"
        });
        if (res && res.ok) {
          showToast(res.message || "Created setup task for GitHub Issue templates & labels!", "success");
          await Promise.all([loadGhIssuesStatus(bSlug, repoAlias), loadTasksAndStats(bSlug)]);
        } else {
          showToast((res && (res.detail || res.error || res.message)) || "Failed to trigger GitHub issues setup", "error");
        }
      } catch (err) {
        showToast("Error initiating setup: " + (err.message || String(err)), "error");
      } finally {
        setIsSettingUpGhIssues(false);
      }
    };

    const handleSyncIssues = async (boardSlug) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoard;
      if (!bSlug || bSlug === "all") {
        showToast("Please select a specific board to sync issues", "info");
        return;
      }
      setIsSyncingIssues(true);
      try {
        const res = await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/sync-gh-issues", {
          method: "POST"
        });
        if (res && res.ok) {
          showToast(res.message || `Synced ${res.imported_count || 0} issues!`, "success");
          await loadTasksAndStats(bSlug);
        } else {
          showToast((res && (res.detail || res.error || res.message)) || "Failed to sync GitHub issues", "error");
        }
      } catch (err) {
        showToast("Error syncing issues: " + (err.message || String(err)), "error");
      } finally {
        setIsSyncingIssues(false);
      }
    };

    // Load Tasks & Stats
    const loadTasksAndStats = useCallback(async (bSlug = selectedBoardRef.current.slug) => {
      const selection = selectedBoardRef.current;
      if (!bSlug || bSlug !== selection.slug) return;
      const request = ++collectionSequence.current;
      try {
        const bParam = bSlug === "all" ? "" : "?board=" + encodeURIComponent(bSlug);
        const pipelineStatusRequestedAt = performance.now();
        const [tasksData, statsData] = await Promise.all([
          fetchJSON(API_BASE + "/tasks" + bParam),
          fetchJSON(API_BASE + "/stats" + bParam)
        ]);

        // Compare with the last applied result, not the last poll started.
        if (selection !== selectedBoardRef.current || request < lastAppliedCollection.current) return;
        const nextTasks = tasksData?.tasks?.map(task => ({ ...task, pipelineStatusRequestedAt }));
        if (nextTasks || statsData) lastAppliedCollection.current = request;
        if (nextTasks) setTasks(nextTasks);
        if (statsData) setStats(statsData);
        if (bSlug !== "all") {
          loadPrecommitStatus(bSlug);
          loadOpenwikiStatus(bSlug);
          loadGhIssuesStatus(bSlug);
        } else {
          setPrecommitStatus(null);
          setOpenwikiStatus(null);
          setGhIssuesStatus(null);
        }
      } catch (err) {
        if (selection === selectedBoardRef.current && request >= lastAppliedCollection.current) {
          console.error("Failed to load kanban data:", err);
        }
      } finally {
        if (selection === selectedBoardRef.current && request >= lastAppliedCollection.current) setLoading(false);
      }
    }, [fetchJSON, loadPrecommitStatus, loadOpenwikiStatus, loadGhIssuesStatus]);

    // Cron management handlers
    const loadCronJobs = useCallback(async () => {
      try {
        setLoadingCron(true);
        const data = await fetchJSON(API_BASE + "/cron");
        if (data) {
          if (typeof data.scheduler_enabled === "boolean") {
            setCronSchedulerEnabled(data.scheduler_enabled);
          }
          if (data.jobs) {
            setCronJobs(data.jobs);
            const forms = {};
            data.jobs.forEach(j => {
              const sched = j.schedule || {};
              forms[j.id] = {
                minutes: (sched.kind === "interval" && sched.minutes && sched.minutes !== 10080) ? sched.minutes : 60,
                cron_expr: sched.kind === "cron" ? sched.expr : "0 9 * * *",
                schedule_kind: sched.kind === "idle" ? "idle" : (sched.kind || "interval"),
                prompt: j.prompt || "",
                model: j.model || "",
                workdir: j.workdir || "",
                name: j.name || "",
                enabled: j.enabled !== false,
                scan_on_idle: j.scan_on_idle !== undefined ? Boolean(j.scan_on_idle) : true,
                idle_scan_cooldown_minutes: j.idle_scan_cooldown_minutes !== undefined ? j.idle_scan_cooldown_minutes : 15,
                idle_scan_max_todo: j.idle_scan_max_todo !== undefined ? j.idle_scan_max_todo : 2
              };
            });
            setCronEditForms(forms);
          }
        }
      } catch (err) {
        showToast("Failed to load cron automation jobs: " + err.message, "error");
      } finally {
        setLoadingCron(false);
      }
    }, [showToast]);

    const handleToggleCronScheduler = useCallback(async (currentEnabled) => {
      const nextEnabled = !currentEnabled;
      setCronSchedulerEnabled(nextEnabled);
      try {
        const res = await fetchJSON(API_BASE + "/cron/scheduler/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEnabled })
        });
        if (res && res.ok) {
          showToast(nextEnabled ? "Cron scheduler activated" : "Cron scheduler paused", "success");
          await loadCronJobs();
          await loadSettings();
        } else {
          setCronSchedulerEnabled(currentEnabled);
          showToast("Failed to toggle cron scheduler: " + (res.error || "Unknown error"), "error");
        }
      } catch (err) {
        setCronSchedulerEnabled(currentEnabled);
        showToast("Error toggling cron scheduler: " + err.message, "error");
      }
    }, [loadCronJobs, loadSettings, showToast]);

    const handleToggleCronJob = useCallback(async (jobId, currentEnabled) => {
      const nextEnabled = !currentEnabled;
      // Optimistic UI state update so the toggle immediately reflects Paused / Active
      setCronJobs((prev) =>
        prev.map((job) =>
          job.id === jobId
            ? {
                ...job,
                enabled: nextEnabled,
                state: nextEnabled ? (job.state === "paused" ? "active" : job.state) : "paused"
              }
            : job
        )
      );
      try {
        const res = await fetchJSON(API_BASE + `/cron/${encodeURIComponent(jobId)}/toggle`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEnabled })
        });
        if (res && res.ok) {
          showToast(nextEnabled ? "Cron job activated" : "Cron job paused", "success");
          await loadCronJobs();
        } else {
          // Revert optimistic update
          setCronJobs((prev) =>
            prev.map((job) =>
              job.id === jobId ? { ...job, enabled: currentEnabled } : job
            )
          );
          showToast("Failed to toggle cron job: " + (res.error || "Unknown error"), "error");
        }
      } catch (err) {
        // Revert optimistic update
        setCronJobs((prev) =>
          prev.map((job) =>
            job.id === jobId ? { ...job, enabled: currentEnabled } : job
          )
        );
        showToast("Error toggling cron job: " + err.message, "error");
      }
    }, [loadCronJobs, showToast]);

    const handleRunCronJob = useCallback(async (jobId) => {
      try {
        setRunningCronId(jobId);
        showToast(`Triggering execution for ${jobId}...`, "info");
        const res = await fetchJSON(API_BASE + `/cron/${jobId}/run`, {
          method: "POST",
          timeoutMs: DISPATCH_CYCLE_TIMEOUT_MS,
        });
        if (res && res.ok) {
          if (res.skipped) {
            showToast(dispatchSkipMessage(res.reason));
            return;
          }
          const detail = (res.message && res.returncode !== undefined) ? res.message : (res.pid ? `PID: ${res.pid}` : "running");
          showToast(`Job completed successfully (${detail})`, "success");
          setTimeout(() => loadCronJobs(), 1500);
        } else {
          showToast("Failed to run cron job: " + (res.error || (res && res.message) || "Unknown error"), "error");
        }
      } catch (err) {
        showToast("Error running cron job: " + err.message, "error");
      } finally {
        setRunningCronId(null);
      }
    }, [loadCronJobs, showToast]);

    const handleSaveCronJob = useCallback(async (jobId) => {
      const form = cronEditForms[jobId];
      if (!form) return;
      try {
        const payload = {
          name: form.name,
          prompt: form.prompt,
          model: form.model || null,
          workdir: form.workdir || null,
          enabled: form.enabled !== false
        };
        if (form.scan_on_idle !== undefined) {
          payload.scan_on_idle = Boolean(form.scan_on_idle);
        }
        if (form.idle_scan_cooldown_minutes !== undefined) {
          payload.idle_scan_cooldown_minutes = parseInt(form.idle_scan_cooldown_minutes, 10) || 15;
        }
        if (form.idle_scan_max_todo !== undefined) {
          payload.idle_scan_max_todo = parseInt(form.idle_scan_max_todo, 10) >= 0 ? parseInt(form.idle_scan_max_todo, 10) : 0;
        }
        if (form.scan_on_idle) {
          payload.scan_on_idle = true;
          payload.schedule = { kind: "idle", display: "on idle" };
          payload.schedule_display = "on idle";
        } else {
          if (form.scan_on_idle !== undefined) {
            payload.scan_on_idle = false;
          }
          if (form.schedule_kind === "interval") {
            payload.minutes = parseInt(form.minutes, 10) || 60;
          } else {
            payload.cron_expr = form.cron_expr;
          }
        }
        const res = await fetchJSON(API_BASE + `/cron/${jobId}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (res && res.ok) {
          showToast("Cron schedule & configuration saved", "success");
          setEditingCronId(null);
          loadCronJobs();
        } else {
          showToast("Failed to save cron job: " + (res.error || "Unknown error"), "error");
        }
      } catch (err) {
        showToast("Error saving cron job: " + err.message, "error");
      }
    }, [cronEditForms, loadCronJobs, showToast]);

    const handleResetCronJob = useCallback(async (jobId) => {
      const ok = await confirmAction({
        title: "Reset Cron Job",
        message: "Reset this cron job configuration back to built-in defaults?",
        confirmLabel: "Reset to Defaults",
        variant: "danger"
      });
      if (!ok) return;
      try {
        const res = await fetchJSON(API_BASE + `/cron/${jobId}/reset`, {
          method: "POST"
        });
        if (res && res.ok) {
          showToast("Job reset to default configuration", "success");
          setEditingCronId(null);
          loadCronJobs();
        } else {
          showToast("Failed to reset cron job: " + (res.error || "Unknown error"), "error");
        }
      } catch (err) {
        showToast("Error resetting cron job: " + err.message, "error");
      }
    }, [loadCronJobs, showToast]);

    const handleSyncAllCron = useCallback(async () => {
      try {
        showToast("Synchronizing cron jobs across all stores...", "info");
        const res = await fetchJSON(API_BASE + "/cron/sync", {
          method: "POST"
        });
        if (res && res.ok) {
          showToast("Cron jobs synchronized successfully", "success");
          loadCronJobs();
        } else {
          showToast("Failed to sync cron jobs: " + (res.error || "Unknown error"), "error");
        }
      } catch (err) {
        showToast("Error syncing cron jobs: " + err.message, "error");
      }
    }, [loadCronJobs, showToast]);

    // Load Activities
    const loadActivities = useCallback(async (opts = {}) => {
      try {
        setActivitiesLoading(true);
        const limit = opts.limit !== undefined ? opts.limit : activityLimit;
        const page = opts.page !== undefined ? opts.page : activityPage;
        const actor = opts.actor !== undefined ? opts.actor : activityActorFilter;
        const action = opts.action !== undefined ? opts.action : activityActionFilter;
        const board = opts.board !== undefined ? opts.board : activityBoardFilter;
        const search = opts.search !== undefined ? opts.search : activitySearchQuery;

        const params = new URLSearchParams();
        params.set("limit", String(limit));
        params.set("offset", String(page * limit));
        if (actor && actor !== "all") params.set("actor", actor);
        if (action && action !== "all") params.set("action", action);
        if (board && board !== "all") params.set("board_slug", board);
        if (search && search.trim()) params.set("search", search.trim());

        const res = await fetchJSON(API_BASE + "/activities?" + params.toString());
        if (res && res.ok) {
          setActivities(res.activities || []);
          setActivitiesTotal(res.total || 0);
          if (res.agents) setActivitiesAgents(res.agents);
          if (res.stats) setActivitiesStats(res.stats);
          if (res.filter_options) setActivitiesFilterOptions(res.filter_options);
        }
      } catch (err) {
        console.error("Failed to load activities:", err);
      } finally {
        setActivitiesLoading(false);
      }
    }, [fetchJSON, activityLimit, activityPage, activityActorFilter, activityActionFilter, activityBoardFilter, activitySearchQuery]);

    // Load AI Agent Sessions
    const loadSessions = useCallback(async (boardSlug) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoardRef.current.slug;
      try {
        setSessionsLoading(true);
        const query = (bSlug && bSlug !== "all") ? ("?limit=15&board_slug=" + encodeURIComponent(bSlug)) : "?limit=15";
        const connectionId = getRequestConnectionId();
        const res = await fetchJSON(API_BASE + "/sessions" + query);
        if (res && res.ok && res.sessions) {
          setSessionsResult({ sessions: res.sessions, connectionId });
        }
      } catch (err) {
        console.error("Failed to load AI sessions:", err);
      } finally {
        setSessionsLoading(false);
      }
    }, [fetchJSON]);

    // Load Specialist Agents Status
    const loadAgents = useCallback(async (boardSlug) => {
      const bSlug = (typeof boardSlug === "string" && boardSlug) ? boardSlug : selectedBoardRef.current.slug;
      try {
        setAgentsLoading(true);
        const query = (bSlug && bSlug !== "all") ? ("?board_slug=" + encodeURIComponent(bSlug)) : "";
        const res = await fetchJSON(API_BASE + "/agents" + query);
        if (res && res.ok && res.agents) {
          setAgentsList(res.agents);
        }
      } catch (err) {
        console.error("Failed to load agents status:", err);
      } finally {
        setAgentsLoading(false);
      }
    }, [fetchJSON]);

    // Load Board Memories
    const loadMemories = useCallback(async (slug) => {
      const bSlug = (typeof slug === "string" && slug) ? slug : selectedBoardRef.current.slug;
      if (!bSlug) return;
      try {
        setMemoriesLoading(true);
        if (bSlug === "all") {
          let allMems = [];
          let totalCount = 0;
          let fetchedViaAll = false;
          try {
            const res = await fetchJSON(API_BASE + "/boards/all/memories?limit=100");
            if (res && res.ok && Array.isArray(res.memories)) {
              allMems = res.memories;
              totalCount = res.total || allMems.length;
              fetchedViaAll = true;
            }
          } catch (_) { }

          if (!fetchedViaAll) {
            let activeBoards = boardsRef.current;
            if (!activeBoards || activeBoards.length === 0) {
              try {
                const bData = await fetchJSON(API_BASE + "/boards");
                if (bData && bData.boards) activeBoards = bData.boards;
              } catch (_) { }
            }
            if (activeBoards && activeBoards.length > 0) {
              const results = await Promise.all(
                activeBoards.map((b) =>
                  fetchJSON(API_BASE + "/boards/" + encodeURIComponent(b.slug) + "/memories?limit=100")
                    .catch(() => null)
                )
              );
              const combined = [];
              const seen = new Set();
              results.forEach((r) => {
                if (r && r.memories) {
                  r.memories.forEach((m) => {
                    if (!seen.has(m.id)) {
                      seen.add(m.id);
                      combined.push(m);
                    }
                  });
                }
              });
              combined.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
              allMems = combined;
              totalCount = combined.length;
            }
          }
          setBoardMemories(allMems);
          setMemoriesTotal(totalCount);
        } else {
          const res = await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(bSlug) + "/memories?limit=100");
          if (res && res.ok && res.memories) {
            setBoardMemories(res.memories);
            setMemoriesTotal(res.total || res.memories.length);
          }
        }
      } catch (err) {
        console.error("Failed to load board memories:", err);
      } finally {
        setMemoriesLoading(false);
      }
    }, [fetchJSON]);

    const loadBoardData = useCallback((boardSlug) => {
      loadTasksAndStats(boardSlug);
      loadMemories(boardSlug);
      loadSessions(boardSlug);
      loadAgents(boardSlug);
    }, [loadTasksAndStats, loadMemories, loadSessions, loadAgents]);

    const handleSelectBoard = useCallback((boardSlug) => {
      if (boardSlug === selectedBoardRef.current.slug) {
        loadBoardData(boardSlug);
      } else {
        selectBoard(boardSlug);
      }
    }, [loadBoardData, selectBoard]);

    const handleDeleteMemory = useCallback(async (memId) => {
      const ok = await confirmAction({
        title: "Delete Repository Memory",
        message: "Are you sure you want to delete this repository memory?",
        confirmLabel: "Delete Memory",
        variant: "danger"
      });
      if (!ok) return;
      try {
        const res = await fetchJSON(API_BASE + "/memories/" + encodeURIComponent(memId), { method: "DELETE" });
        if (res && res.ok) {
          setBoardMemories(prev => prev.filter(m => m.id !== memId));
          setMemoriesTotal(prev => Math.max(0, prev - 1));
          showToast("Repository memory deleted", "info");
        }
      } catch (err) {
        console.error("Failed to delete memory:", err);
        showToast("Failed to delete memory: " + (err.message || err), "error");
      }
    }, [fetchJSON, confirmAction, showToast]);

    const handleCreateMemorySubmit = useCallback(async (e) => {
      if (e && e.preventDefault) e.preventDefault();
      if (!newMemoryForm.content.trim()) {
        showToast("Memory content is required", "error");
        return;
      }
      try {
        setSubmittingMemory(true);
        const tagList = newMemoryForm.tags ? newMemoryForm.tags.split(",").map(t => t.trim()).filter(Boolean) : [];
        const payload = {
          category: newMemoryForm.category || "general",
          content: newMemoryForm.content.trim(),
          tags: tagList,
          author: newMemoryForm.author || "user",
          task_id: newMemoryForm.task_id || null
        };
        const targetBoard = (selectedBoard && selectedBoard !== "all")
          ? selectedBoard
          : (newMemoryForm.board_slug || (boards[0] ? boards[0].slug : ""));
        const res = await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(targetBoard) + "/memories", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (res && res.ok && res.memory) {
          setBoardMemories(prev => [res.memory, ...prev]);
          setMemoriesTotal(prev => prev + 1);
          setShowAddMemoryModal(false);
          setNewMemoryForm({ category: "general", content: "", tags: "", author: "user", task_id: "", board_slug: "" });
          showToast("Repository memory saved", "success");
        }
      } catch (err) {
        console.error("Failed to create memory:", err);
        showToast("Failed to create memory: " + (err.message || err), "error");
      } finally {
        setSubmittingMemory(false);
      }
    }, [fetchJSON, newMemoryForm, selectedBoard, boards, showToast]);

    // Initial load: mount only
    const initialLoadDone = useRef(false);
    useEffect(() => {
      if (initialLoadDone.current) return;
      initialLoadDone.current = true;
      loadBoards();
      loadTasksAndStats("all");
      loadCronJobs();
      loadSettings();
      loadActivities();
      loadSessions();
      loadAgents();
      loadMemories("all");
      loadSetupStatus();
    }, [loadBoards, loadTasksAndStats, loadCronJobs, loadSettings, loadActivities, loadSessions, loadAgents, loadMemories, loadSetupStatus]);

    // On selectedBoard change: reload board-specific data (tasks, stats, memories, sessions, agents)
    const prevBoardSelection = useRef(boardSelection);
    useEffect(() => {
      if (prevBoardSelection.current === boardSelection) return;
      prevBoardSelection.current = boardSelection;
      if (boardSelection === selectedBoardRef.current && selectedBoard) {
        loadBoardData(selectedBoard);
      }
    }, [boardSelection, selectedBoard, loadBoardData]);

    // Fetch activities on view switch or filter changes
    useEffect(() => {
      if (activeView === "activities") {
        loadActivities();
      }
    }, [activeView, activityActorFilter, activityActionFilter, activityBoardFilter, activityPage, loadActivities]);

    // Load session/agent data when entering the view; board changes are handled above.
    useEffect(() => {
      if (activeView !== "sessions" && activeView !== "agents") return;
      const boardSlug = selectedBoardRef.current.slug;
      loadSessions(boardSlug);
      loadAgents(boardSlug);
      loadMemories(boardSlug);
      const sTimer = setInterval(() => {
        const currentBoard = selectedBoardRef.current.slug;
        loadSessions(currentBoard);
        loadAgents(currentBoard);
      }, 3500);
      return () => clearInterval(sTimer);
    }, [activeView, loadSessions, loadAgents, loadMemories]);

    // Auto-refresh interval
    useEffect(() => {
      if (!autoRefresh) return;
      const timer = setInterval(() => {
        if (activeView === "activities") {
          loadActivities();
        } else if (activeView === "sessions" || activeView === "agents") {
          loadSessions(selectedBoard);
          loadAgents(selectedBoard);
        } else {
          loadTasksAndStats(selectedBoard);
        }
      }, 8000);
      return () => clearInterval(timer);
    }, [autoRefresh, activeView, selectedBoard, loadTasksAndStats, loadActivities, loadSessions, loadAgents]);

    const liveAgents = useMemo(() => activitiesAgents.length > 0 ? activitiesAgents : [
        { id: "zf-orchestrator", name: "zf-orchestrator", role: "Architecture & Scanner", status: "idle" },
        { id: "zf-builder", name: "zf-builder", role: "Implementation & Tests", status: "idle" },
        { id: "zf-reviewer", name: "zf-reviewer", role: "PR & Quality Gate", status: "idle" },
        { id: "dispatcher", name: "dispatcher", role: "Supervisor Engine", status: "active" }
      ], [activitiesAgents]);

    const hasActiveAgents = liveAgents.some((a) => a.status === "active" && a.id !== "dispatcher");

    const effectiveActivities = useMemo(() => {
      let list = activities || [];

      if (activityActorFilter && activityActorFilter !== "all") {
        list = list.filter((item) => {
          if (activityActorFilter === "user") {
            return item.actor === "user";
          }
          if (activityActorFilter === "other") {
            return item.actor === "other" || !["zf-orchestrator", "zf-builder", "zf-reviewer", "dispatcher", "user"].includes(item.actor);
          }
          return item.actor === activityActorFilter;
        });
      }
      if (activityActionFilter && activityActionFilter !== "all") {
        list = list.filter((item) => item.action === activityActionFilter);
      }
      if (activityBoardFilter && activityBoardFilter !== "all") {
        list = list.filter((item) => item.board_slug === activityBoardFilter);
      }
      if (activitySearchQuery && activitySearchQuery.trim()) {
        const q = activitySearchQuery.toLowerCase().trim();
        list = list.filter((item) =>
          (item.details || "").toLowerCase().includes(q) ||
          (item.task_title || "").toLowerCase().includes(q) ||
          (item.task_id || "").toLowerCase().includes(q) ||
          (item.actor || "").toLowerCase().includes(q) ||
          (item.action || "").toLowerCase().includes(q)
        );
      }
      return list;
    }, [activities, activityActorFilter, activityActionFilter, activityBoardFilter, activitySearchQuery]);

    const effectiveFilterOptions = useMemo(() => {
      const opts = {
        actors: ["zf-orchestrator", "zf-builder", "zf-reviewer", "dispatcher", "user", "other"],
        actions: ["start", "worker_done", "pr_opened", "merged", "scan", "comment", "move", "unblock", "promote", "approved", "changes_requested"],
        boards: boards.map((b) => (typeof b === "string" ? b : b.slug || b.name)).filter(Boolean)
      };
      if (activitiesFilterOptions.actions && activitiesFilterOptions.actions.length > 0) {
        opts.actions = Array.from(new Set([...opts.actions, ...activitiesFilterOptions.actions]));
      }
      if (activitiesFilterOptions.boards && activitiesFilterOptions.boards.length > 0) {
        opts.boards = Array.from(new Set([...opts.boards, ...activitiesFilterOptions.boards]));
      }
      if (activities && activities.length > 0) {
        activities.forEach((a) => {
          if (a.board_slug && !opts.boards.includes(a.board_slug)) opts.boards.push(a.board_slug);
          if (a.action && !opts.actions.includes(a.action)) opts.actions.push(a.action);
        });
      }
      return opts;
    }, [activitiesFilterOptions, boards, activities]);

    const effectiveStats = useMemo(() => {
      if (activitiesStats && activitiesStats.total_activities !== undefined) {
        return activitiesStats;
      }
      return {
        total_activities: effectiveActivities.length,
        actions_today: effectiveActivities.length,
        active_agents: liveAgents.filter((a) => a.status === "active" && a.id !== "dispatcher").length,
        action_breakdown: {}
      };
    }, [activitiesStats, effectiveActivities.length, liveAgents]);

    // Filtered Tasks
    const filteredTasks = useMemo(() => {
      return tasks.filter((t) => {
        if (assigneeFilter !== "all" && t.assignee !== assigneeFilter) return false;
        if (priorityFilter !== "all" && t.priority !== priorityFilter) return false;
        if (prFilter === "has_pr" && (!t.pr_url || !t.pr_url.trim())) return false;
        if (searchQuery.trim()) {
          const q = searchQuery.toLowerCase();
          const matchTitle = (t.title || "").toLowerCase().includes(q);
          const matchDesc = (t.description || "").toLowerCase().includes(q);
          const matchId = (t.id || "").toLowerCase().includes(q);
          const matchPr = (t.pr_url || "").toLowerCase().includes(q);
          const matchBranch = (t.branch_name || "").toLowerCase().includes(q);
          if (!matchTitle && !matchDesc && !matchId && !matchPr && !matchBranch) return false;
        }
        return true;
      });
    }, [tasks, assigneeFilter, priorityFilter, prFilter, searchQuery]);

    // Filtered Cron Jobs
    const filteredCronJobs = useMemo(() => {
      return cronJobs.filter((job) => {
        const isScanner = job.id.startsWith("zero-factory-improvement-scanner-") || job.category === "scanner";
        const isOpenWiki = job.id.startsWith("zero-factory-openwiki-update-") || job.category === "openwiki";
        if (cronFilterTab === "core" && (isScanner || isOpenWiki)) return false;
        if (cronFilterTab === "scanners" && !isScanner) return false;
        if (cronFilterTab === "openwiki" && !isOpenWiki) return false;
        if (cronSearchQuery.trim()) {
          const q = cronSearchQuery.toLowerCase();
          const matchName = (job.name || "").toLowerCase().includes(q);
          const matchId = (job.id || "").toLowerCase().includes(q);
          const matchWorkdir = (job.workdir || "").toLowerCase().includes(q);
          if (!matchName && !matchId && !matchWorkdir) return false;
        }
        return true;
      });
    }, [cronJobs, cronFilterTab, cronSearchQuery]);

    // Tasks grouped by column
    const tasksByColumn = useMemo(() => {
      const map = { human: [], todo: [], running: [], done: [] };
      const prioOrder = { P0: 0, P1: 1, P2: 2, P3: 3 };
      filteredTasks.forEach((t) => {
        const col = t.ui_column || (
          (t.status === "blocked" || (t.status === "triage" && t.assignee === "human"))
            ? "human"
            : t.status === "triage"
              ? "todo"
              : (t.status || "human")
        );
        if (map[col]) {
          map[col].push(t);
        } else {
          map["human"].push(t);
        }
      });
      map.human.sort((a, b) => {
        const urgA = (STAGE_META[a.stage] && STAGE_META[a.stage].urgency !== undefined) ? STAGE_META[a.stage].urgency : 5;
        const urgB = (STAGE_META[b.stage] && STAGE_META[b.stage].urgency !== undefined) ? STAGE_META[b.stage].urgency : 5;
        if (urgA !== urgB) return urgA - urgB;
        const pA = prioOrder[a.priority || "P2"] ?? 2;
        const pB = prioOrder[b.priority || "P2"] ?? 2;
        return pA - pB;
      });
      return map;
    }, [filteredTasks]);

    const requestTaskMove = async (task, status) => {
      const noPr = status === "done" && !task.pr_url;
      if (noPr && !await confirmAction({
        title: "Close without a PR?",
        message: "This marks the task Done without opening or merging a pull request.",
        confirmLabel: "Close without PR",
        variant: "danger"
      })) return false;
      await fetchJSON(API_BASE + "/tasks/" + task.id + "/move", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status, actor: "user", no_pr: noPr })
      });
      return true;
    };

    // Drag & Drop Handlers
    const handleDragStart = (e, task) => {
      e.dataTransfer.setData("text/plain", task.id);
      e.dataTransfer.effectAllowed = "move";
    };

    const handleDragOver = (e, colId) => {
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      if (dragOverCol !== colId) {
        setDragOverCol(colId);
      }
    };

    const handleDragLeave = (e) => {
      e.preventDefault();
      setDragOverCol(null);
    };

    const handleDrop = async (e, targetStatus) => {
      e.preventDefault();
      setDragOverCol(null);
      const taskId = e.dataTransfer.getData("text/plain");
      if (!taskId) return;

      const current = tasks.find((t) => t.id === taskId);
      const currentCol = current ? (current.ui_column || current.status) : null;
      if (!current || currentCol === targetStatus) return;

      try {
        if (!await requestTaskMove(current, targetStatus)) return;
        showToast("Task " + taskId + " moved to " + targetStatus, "success");
        loadTasksAndStats();
      } catch (err) {
        showToast("Failed to move task: " + err.message, "error");
        loadTasksAndStats();
      }
    };

    // Advance task to next stage
    const handleAdvanceTask = async (task, e) => {
      if (e) e.stopPropagation();
      const nextStatus = NEXT_STATUS_MAP[task.status] || "todo";
      try {
        if (!await requestTaskMove(task, nextStatus)) return;
        showToast("Task " + task.id + " advanced to " + nextStatus, "success");
        loadTasksAndStats();
        if (selectedTask && selectedTask.id === task.id) {
          reloadSelectedTask(task.id);
        }
      } catch (err) {
        showToast("Error advancing task: " + err.message, "error");
      }
    };

    // Triage task (Grill-with-Docs or Sequential EGM)
    const handleTriageTask = async (taskId, mode = "grill", e) => {
      if (e) e.stopPropagation();
      try {
        await fetchJSON(API_BASE + "/tasks/" + taskId + "/triage", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode })
        });
        const label = mode === "egm" ? "🐘 Sequential EGM spec drafting" : "🧭 Grill-with-Docs triage";
        showToast(label + " dispatched to zf-orchestrator", "success");
        loadTasksAndStats();
        if (selectedTask && selectedTask.id === taskId) {
          reloadSelectedTask(taskId);
        }
      } catch (err) {
        showToast("Triage dispatch failed: " + err.message, "error");
      }
    };

    // Task Details
    const closeTaskDetails = () => {
      detailRequestRef.current = null;
      setSelectedTask(null);
      setCommentPageBusy(false);
    };

    const loadTaskDetails = async (taskId) => {
      const previous = detailRequestRef.current;
      const sameSelection = previous?.taskId === taskId;
      if (!sameSelection) setSelectedTask(null);
      const request = { taskId, busy: true, selection: sameSelection ? previous.selection : {} };
      detailRequestRef.current = request;
      setCommentPageBusy(true);
      try {
        const pipelineStatusRequestedAt = performance.now();
        const connectionId = getRequestConnectionId();
        const res = await fetchJSON(API_BASE + "/tasks/" + taskId);
        if (detailRequestRef.current === request && res?.task) {
          setSelectedSessionIdx(0);
          setSelectedTask({
            ...res.task,
            sessionConnectionId: res.task.session_progress ? connectionId : null,
            pipelineStatusRequestedAt,
            comments: [...res.task.comments].reverse(),
          });
          setDetailVersion(version => version + 1);
        }
      } catch (err) {
        if (detailRequestRef.current === request) showToast("Failed to load task details", "error");
      } finally {
        if (detailRequestRef.current === request) {
          request.busy = false;
          setCommentPageBusy(false);
        }
      }
    };

    // Mutation callbacks from the modal must not reopen it after navigation.
    const currentDetailRequest = detailRequestRef.current;
    const reloadSelectedTask = (taskId) => {
      if (currentDetailRequest?.taskId === taskId && detailRequestRef.current?.selection === currentDetailRequest.selection) {
        return loadTaskDetails(taskId);
      }
    };

    const loadOlderComments = async () => {
      const request = detailRequestRef.current;
      const cursor = selectedTask?.next_cursor;
      if (!request || request.busy || request.taskId !== selectedTask?.id || !cursor) return;
      request.busy = true;
      setCommentPageBusy(true);
      try {
        const query = new URLSearchParams({ before_created_at: cursor.created_at, before_id: cursor.id });
        const page = await fetchJSON(`${API_BASE}/tasks/${request.taskId}/comments?${query}`);
        if (detailRequestRef.current !== request) return;
        setSelectedTask(prev => ({
          ...prev,
          comments: [...page.comments].reverse().concat(prev.comments),
          comment_count: page.comment_count,
          next_cursor: page.next_cursor
        }));
      } catch (err) {
        if (detailRequestRef.current === request) showToast("Failed to load older comments", "error");
      } finally {
        if (detailRequestRef.current === request) {
          request.busy = false;
          setCommentPageBusy(false);
        }
      }
    };

    const readSessionProgress = async (taskId) => {
      const request = detailRequestRef.current;
      if (request?.taskId !== taskId || request.busy || request.readingSession) return false;
      request.readingSession = true;
      try {
        let task;
        let connectionId;
        let pipelineStatusRequestedAt = performance.now();
        try {
          connectionId = getRequestConnectionId();
          task = await fetchJSON(API_BASE + "/tasks/" + taskId + "/session");
        } catch (err) {
          if (detailRequestRef.current !== request) return false;
          pipelineStatusRequestedAt = performance.now();
          connectionId = getRequestConnectionId();
          task = (await fetchJSON(API_BASE + "/tasks/" + taskId))?.task;
        }
        if (!task || detailRequestRef.current !== request) return false;
        const { status, stage, ui_column, pr_url, metadata, assignee, parents, children, interview_question_id, pipeline_status, session_progress, spec_approval_open, spec_approval_required } = task;
        setSelectedTask(prev => prev?.id === taskId ? {
          ...prev,
          ...(stage ? {
            status, stage, ui_column, pr_url, metadata, assignee, parents, children,
            interview_question_id, pipeline_status, pipelineStatusRequestedAt, spec_approval_open, spec_approval_required,
            sessionVersion: (prev.sessionVersion ?? 0) + 1
          } : {}),
          ...(session_progress ? { session_progress, sessionConnectionId: connectionId } : {}),
        } : prev);
        return Boolean(session_progress);
      } finally {
        request.readingSession = false;
      }
    };

    const refreshSessionProgress = async (taskId) => {
      try {
        if (await readSessionProgress(taskId)) {
          showToast("Session progress updated", "success");
        } else {
          showToast("No active session details found", "info");
        }
      } catch (err) {
        showToast("Failed to refresh session: " + (err.message || err), "error");
      }
    };

    // Refresh the projection without replacing paginated discussion or form state.
    const openTaskId = selectedTask?.id;
    const runningTaskOpen = selectedTask?.status === "running";
    useEffect(() => {
      if (!openTaskId || (!runningTaskOpen && !autoRefresh)) return;
      const timer = setInterval(() => readSessionProgress(openTaskId).catch(() => {}), runningTaskOpen ? 3500 : 8000);
      return () => clearInterval(timer);
    }, [openTaskId, runningTaskOpen, autoRefresh]);

    // Create Task
    const handleCreateTaskSubmit = async (e) => {
      e.preventDefault();
      if (!newTaskForm.title.trim()) return;

      try {
        setIsSubmittingTask(true);
        const chosenBoard = (newTaskForm.board_slug && newTaskForm.board_slug !== "all")
          ? newTaskForm.board_slug
          : (selectedBoard && selectedBoard !== "all"
            ? selectedBoard
            : (boards[0] ? boards[0].slug : ""));
        const chosenBoardObj = (boards || []).find((b) => b.slug === chosenBoard);
        const chosenRepos = (chosenBoardObj && chosenBoardObj.repositories) || [];
        const defaultRepo = chosenRepos[0];
        const targetRepoAlias = (newTaskForm.repo_alias || (defaultRepo ? defaultRepo.repo_alias : "")).trim() || undefined;

        const payload = {
          ...newTaskForm,
          repo_alias: targetRepoAlias,
          target_repos: newTaskForm.target_repos && newTaskForm.target_repos.length > 0
            ? newTaskForm.target_repos
            : (targetRepoAlias ? [targetRepoAlias] : undefined),
          pr_url: newTaskForm.pr_url && newTaskForm.pr_url.trim() ? newTaskForm.pr_url.trim() : null,
          board_slug: chosenBoard
        };
        const res = await fetchJSON(API_BASE + "/tasks", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        showToast("Task " + res.id + " created!", "success");
        setShowNewTaskModal(false);
        setNewTaskForm({
          title: "",
          description: "",
          status: "triage",
          priority: "P2",
          assignee: "unassigned",
          tenant: "",
          pr_url: "",
          board_slug: "",
          repo_alias: "",
          target_repos: []
        });
        loadTasksAndStats();
      } catch (err) {
        showToast("Failed to create task: " + err.message, "error");
      } finally {
        setIsSubmittingTask(false);
      }
    };

    // Create Board
    const handleCreateBoardSubmit = async (e) => {
      e.preventDefault();
      const validRepos = (newBoardForm.repositories || []).filter((r) => r.git_url && r.git_url.trim());
      const firstUrl = validRepos[0]?.git_url || (newBoardForm.git_url || "").trim();
      if (!firstUrl && validRepos.length === 0) {
        showToast("Please enter at least one Remote Git URL", "warning");
        return;
      }

      const explicitSlug = (newBoardForm.slug || "").trim().toLowerCase()
        .replace(/[^a-z0-9_-]/g, "-")
        .replace(/-+/g, "-")
        .replace(/^-|-$/g, "");
      const fallbackSlug = computeGitSlug(firstUrl) || (validRepos[0]?.repo_alias || "").trim();
      const targetSlug = explicitSlug || fallbackSlug;

      if (!targetSlug) {
        const msg = "Please enter a valid Board Slug or Git URL.";
        setCreateBoardError(msg);
        showToast(msg, "warning");
        return;
      }

      if (boards.some((b) => b.slug === targetSlug)) {
        const msg = "Board '" + targetSlug + "' already exists. Please choose a different board slug.";
        setCreateBoardError(msg);
        showToast(msg, "warning");
        return;
      }

      setCreateBoardError("");
      setIsSubmittingBoard(true);

      try {
        const formattedRepos = validRepos.map((r) => ({
          repo_alias: (r.repo_alias || computeGitSlug(r.git_url) || "main").trim(),
          git_url: r.git_url.trim(),
          target_branch: (r.target_branch || "main").trim(),
          additional_reviewer_usernames: typeof r.additional_reviewer_usernames === "string"
            ? r.additional_reviewer_usernames.split(",").map((name) => name.trim()).filter(Boolean)
            : (r.additional_reviewer_usernames || [])
        }));

        const res = await fetchJSON(API_BASE + "/boards", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            slug: targetSlug,
            description: (newBoardForm.description || "").trim(),
            architecture: (newBoardForm.architecture || "").trim(),
            max_concurrent_running: Math.max(1, parseInt(newBoardForm.max_concurrent_running, 10) || 1),
            auto_record_memory: Boolean(newBoardForm.auto_record_memory !== false),
            automerge: Boolean(newBoardForm.automerge),
            auto_setup_precommit: Boolean(newBoardForm.auto_setup_precommit !== false),
            repositories: formattedRepos.length > 0 ? formattedRepos : [{
              repo_alias: targetSlug,
              git_url: firstUrl,
              target_branch: (newBoardForm.target_branch || "main").trim(),
              additional_reviewer_usernames: (newBoardForm.additional_reviewer_usernames || "").split(",").map((name) => name.trim()).filter(Boolean)
            }]
          })
        });
        const createdSlug = (res && res.slug) ? res.slug : targetSlug;
        showToast("Board '" + createdSlug + "' created!", "success");
        setShowNewBoardModal(false);
        setNewBoardForm({
          slug: "",
          git_url: "",
          description: "",
          target_branch: "main",
          repositories: [
            { repo_alias: "", git_url: "", target_branch: "main", additional_reviewer_usernames: "" }
          ],
          architecture: "",
          max_concurrent_running: 1,
          auto_record_memory: true,
          automerge: false,
          additional_reviewer_usernames: "",
          auto_setup_precommit: true
        });
        setCreateBoardError("");
        await loadBoards();
        selectBoard(createdSlug);
      } catch (err) {
        const msg = (err && err.message) ? err.message : "Failed to create board";
        setCreateBoardError(msg);
        showToast("Failed to create board: " + msg, "error");
      } finally {
        setIsSubmittingBoard(false);
      }
    };

    // Test Git Clone
    const handleTestClone = async (gitUrl, slug, repoAlias) => {
      const url = (gitUrl || "").trim();
      if (!url) {
        setCloneTestResult({ ok: false, message: "Please enter a Remote Git URL to test" });
        return;
      }
      setIsTestingClone(true);
      setCloneTestResult(null);
      try {
        const res = await fetchJSON(API_BASE + "/boards/test-clone", {
          method: "POST",
          timeoutMs: TEST_CLONE_TIMEOUT_MS,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ git_url: url, slug: slug || undefined, repo_alias: repoAlias || undefined })
        });
        if (res && res.ok) {
          setCloneTestResult({ ok: true, message: res.message || "Git clone verified successfully!" });
        } else {
          setCloneTestResult({ ok: false, message: (res && (res.detail || res.error || res.message)) || "Git clone test failed" });
        }
      } catch (err) {
        setCloneTestResult({ ok: false, message: (err && (err.detail || err.message)) || String(err) });
      } finally {
        setIsTestingClone(false);
      }
    };

    // Open Edit Board Modal
    const handleOpenEditBoard = (targetSlug) => {
      const slugToEdit = (typeof targetSlug === "string" && targetSlug) ? targetSlug : selectedBoard;
      if (!slugToEdit || slugToEdit === "all") return;
      const curr = boards.find((b) => b.slug === slugToEdit);
      if (curr) {
        setCloneTestResult(null);
        setEditBoardForm({
          slug: curr.slug || "",
          description: curr.description || "",
          git_url: curr.git_url || "",
          target_branch: curr.target_branch || "main",
          architecture: curr.architecture || "",
          repositories: curr.repositories || [],
          max_concurrent_running: (typeof curr.max_concurrent_running === "number" && curr.max_concurrent_running >= 1) ? curr.max_concurrent_running : 1,
          auto_record_memory: curr.auto_record_memory !== false,
          automerge: Boolean(curr.automerge),
          additional_reviewer_usernames: Array.isArray(curr.additional_reviewer_usernames) ? curr.additional_reviewer_usernames.join(", ") : ""
        });
        (curr.repositories || []).forEach((r) => {
          loadPrecommitStatus(curr.slug, r.repo_alias);
          loadOpenwikiStatus(curr.slug, r.repo_alias);
          loadGhIssuesStatus(curr.slug, r.repo_alias);
        });
        loadPrecommitStatus(curr.slug);
        loadOpenwikiStatus(curr.slug);
        loadGhIssuesStatus(curr.slug);
        setShowEditBoardModal(true);
      }
    };

    // Update Board Submit
    const handleUpdateBoardSubmit = async (e) => {
      e.preventDefault();
      if (!editBoardForm.slug) return;

      try {
        const formattedRepos = (editBoardForm.repositories || []).map((r) => ({
          repo_alias: (r.repo_alias || "").trim(),
          git_url: (r.git_url || "").trim(),
          target_branch: (r.target_branch || "main").trim(),
          additional_reviewer_usernames: typeof r.additional_reviewer_usernames === "string"
            ? r.additional_reviewer_usernames.split(",").map((name) => name.trim()).filter(Boolean)
            : (r.additional_reviewer_usernames || [])
        }));

        await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(editBoardForm.slug), {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            description: (editBoardForm.description || "").trim(),
            architecture: (editBoardForm.architecture || "").trim(),
            max_concurrent_running: Math.max(1, parseInt(editBoardForm.max_concurrent_running, 10) || 1),
            auto_record_memory: Boolean(editBoardForm.auto_record_memory !== false),
            automerge: Boolean(editBoardForm.automerge),
            repositories: formattedRepos
          })
        });
        showToast("Board '" + editBoardForm.slug + "' updated!", "success");
        setShowEditBoardModal(false);
        await loadBoards();
      } catch (err) {
        showToast("Failed to update board: " + err.message, "error");
      }
    };

    // Board Repository Management Handlers
    const handleAddBoardRepo = async (slug, repoData) => {
      try {
        await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(slug) + "/repositories", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(repoData)
        });
        showToast("Repository '" + repoData.repo_alias + "' added to board", "success");
        await loadBoards();
        const updatedBoards = await fetchJSON(API_BASE + "/boards");
        if (updatedBoards && updatedBoards.boards) {
          const b = updatedBoards.boards.find((x) => x.slug === slug);
          if (b) setEditBoardForm((prev) => ({ ...prev, repositories: b.repositories || [] }));
        }
      } catch (err) {
        showToast("Failed to add repository: " + err.message, "error");
      }
    };

    const handleDeleteBoardRepo = async (slug, repoAlias) => {
      try {
        await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(slug) + "/repositories/" + encodeURIComponent(repoAlias), {
          method: "DELETE"
        });
        showToast("Repository '" + repoAlias + "' removed from board", "info");
        await loadBoards();
        const updatedBoards = await fetchJSON(API_BASE + "/boards");
        if (updatedBoards && updatedBoards.boards) {
          const b = updatedBoards.boards.find((x) => x.slug === slug);
          if (b) setEditBoardForm((prev) => ({ ...prev, repositories: b.repositories || [] }));
        }
      } catch (err) {
        showToast("Failed to remove repository: " + err.message, "error");
      }
    };

    // Delete Board
    const handleDeleteBoard = async () => {
      if (!selectedBoard || selectedBoard === "all") return;
      const ok = await confirmAction({
        title: "Delete Board",
        message: "Are you sure you want to delete board \"" + selectedBoard + "\"?\n\nThis will permanently remove the board, all its tasks, and clear its scheduled improvement scanner job.",
        confirmLabel: "Delete Board",
        variant: "danger"
      });
      if (!ok) return;

      try {
        await fetchJSON(API_BASE + "/boards/" + encodeURIComponent(selectedBoard), {
          method: "DELETE"
        });
        showToast("Board '" + selectedBoard + "' deleted and scanner cron cleared", "info");
        setShowEditBoardModal(false);
        const remaining = boards.filter((b) => b.slug !== selectedBoard);
        setBoards(remaining);
        selectBoard(remaining.length > 0 ? "all" : "");
        if (remaining.length === 0) setShowNewBoardModal(true);
        await loadBoards();
      } catch (err) {
        showToast("Failed to delete board: " + err.message, "error");
      }
    };

    // Add Comment
    const handleAddCommentSubmit = async (e) => {
      e.preventDefault();
      if (!newCommentText.trim() || !selectedTask) return;

      try {
        await fetchJSON(API_BASE + "/tasks/" + selectedTask.id + "/comments", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ author: "user", body: newCommentText.trim() })
        });
        if (detailRequestRef.current?.selection === currentDetailRequest?.selection) setNewCommentText("");
        reloadSelectedTask(selectedTask.id);
        showToast("Comment posted", "success");
      } catch (err) {
        showToast("Failed to post comment: " + err.message, "error");
      }
    };

    // Delete Task
    const handleDeleteTask = async (taskId) => {
      const ok = await confirmAction({
        title: "Delete Task",
        message: "Are you sure you want to delete task " + taskId + "?",
        confirmLabel: "Delete Task",
        variant: "danger"
      });
      if (!ok) return;
      try {
        await fetchJSON(API_BASE + "/tasks/" + taskId, { method: "DELETE" });
        showToast("Task " + taskId + " deleted", "info");
        if (detailRequestRef.current?.taskId === taskId) closeTaskDetails();
        loadTasksAndStats();
      } catch (err) {
        showToast("Failed to delete task: " + err.message, "error");
      }
    };

    // Stop / Abort AI Session
    const stopTaskSession = async (taskId, sessionId, expectedExecutionId) => {
      const targetLabel = taskId ? ("Task " + taskId) : ("Session " + (sessionId ? sessionId.slice(0, 8) + "..." : ""));
      const ok = await confirmAction({
        title: "Stop AI Session",
        message: "Are you sure you want to stop this running AI session for " + targetLabel + "? The active worker process group will be safely terminated.",
        confirmLabel: "Stop Session",
        variant: "danger"
      });
      if (!ok) return;
      const stopKey = sessionId || taskId;
      setStoppingSessionId(stopKey);
      try {
        let res;
        if (taskId) {
          const query = expectedExecutionId ? "?expected_execution_id=" + encodeURIComponent(expectedExecutionId) : "";
          res = await fetchJSON(API_BASE + "/tasks/" + encodeURIComponent(taskId) + "/stop" + query, { method: "POST" });
        } else if (sessionId) {
          res = await fetchJSON(API_BASE + "/sessions/" + encodeURIComponent(sessionId) + "/stop", { method: "POST" });
        }
        showToast(res?.message || "AI session stopped successfully", "info");
        loadTasksAndStats();
        if (activeView === "sessions") {
          loadSessions();
        }
        if (activeView === "agents") {
          loadAgents();
        }
        if (selectedTask && (!taskId || selectedTask.id === taskId)) {
          reloadSelectedTask(selectedTask.id);
        }
      } catch (err) {
        showToast("Failed to stop session: " + err.message, "error");
      } finally {
        setStoppingSessionId(null);
      }
    };
    const handleStopTaskSession = (taskId, sessionId) => stopTaskSession(taskId, sessionId);
    const handleStopProjectedWorker = (taskId, executionId) => stopTaskSession(taskId, null, executionId);

    // Run Dispatcher (single cycle)
    const handleRunDispatcher = async () => {
      setIsDispatching(true);
      try {
        const res = await fetchJSON(API_BASE + "/dispatch/run", {
          method: "POST",
          timeoutMs: DISPATCH_CYCLE_TIMEOUT_MS,
        });
        if (!res.ok) throw new Error(res.error || res.message);
        if (res.skipped) {
          showToast(dispatchSkipMessage(res.reason));
          return;
        }
        showToast(res.message || "Dispatch cycle finished", "success");
        loadTasksAndStats();
      } catch (err) {
        showToast("Dispatch error: " + err.message, "error");
      } finally {
        setIsDispatching(false);
      }
    };

    // Start / Stop continuous background dispatcher loop
    const handleStartDispatcher = async () => {
      setIsTogglingDispatcher(true);
      try {
        const res = await fetchJSON(API_BASE + "/dispatch/start", { method: "POST" });
        showToast(res.message || "Background dispatcher started", "success");
        await loadSetupStatus();
        loadTasksAndStats();
      } catch (err) {
        showToast("Failed to start dispatcher: " + err.message, "error");
      } finally {
        setIsTogglingDispatcher(false);
      }
    };

    const handleStopDispatcher = async () => {
      setIsTogglingDispatcher(true);
      try {
        const res = await fetchJSON(API_BASE + "/dispatch/stop", { method: "POST" });
        showToast(res.message || "Background dispatcher stopped", "info");
        await loadSetupStatus();
      } catch (err) {
        showToast("Failed to stop dispatcher: " + err.message, "error");
      } finally {
        setIsTogglingDispatcher(false);
      }
    };


  return React.createElement(
    "div",
    { className: "zerofactory-root w-full" },
    React.createElement(
      "div",
      {
        className: "max-w-[1600px] mx-auto p-4 md:p-6 space-y-6 text-slate-100 font-sans antialiased" +
          (isDesktopLayout ? "" : " min-h-screen"),
      },
      React.createElement(Header, {
        activeView,
        setActiveView,
        hasActiveAgents,
        sessionsList: sessionsResult.sessions,
        agentsList,
        boards,
        selectedBoard,
        onSelectBoard: handleSelectBoard,
        handleOpenEditBoard,
        handleOpenNewBoardModal,
        setShowCronModal,
        loadCronJobs,
        cronSchedulerEnabled,
        cronJobs,
        setShowSettingsModal,
        loadSettings,
        setShowNewTaskModal,
        setNewTaskForm,
        isDispatching,
        handleRunDispatcher,
        setupStatus,
        isTogglingDispatcher,
        handleStartDispatcher,
        handleStopDispatcher,
        loadBoards
      }),
      activeView === "activities"
        ? React.createElement(ActivitiesView, {
            activities,
            activitiesTotal,
            activitiesAgents,
            activitiesStats,
            activitiesFilterOptions,
            activitiesLoading,
            activityActorFilter,
            setActivityActorFilter,
            activityActionFilter,
            setActivityActionFilter,
            activityBoardFilter,
            setActivityBoardFilter,
            activitySearchQuery,
            setActivitySearchQuery,
            loadActivities,
            boards,
            setActiveView,
            loadTaskDetails,
            tasks,
            liveAgents,
            effectiveActivities,
            effectiveStats,
            effectiveFilterOptions,
            activityPage,
            setActivityPage,
            activityLimit,
            activityViewMode,
            setActivityViewMode,
            autoRefresh,
            setAutoRefresh,
            expandedActivityId,
            setExpandedActivityId,
            isDispatching,
            handleRunDispatcher
          })
        : activeView === "instructions"
          ? React.createElement(InstructionsView, {
              instructionTab,
              setInstructionTab,
              setActiveView
            })
          : (activeView === "sessions" || activeView === "agents")
            ? React.createElement(SessionsView, {
                selectedBoard,
                sessionsResult,
                sessionsLoading,
                sessionsAgentFilter,
                setSessionsAgentFilter,
                sessionsStatusFilter,
                setSessionsStatusFilter,
                sessionsSearchQuery,
                setSessionsSearchQuery,
                stoppingSessionId,
                handleStopTaskSession,
                loadSessions,
                tasks,
                agentsSubTab,
                setAgentsSubTab,
                boardMemories,
                memoriesLoading,
                memoriesTotal,
                loadMemories,
                memoryCategoryFilter,
                setMemoryCategoryFilter,
                memorySearchQuery,
                setMemorySearchQuery,
                showAddMemoryModal,
                setShowAddMemoryModal,
                newMemoryForm,
                setNewMemoryForm,
                handleCreateMemorySubmit,
                submittingMemory,
                handleDeleteMemory,
                setActiveView,
                selectedSessionIdx,
                setSelectedSessionIdx,
                agentsList,
                agentsLoading,
                loadAgents,
                loadTaskDetails,
                boards,
                showToast,
                loadBoards
              })
            : boards.length === 0
              ? React.createElement(EmptyBoardState, {
                  onNewBoard: () => setShowNewBoardModal(true),
                  onInstructions: () => setActiveView("instructions")
                })
              : React.createElement(
                  "div",
                  { className: "space-y-6" },
                  React.createElement(StatsBar, { stats, prFilter, setPrFilter }),
                  React.createElement(FilterBar, {
                    searchQuery,
                    setSearchQuery,
                    assigneeFilter,
                    setAssigneeFilter,
                    priorityFilter,
                    setPriorityFilter,
                    prFilter,
                    setPrFilter,
                    stats,
                    autoRefresh,
                    setAutoRefresh,
                    isSyncingIssues,
                    onSyncIssues: () => handleSyncIssues()
                  }),
                  React.createElement(SetupBanners, {
                    selectedBoard,
                    setupStatus,
                    isTogglingDispatcher,
                    handleStartDispatcher,
                    isSyncingProfiles,
                    handleSyncProfiles,
                    precommitStatus,
                    openwikiStatus,
                    ghIssuesStatus,
                    isSettingUpPrecommit,
                    handleTriggerPrecommitSetup,
                    isSettingUpOpenwiki,
                    handleTriggerOpenwikiSetup,
                    isSettingUpGhIssues,
                    handleTriggerGhIssuesSetup
                  }),
                  React.createElement(KanbanBoard, {
                    tasksByColumn,
                    doneArchiveDays: settingsForm.done_archive_days ?? 7,
                    dragOverCol,
                    handleDragOver,
                    handleDragLeave,
                    handleDrop,
                    handleDragStart,
                    loadTaskDetails,
                    selectedBoard,
                    currentBoard: boards.find(b => b.slug === selectedBoard),
                    stoppingSessionId,
                    handleStopProjectedWorker,
                    handleAdvanceTask,
                    handleTriageTask
                  })
                ),
      React.createElement(TaskDetailModal, {
        key: selectedTask?.id,
        selectedTask,
        closeTaskDetails,
        detailVersion,
        commentPageBusy,
        loadOlderComments,
        boards,
        tasks,
        handleDeleteTask,
        handleStopProjectedWorker,
        stoppingSessionId,
        newCommentText,
        setNewCommentText,
        handleAddCommentSubmit,
        loadTasksAndStats,
        loadTaskDetails: reloadSelectedTask,
        requestTaskMove,
        showToast,
        selectedSessionIdx,
        setSelectedSessionIdx,
        refreshSessionProgress,
        handleAdvanceTask,
        handleTriageTask,
        promptAction
      }),
      React.createElement(NewTaskModal, {
        showNewTaskModal,
        setShowNewTaskModal,
        newTaskForm,
        setNewTaskForm,
        handleCreateTaskSubmit,
        isSubmittingTask,
        boards,
        selectedBoard
      }),
      React.createElement(NewBoardModal, {
        showNewBoardModal,
        setShowNewBoardModal,
        newBoardForm,
        setNewBoardForm,
        handleCreateBoardSubmit,
        isSubmittingBoard,
        boards,
        setActiveView,
        createBoardError,
        setCreateBoardError,
        isTestingClone,
        handleTestClone,
        cloneTestResult,
        setCloneTestResult
      }),
      React.createElement(EditBoardModal, {
        showEditBoardModal,
        setShowEditBoardModal,
        editBoardForm,
        setEditBoardForm,
        handleUpdateBoardSubmit,
        handleDeleteBoard,
        isSubmittingBoard,
        selectedBoard,
        isTestingClone,
        handleTestClone,
        cloneTestResult,
        setCloneTestResult,
        precommitStatuses,
        precommitStatus,
        isSettingUpPrecommit,
        handleTriggerPrecommitSetup,
        openwikiStatuses,
        openwikiStatus,
        isSettingUpOpenwiki,
        handleTriggerOpenwikiSetup,
        ghIssuesStatuses,
        ghIssuesStatus,
        isSettingUpGhIssues,
        handleTriggerGhIssuesSetup,
        handleAddBoardRepo,
        handleDeleteBoardRepo,
        confirmAction
      }),
      React.createElement(SettingsModal, {
        showSettingsModal,
        setShowSettingsModal,
        settingsForm,
        setSettingsForm,
        handleSaveSettings,
        isSavingSettings,
        isTestingLangfuse,
        handleTestLangfuse,
        langfuseTestResult,
        showLangfuseSecret,
        setShowLangfuseSecret,
        isSyncingProfiles,
        handleSyncProfiles,
        syncProfilesResult,
        syncForce,
        setSyncForce
      }),
      React.createElement(CronModal, {
        showCronModal,
        setShowCronModal,
        cronJobs,
        cronSchedulerEnabled,
        loadingCron,
        cronFilterTab,
        setCronFilterTab,
        cronSearchQuery,
        setCronSearchQuery,
        runningCronId,
        handleRunCronJob,
        editingCronId,
        setEditingCronId,
        cronEditForms,
        setCronEditForms,
        handleSaveCronJob,
        handleToggleCronJob,
        handleToggleCronScheduler,
        handleResetCronJob,
        handleSyncAllCron,
        loadCronJobs
      }),
      React.createElement(AddMemoryModal, {
        showAddMemoryModal,
        setShowAddMemoryModal,
        newMemoryForm,
        setNewMemoryForm,
        handleCreateMemorySubmit,
        submittingMemory,
        selectedBoard,
        boards
      }),
      React.createElement(ConfirmDialog, {
        dialog: confirmDialogState,
        onResolve: handleResolveDialog
      }),
      React.createElement(Toast, { toast })
    )
  );
}
