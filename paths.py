"""Zero Factory — shared profile-path resolution & assignee normalization.

Single source of truth shared by the dispatcher (``dispatcher.py``) and the
dashboard (``dashboard/plugin_api.py``):

* **canonical assignee normalization** — mapping a raw assignee string onto the
  recognized ``zf-*`` specialist profiles (or ``"unassigned"``);
* **per-profile ``state.db`` path resolution** — locating the SQLite state
  database for a given agent profile so a spawned worker's ``session_id`` can be
  correlated with a real Hermes session.

Both consumers import from this module, so the valid-profile set, the
normalizer, and the state.db resolution strategy stay identical across both
surfaces.

Resolution strategy for ``resolve_profile_state_db``
---------------------------------------------------
The union of the strategies each surface previously implemented, in priority
order. Each candidate is checked for on-disk existence and the first hit wins;
``None`` is returned only when none exist:

1. ``~/.hermes/profiles/<canonical>/state.db`` — the canonical, per-profile
   layout (the primary location in current deployments).
2. ``<3 levels up from this file>/<canonical>/state.db`` — plugin-relative
   layout (profiles colocated next to the plugin checkout).
3. ``~/.hermes/state.db`` — the global/default Hermes state database.

The helper is **path-blind by design**: it recomputes every candidate on each
call and never caches a resolved path, so a change of ``ZEROFACTORY_DB``,
``HOME``, or the process working directory is picked up immediately rather than
stuck on a previously resolved value (the same class of bug the sibling
``_DB_INITIALIZED`` fix guarded against).
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NamedTuple

# --- Canonical repository metadata (source of truth) -----------------------
ZEROFACTORY_REPO = "hotcode-dev/zerofactory"
ZEROFACTORY_GITHUB_URL = f"https://github.com/{ZEROFACTORY_REPO}"
ZEROFACTORY_ISSUES_URL = f"https://github.com/{ZEROFACTORY_REPO}/issues"

# --- Canonical profile identity (source of truth) ---------------------------

#: Recognized Zero Factory specialist profiles. This is the single source of
#: truth for "which profiles exist"; both the dispatcher's ``VALID_PROFILES``
#: tuple and the dashboard's ``VALID_ASSIGNEES`` set derive from it.
PROFILE_MAP = {
    "zf-builder": "zf-builder",
    "zf-reviewer": "zf-reviewer",
    "zf-orchestrator": "zf-orchestrator",
    "zf-goldfish": "zf-goldfish",
}

#: Canonical sequence of recognized agent roles.
AGENT_ROLES = tuple(PROFILE_MAP)

#: Sentinel assignee meaning "no agent is responsible for this task".
UNASSIGNED = "unassigned"

#: Sentinel assignee meaning a human developer/reviewer is responsible for this task.
HUMAN = "human"

#: Full set of valid assignee values (the sentinels plus every specialist
#: profile). This is the single source of truth for the dashboard's
#: ``VALID_ASSIGNEES`` guard; the dispatcher's ``VALID_PROFILES`` tuple is the
#: profiles-only view (``tuple(PROFILE_MAP)``) and intentionally excludes the
#: sentinels.
VALID_ASSIGNEES = {UNASSIGNED, HUMAN, *PROFILE_MAP}


def repository_name_from_git_url(git_url: str) -> str:
    return Path(git_url.strip().rstrip("/").removesuffix(".git").replace(":", "/")).name


def resolve_local_git_checkout(path: str | Path) -> Path | None:
    """Return a local Git checkout only if it is available to legacy callers."""
    try:
        candidate = Path(path)
        if not (candidate.is_dir() and (candidate / ".git").exists()):
            return None
        resolved = candidate.resolve()
    except (OSError, ValueError, RuntimeError):
        return None

    if __package__:
        from .dispatcher.native_lane import reserved_native_workspace
    else:
        from dispatcher.native_lane import reserved_native_workspace

    try:
        reserved = reserved_native_workspace(resolved)
    except OSError as error:
        raise ValueError("Cannot verify native checkout ownership") from error
    if reserved:
        raise ValueError("Repository overlaps a reserved native checkout")
    return resolved


def normalize_assignee(assignee: str | None) -> str:
    """Normalize an assignee onto a canonical ``zf-*`` profile, ``"human"``, or ``"unassigned"``.

    * empty / ``None`` / ``"unassigned"`` -> ``"unassigned"``
    * ``"human"`` -> ``"human"``
    * a recognized profile -> its canonical name
    * any other value -> ``"unassigned"`` (unknown assignees are not valid
      specialist profiles and are treated as unassigned rather than passed
      through verbatim)
    """
    if not assignee or assignee == UNASSIGNED:
        return UNASSIGNED
    if assignee == HUMAN:
        return HUMAN
    return PROFILE_MAP.get(assignee, UNASSIGNED)


#: Deterministic taxonomy for ``metadata.blocked_reason_type``. Agents emit one
#: of these codes verbatim via ``hermes zerofactory block <id> --reason <code>``;
#: (the dispatcher emits ``"stuck"`` when a retry budget is exhausted);
#: ``blocked_reason`` stays free text for humans. Anything else classifies as
#: the human gate.
BLOCKED_REASON_TYPES = frozenset(
    {"changes-requested", "approved", "human-gate", "stuck"}
)
BLOCKED_REASON_TYPE_HUMAN_GATE = "human-gate"


def normalize_blocked_reason_type(reason: str | None) -> str:
    """Classify a ``block --reason`` value into a canonical ``blocked_reason_type``.

    Deterministic exact-match classification — no prose heuristics: a canonical
    code passes through (lower-cased, stripped), every other value is the human
    gate (``"human-gate"``).
    """
    raw = (reason or "").strip().lower()
    return raw if raw in BLOCKED_REASON_TYPES else BLOCKED_REASON_TYPE_HUMAN_GATE


VALID_TODO_ASSIGNEES = frozenset({"zf-builder", "zf-reviewer", "zf-goldfish"})
VALID_TRIAGE_ASSIGNEES = frozenset({"human", "zf-orchestrator"})
VALID_TASK_STAGES = (
    "triage",
    "interview",
    "spec_approval",
    "awaiting_merge",
    "blocked",
    "grill",
    "spec_draft",
    "spec_audit",
    "building",
    "review",
    "recovery",
    "packaging",
    "done",
)
HUMAN_STAGES = frozenset(
    {"triage", "interview", "spec_approval", "awaiting_merge", "blocked"}
)


def _coerce_task_metadata(metadata: dict[str, Any] | str | None) -> dict[str, Any]:
    """Return task metadata as an object, or an empty object for invalid input."""
    if isinstance(metadata, dict):
        return metadata
    if isinstance(metadata, str) and metadata.strip():
        try:
            parsed = json.loads(metadata)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def resolve_status_assignee(
    target_status: str,
    current_assignee: str | None = None,
    target_assignee: str | None = None,
    blocked_reason_type: str | None = None,
    triage_phase: str | None = None,
    metadata: dict[str, Any] | str | None = None,
) -> str:
    """Deterministically derive the canonical assignee for a target Kanban status."""
    meta = _coerce_task_metadata(metadata)
    t_phase = (
        triage_phase
        if triage_phase is not None
        else str(meta.get("triage_phase") or "").strip().lower()
    )
    b_type = (
        blocked_reason_type
        if blocked_reason_type is not None
        else str(meta.get("blocked_reason_type") or "").strip().lower()
    )
    status = (target_status or "").strip().lower()
    if status == "triage":
        if target_assignee is not None:
            cand = normalize_assignee(target_assignee)
            return cand if cand in VALID_TRIAGE_ASSIGNEES else HUMAN
        curr = normalize_assignee(current_assignee)
        if curr == "zf-orchestrator" and t_phase != "recovery":
            return "zf-orchestrator"
        return HUMAN

    if status == "todo":
        cand = (
            normalize_assignee(target_assignee)
            if target_assignee is not None
            else normalize_assignee(current_assignee)
        )
        if t_phase == "recovery" and cand == "zf-orchestrator":
            return "zf-orchestrator"
        return cand if cand in VALID_TODO_ASSIGNEES else "zf-builder"

    if status == "running":
        cand = normalize_assignee(
            target_assignee if target_assignee is not None else current_assignee
        )
        return cand if cand in PROFILE_MAP else "zf-builder"

    if status == "blocked":
        if b_type == "changes-requested":
            cand = normalize_assignee(
                target_assignee if target_assignee is not None else current_assignee
            )
            return cand if cand in PROFILE_MAP else "zf-builder"
        return HUMAN

    if status == "done":
        cand = normalize_assignee(
            target_assignee if target_assignee is not None else current_assignee
        )
        return cand if (cand in PROFILE_MAP or cand == HUMAN) else "zf-builder"

    cand = normalize_assignee(
        target_assignee if target_assignee is not None else current_assignee
    )
    return cand if cand != UNASSIGNED else "zf-builder"


INTERVIEW_QUESTION_PREFIX = "### 🎯 Grill-with-Docs: Decision Required\n**Question:** "
_PENDING_PRECOMMIT_FAILURE = "pending_precommit_failure"


def should_draft_egm(meta: dict[str, Any]) -> bool:
    mode = meta.get("triage_mode")
    if mode in ("grill", "egm"):
        return mode == "egm"
    repos = meta.get("target_repos")
    return bool(
        meta.get("egm")
        or meta.get("triage_phase") == "elephant_drafting"
        or meta.get("category") == "epic"
        or (isinstance(repos, list) and len(repos) > 1)
    )


def is_egm_spec(meta: dict[str, Any]) -> bool:
    return bool(
        meta.get("egm") is True
        or meta.get("awaiting_approval")
        or meta.get("triage_phase")
        in ("elephant_drafting", "goldfish_auditing", "human_approval")
    )


def spec_worker_pending(task: dict[str, Any], meta: dict[str, Any]) -> bool:
    return bool(
        task.get("status") == "running"
        or task.get("worker_pid")
        or any(
            meta.get(key)
            for key in (
                "worker_pid",
                "worker_execution_id",
                "worker_process_identity",
                "spawning_at",
                "pending_worker_transition",
                "pending_worker_timeout",
                _PENDING_PRECOMMIT_FAILURE,
                "superseded_worker_stop_pending",
                "worker_teardown_unconfirmed",
                "reviewer_handoff_worker_stop_unconfirmed",
            )
        )
    )


def spec_approval_open(task: dict[str, Any], meta: dict[str, Any]) -> bool:
    phase = meta.get("triage_phase")
    return bool(
        (task.get("status"), task.get("assignee")) == ("triage", "human")
        and (phase == "human_approval" or (not phase and meta.get("awaiting_approval")))
        and str(meta.get("specification") or "").strip()
        and not task.get("pr_url")
        and "pending_checkout_add" not in meta
        and not any(
            meta.get(key)
            for key in (
                "approved_at",
                "awaiting_interview",
                "permanently_blocked",
            )
        )
        and not spec_worker_pending(task, meta)
    )


def derive_task_stage(
    status: str | None,
    assignee: str | None,
    pr_url: str | None = None,
    metadata: dict[str, Any] | str | None = None,
) -> str:
    """Compute the canonical 13-stage identifier for a task."""
    stat = (status or "triage").strip().lower()
    if stat == "done":
        return "done"

    meta = _coerce_task_metadata(metadata)

    asgn = normalize_assignee(assignee)
    t_phase = str(meta.get("triage_phase") or "").strip().lower()

    if stat == "blocked":
        if (
            asgn == HUMAN
            and meta.get("blocked_reason_type") == "approved"
            and isinstance(pr_url, str)
            and pr_url.strip()
            and not meta.get("operator_pr_hold")
            and not meta.get("permanently_blocked")
            and not meta.get("conflict_retries")
            and not meta.get("precommit_retries")
            and not meta.get("review_cap_reached")
        ):
            return "awaiting_merge"
        return "blocked"

    if stat == "triage":
        if meta.get("awaiting_approval") or t_phase == "human_approval":
            return "spec_approval"
        if meta.get("awaiting_interview"):
            return "interview"
        if asgn == "zf-orchestrator":
            if (
                meta.get("egm") or t_phase == "elephant_drafting"
            ) and t_phase != "recovery":
                return "spec_draft"
            return "grill"
        return "triage"

    if stat == "running" and meta.get("awaiting_pr"):
        return "packaging"
    if asgn == "zf-reviewer":
        return "review"
    if asgn == "zf-goldfish" or t_phase == "goldfish_auditing":
        return "spec_audit"
    if asgn == "zf-orchestrator":
        if t_phase == "recovery":
            return "recovery"
        if meta.get("egm") or t_phase == "elephant_drafting":
            return "spec_draft"
        return "grill"
    return "building"


def derive_ui_column(status: str | None, stage: str | None) -> str:
    """Map task status and stage onto the 4 actor-separated Kanban UI columns."""
    stat = (status or "triage").strip().lower()
    stg = (stage or "triage").strip().lower()
    if stat == "done" or stg == "done":
        return "done"
    if stat == "running" or stg == "packaging":
        return "running"
    if stg in HUMAN_STAGES:
        return "human"
    return "todo"


def _context_hermes_home() -> Path | None:
    # The Hermes plugin loader binds home per context, not per process.
    # Older Hermes versions and standalone installations lack this hook.
    try:
        from hermes_constants import get_hermes_home_override
    except ImportError:
        return None
    override = get_hermes_home_override()
    return Path(override) if override else None


def _environment_hermes_home() -> Path | None:
    configured = (os.environ.get("HERMES_HOME") or "").strip()
    return Path(configured).expanduser() if configured else None


def _configured_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home as configured_home
    except ImportError:
        return (
            _context_hermes_home()
            or _environment_hermes_home()
            or Path.home() / ".hermes"
        )
    return configured_home()


def _profile_name(home: Path) -> str | None:
    return home.name if home.parent.name == "profiles" else None


def _profile_selection() -> Path | str | None:
    return (
        _context_hermes_home()
        or (os.environ.get("HERMES_PROFILE") or "").strip()
        or _environment_hermes_home()
    )


def _home_layout(
    configured: Path, *, pin_profiles: bool = False
) -> tuple[Path, Path, Path, Path, str | None]:
    pinned_profiles = None
    if profile := _profile_name(configured):
        # Keep the lexical profile's shared base, even when its leaf is relocated.
        shared = configured.parent.parent.resolve()
        profiles = shared / "profiles"
        if pin_profiles:
            pinned_profiles = profiles.resolve()
        home = ((pinned_profiles or profiles) / profile).resolve()
    else:
        home = configured.resolve()
        profile = _profile_name(home)
        shared = home.parent.parent if profile else home
    if is_zerofactory_profile(profile):
        board = shared
    elif is_zerofactory_profile(_profile_name(home)):
        board = home.parent.parent
    else:
        board = home
    profiles = board / "profiles"
    if pin_profiles:
        profiles = (pinned_profiles if board == shared else None) or profiles.resolve()
    return home, shared, board, profiles, profile


_HOME_CHANGED = "Hermes home changed; restart the process before dispatching."


class _DispatchPaths(NamedTuple):
    """Frozen filesystem anchors; Hermes keeps its own lexical profile context."""

    configured: Path
    home: Path
    profiles_root: Path
    marker_root: Path
    resolved_marker_root: Path
    shared_db: Path
    requested_database: Path
    database: Path
    workspaces: Path
    lock_override: Path | None
    profile: str | None

    def anchor(self, path: Path) -> Path:
        return _anchor_home(path, self.configured, self.home)

    @property
    def lock(self) -> Path:
        return self.lock_override or self.home / "zerofactory_dispatcher.lock"

    def home_matches(self) -> bool:
        try:
            configured = _configured_hermes_home().absolute()
            return configured == self.configured and configured.resolve() == self.home
        except (OSError, RuntimeError):
            return False


_dispatch_paths: ContextVar[_DispatchPaths | None] = ContextVar(
    "zerofactory_dispatch_paths", default=None
)


def _anchor_home(path: Path, configured: Path, home: Path) -> Path:
    absolute = path.expanduser().absolute()
    if absolute.is_relative_to(configured):
        return home / absolute.relative_to(configured)
    return absolute


def _snapshot_dispatch_paths() -> _DispatchPaths:
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot
    configured = _configured_hermes_home().absolute()
    home, shared, board, profiles, profile = _home_layout(configured, pin_profiles=True)
    selection = _profile_selection()
    profile = profile if isinstance(selection, Path) else selection
    marker_root = shared / "zerofactory-stop-markers"
    requested_db = board / "zerofactory.db"
    shared_db = requested_db.resolve()
    if database := os.environ.get("ZEROFACTORY_DB"):
        requested_db = _anchor_home(Path(database), configured, home)
    workspaces = _workspaces_override() or Path.home() / ".zerofactory" / "workspaces"
    lock = None
    if lock_override := os.environ.get("ZEROFACTORY_LOCK_PATH"):
        requested_lock = _anchor_home(Path(lock_override), configured, home)
        lock = requested_lock.parent.resolve() / requested_lock.name
    snapshot = _DispatchPaths(
        configured,
        home,
        profiles,
        marker_root,
        marker_root.resolve(),
        shared_db,
        requested_db,
        requested_db.resolve() if database else shared_db,
        _anchor_home(workspaces, configured, home).resolve(),
        lock,
        profile,
    )
    if not snapshot.home_matches():
        raise RuntimeError(_HOME_CHANGED)
    return snapshot


@contextmanager
def _use_dispatch_paths(snapshot: _DispatchPaths):
    token = _dispatch_paths.set(snapshot)
    try:
        yield
    finally:
        _dispatch_paths.reset(token)


def get_hermes_home() -> Path:
    """Return the resolved home: Hermes context, ``HERMES_HOME``, then ``~/.hermes``."""
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot.home
    return _configured_hermes_home().resolve()


def get_zerofactory_stop_marker_root() -> Path:
    """Return the reserved, profile-shared directory for worker-stop markers.

    Marker files live in ``<shared Hermes home>/zerofactory-stop-markers``.
    This directory is reserved for Zero Factory metadata; SQLite databases
    must not be placed inside it.
    """
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot.marker_root
    return _home_layout(_configured_hermes_home())[1] / "zerofactory-stop-markers"


def validate_zerofactory_db_path(
    db_path: str | Path, *, resolved_db: Path | None = None
) -> None:
    """Reject DB paths that alias into Zero Factory's reserved marker store."""
    requested = Path(db_path).expanduser()
    if resolved_db is None:
        resolved_db = requested.resolve()
    marker_root = get_zerofactory_stop_marker_root()
    snapshot = _dispatch_paths.get()
    resolved_marker_root = (
        snapshot.resolved_marker_root if snapshot is not None else marker_root.resolve()
    )
    for candidate in (requested.absolute(), resolved_db):
        for reserved_root in (marker_root.absolute(), resolved_marker_root):
            if candidate.is_relative_to(reserved_root):
                raise ValueError(
                    "Database path is inside the reserved stop-marker directory: "
                    f"{reserved_root}"
                )


def get_zerofactory_db_path() -> Path:
    """Return the canonical Zero Factory SQLite DB path.

    Precedence:
    1. ``ZEROFACTORY_DB`` environment override when set.
    2. When the active home is a ``<base>/profiles/zf-*`` profile, use
       ``<base>/zerofactory.db`` so specialists share the dispatcher's board.
    3. Otherwise use ``zerofactory.db`` inside the active home.
    """
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot.database
    override = os.environ.get("ZEROFACTORY_DB")
    if override:
        return Path(override).expanduser()
    return get_hermes_profiles_root().parent / "zerofactory.db"


def get_active_profile() -> str | None:
    """Return the profile selected by the Hermes context or standalone environment.

    A bound context owns profile identity, even if the process environment names
    another profile. Without one, prefer ``HERMES_PROFILE`` and infer the name
    from ``HERMES_HOME`` when the sandboxed terminal omits that variable.
    """
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot.profile
    selection = _profile_selection()
    if isinstance(selection, Path):
        return _profile_name(selection) or _profile_name(selection.resolve())
    return selection


def is_zerofactory_profile(profile: str | None) -> bool:
    """Recognize any profile in the ``zf-*`` namespace, not just task assignees."""
    return bool(profile and profile.startswith("zf-"))


def get_hermes_profiles_root(hermes_home: Path | None = None) -> Path:
    """Return the shared directory holding Hermes profile directories.

    Use the configured specialist profile's base even if the profile or its
    containing directory is a symlink. Otherwise resolve aliases as usual.
    """
    if (snapshot := _dispatch_paths.get()) is not None and hermes_home in (
        None,
        snapshot.home,
    ):
        return snapshot.profiles_root
    return _home_layout(hermes_home or _configured_hermes_home())[3]


def _plugin_profiles_root() -> Path | None:
    """Plugin-relative profiles directory, or ``None`` when not resolvable.

    The profiles directory is anchored to a fixed ancestor of this file
    (``parents[4]``) so the layout assumption is identical to the original
    dashboard implementation and never drifts. When this file is loaded from a
    tree shallower than expected (``len(parents) <= 4``) the ancestor is not
    meaningful and ``None`` is returned so the caller skips that candidate.
    """
    try:
        resolved_parents = Path(__file__).resolve().parents
        if len(resolved_parents) > 4:
            return resolved_parents[4]
    except Exception:
        pass
    return None


def resolve_profile_state_db(assignee: str) -> Path | None:
    """Resolve the ``state.db`` path for an agent profile.

    See the module docstring for the full strategy. Accepts either a raw
    assignee string or a canonical ``zf-*`` name (both are normalized first),
    Returns the first candidate that exists on disk, or ``None`` when none do.
    Never caches — re-resolves on every call.

    ``"unassigned"`` is treated like any other key: the per-profile candidates
    simply do not exist for it, so it falls through to the global
    ``~/.hermes/state.db`` and ``None`` when nothing is present.
    """
    norm_asgn = normalize_assignee(assignee)

    # 1. Canonical per-profile location.
    p1 = get_hermes_profiles_root() / norm_asgn / "state.db"
    if p1.exists():
        return p1

    # 2. Plugin-relative location (profiles colocated with the plugin checkout).
    plugin_root = _plugin_profiles_root()
    if plugin_root is not None:
        try:
            p3 = plugin_root / norm_asgn / "state.db"
            if p3.exists():
                return p3
        except Exception:
            pass

    # 3. Global/default Hermes state database (last resort).
    p4 = get_hermes_home() / "state.db"
    if p4.exists():
        return p4

    return None


def get_workspaces_root() -> Path:
    """Return the root directory for Zero Factory managed repositories and worktrees.

    Defaults to ``~/.zerofactory/workspaces`` unless overridden by
    ``ZEROFACTORY_WORKSPACES_DIR``.
    """
    if (snapshot := _dispatch_paths.get()) is not None:
        return snapshot.workspaces
    if override := _workspaces_override():
        return override.resolve()
    return Path.home() / ".zerofactory" / "workspaces"


def _workspaces_override() -> Path | None:
    override = (os.environ.get("ZEROFACTORY_WORKSPACES_DIR") or "").strip()
    return Path(override).expanduser() if override else None


def get_board_repos_dir(board_slug: str) -> Path:
    """Return the base repositories directory for a board under ~/.zerofactory/workspaces/<board_slug>/repos."""
    return get_workspaces_root() / board_slug / "repos"


def get_board_worktrees_dir(board_slug: str) -> Path:
    """Return the task worktrees directory for a board under ~/.zerofactory/workspaces/<board_slug>/worktrees."""
    return get_workspaces_root() / board_slug / "worktrees"
