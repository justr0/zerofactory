"""Process state shared by the import aliases of one ZeroFactory installation."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from threading import Lock, RLock
from types import ModuleType
from typing import Any


class _RuntimeState:
    def __init__(self, hermes_scope: str) -> None:
        self.hermes_scope = hermes_scope
        self.active_workers: dict[str, subprocess.Popen] = {}
        self.active_workers_lock = Lock()
        self.windows_job_guardians: dict[str, subprocess.Popen] = {}
        self.active_scanners: dict[str, subprocess.Popen] = {}
        self.scanner_registry_lock = Lock()
        self.last_idle_scan_times: dict[str, int] = {}
        self.dispatcher_lock = RLock()
        self.display_queue_probe_waiting: dict[str, list[str]] = {}
        self.superseded_worker_quarantine: dict[
            tuple[str, str, str | None],
            tuple[int, dict[str, Any] | None, str | None, str | None, str | None],
        ] = {}


def _scope_key() -> str:
    parent = __package__.rpartition(".")[0]
    if parent:
        # The file API pins its package to the mount scope; its dispatcher may
        # first be imported later, while serving a request.
        scope = getattr(sys.modules.get(parent), "_zerofactory_hermes_scope", None)
        if scope is not None:
            return scope
    try:
        from hermes_constants import hermes_home_key
    except ImportError:
        home = os.environ.get("HERMES_HOME", "").strip() or "~/.hermes"
        return os.path.normcase(str(Path(home).expanduser().resolve()))
    return hermes_home_key()


def _get_runtime_state() -> _RuntimeState:
    key = (os.path.normcase(str(Path(__file__).resolve().parents[1])), _scope_key())
    # Hermes evicts the whole CLI namespace when loading a directory plugin.
    # The store lives outside both that namespace and the file API's namespace.
    name = "_zerofactory_dispatcher_process_state"
    store = sys.modules.get(name)
    if store is None:
        store = ModuleType(name)
        store.lock = Lock()
        store.states = {}
        store = sys.modules.setdefault(name, store)
    with store.lock:
        state = store.states.get(key)
        if state is None:
            state = store.states[key] = _RuntimeState(key[1])
        return state
