#!/usr/bin/env bash
# Zero Factory precommit script — hotcode-dev/zerofactory
#
# Deterministically verifies format → build → test before the dispatcher
# commits a worktree branch and opens a PR.
#
# Usage:
#   .zerofactory/precommit.sh [all|format|build|test|install-hook]
#
# Timing / slow hosts:
#   - The dispatcher enforces an overall wall-clock timeout on this script via
#     the ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS env knob (default 300s). On
#     slow hosts (e.g. a Pi, or a Node v26 first-build) raise it so the
#     format/build/test phases are not killed mid-run:
#       ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS=900
#   - A timeout is surfaced to the dispatcher as exit code -1, which clears any
#     stale build output (e.g. a half-written astro build/ dir) before the next
#     retry, so a transient renderers.mjs error does not recur.
#
# Tooling precedence:
#   - Python (primary language): ruff is MANDATORY for the format/lint
#     phase — when missing, a pinned version (see RUFF_VERSION) is
#     auto-installed via `uv tool install` or `pip install --user`, and
#     the gate exits non-zero with the captured install error if that
#     fails (e.g. PEP 668 externally-managed environments);
#     `python3 -m compileall` for the build/typecheck phase (stdlib only);
#     `python3 -m pytest tests/` for tests (pytest is the framework defined
#     by tests/conftest.py) — when missing, the pinned test stack (pytest +
#     plugin runtime deps, see TEST_* versions below) is auto-installed.
#     The suite is pytest-based and never falls back to unittest discovery.
#   - Node.js: package.json defines only `build:css` (dashboard stylesheet
#     regeneration, an optional tooling task) — nothing is wired here.

set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# Pinned ruff version for deterministic lint/format behavior.
# Bump deliberately after verification — never use @latest.
RUFF_VERSION="0.16.9"

# Pinned test stack for deterministic test behavior (pytest is the framework
# defined by tests/conftest.py; the remaining modules are the plugin runtime
# deps imported by the suite). Bump deliberately after verification.
PYTEST_VERSION="9.0.3"
FASTAPI_VERSION="0.133.1"
HTTPX_VERSION="0.28.1"
PYDANTIC_VERSION="2.13.4"
PYYAML_VERSION="6.0.3"
UVICORN_VERSION="0.40.0"

# Packaging commits the worktree after this gate. Do not sweep unrelated
# baseline formatting into the task branch.
format_task_changes() (
  local base tmp_dir index path source file entry status i
  local -a files=() baseline_paths=() format_files=()
  base=$(git rev-parse --verify --end-of-options "${ZEROFACTORY_PRECOMMIT_BASE:?}^{commit}")
  if [ "$base" != "$ZEROFACTORY_PRECOMMIT_BASE" ]; then
    echo "  (error) Scoped formatting requires a verified commit ID" >&2
    exit 1
  fi
  tmp_dir=$(mktemp -d)
  trap 'rm -rf -- "$tmp_dir"' EXIT
  git ls-files --others --exclude-standard -z > "$tmp_dir/paths"
  index=$(git rev-parse --git-path index)
  if [[ -s "$tmp_dir/paths" ]]; then
    # Include ordinary mv destinations in the worktree diff without staging them
    # in the real index. Intent-to-add lets diff read their current contents.
    # Preserve the index timestamp so Git can detect racily clean entries.
    cp -p -- "$index" "$tmp_dir/index"
    index="$tmp_dir/index"
    GIT_INDEX_FILE="$index" git --literal-pathspecs -c core.splitIndex=false \
      add --intent-to-add --pathspec-from-file="$tmp_dir/paths" --pathspec-file-nul
  fi
  # Detect renames before filtering destinations; the source may not end in .py.
  GIT_INDEX_FILE="$index" git --no-optional-locks diff --name-status --find-renames \
    --diff-filter=ACMRT -z "$base" -- > "$tmp_dir/changes"
  while IFS= read -r -d '' status; do
    IFS= read -r -d '' source || exit 1
    path=$source
    case "$status" in
      R*|C*) IFS= read -r -d '' path || exit 1 ;;
    esac
    [[ "$status" == R* ]] || source=$path
    case "$path" in
      *.py|*.pyi)
        if [[ -f "$path" && ! -L "$path" ]]; then
          files+=("./$path")
          baseline_paths+=("$source")
        fi
        ;;
    esac
  done < "$tmp_dir/changes"

  if ((${#files[@]} == 0)); then
    exit 0
  fi

  ruff check --force-exclude --no-fix --no-fix-only -- "${files[@]}"
  for i in "${!files[@]}"; do
    # Inspect the tree entry first: a missing blob is an error, not a new file.
    file=${files[i]}
    path=${baseline_paths[i]}
    entry=$(git --literal-pathspecs ls-tree "$base" -- "$path")
    case "${entry%% *}" in
      100644|100755)
        git cat-file blob "$base:$path" > "$tmp_dir/baseline"
        # Stdin uses the current configuration for this file's actual path.
        if ruff format --check --force-exclude --stdin-filename "$file" - \
            < "$tmp_dir/baseline" > /dev/null; then
          format_files+=("$file")
        else
          status=$?
          if ((status != 1)); then
            exit "$status"
          fi
          printf '  (info) Skipping Ruff format for %q: inherited formatting drift\n' "$file"
        fi
        ;;
      *)
        # No regular file at this path in the base, so no baseline to probe.
        format_files+=("$file")
        ;;
    esac
  done
  if ((${#format_files[@]})); then
    ruff format --force-exclude -- "${format_files[@]}"
  fi
)

run_format() {
  echo "▶ Zero Factory precommit: format & lint"
  if [ "${ZEROFACTORY_PRECOMMIT:-}" = "1" ] && [ -z "${ZEROFACTORY_PRECOMMIT_BASE:-}" ]; then
    echo "  (error) Cannot determine scoped formatting base: ${ZEROFACTORY_PRECOMMIT_BASE_ERROR:-no verified base provided}" >&2
    return 1
  fi
  install_log=""
  if ! command -v ruff >/dev/null 2>&1; then
    echo "  (info) ruff not found on PATH — attempting to install ruff==${RUFF_VERSION}..."
    if command -v uv >/dev/null 2>&1; then
      install_log="$(uv tool install "ruff==${RUFF_VERSION}" 2>&1)" || true
    elif command -v pip3 >/dev/null 2>&1; then
      install_log="$(pip3 install --user "ruff==${RUFF_VERSION}" 2>&1)" || true
    elif command -v pip >/dev/null 2>&1; then
      install_log="$(pip install --user "ruff==${RUFF_VERSION}" 2>&1)" || true
    fi
  fi
  if command -v ruff >/dev/null 2>&1; then
    if [ "${ZEROFACTORY_PRECOMMIT:-}" = "1" ]; then
      format_task_changes
    else
      ruff check --fix .
      ruff format .
    fi
  else
    echo "  (error) ruff is required for Zero Factory precommit verification but could not be installed."
    if [ -n "$install_log" ]; then
      echo "  Install failure output (why ruff is missing):"
      printf '%s\n' "$install_log" | sed 's/^/    /'
    fi
    echo "  (hint) On PEP 668 (externally-managed) systems, pip install --user is blocked by the"
    echo "         OS Python distribution. Install the pinned ruff instead, e.g.:"
    echo "           uv tool install ruff==${RUFF_VERSION}"
    exit 1
  fi
}

run_build() {
  echo "▶ Zero Factory precommit: build"
  # Static compilation/typecheck of all Python sources (stdlib only).
  python3 -m compileall -q .
  echo "  Python sources compile cleanly."
  # No build system (Makefile/Cargo/go.mod) defined for this repository;
  # package.json build:css is an optional dashboard stylesheet regeneration.
  echo "  (info) no further build step defined for this repository."
}

check_ui_test_deps() {
  echo "▶ Zero Factory preflight: UI test & dashboard build deps"
  if python3 -c "import playwright.sync_api" >/dev/null 2>&1; then
    echo "  ✓ Python Playwright is importable."
  else
    echo "  ! Python Playwright is missing; UI browser tests may be skipped."
    echo '    Fix: uv pip install --python "$(command -v python3)" playwright'
  fi
  if [ -f "node_modules/react/umd/react.production.min.js" ] && \
    [ -f "node_modules/react-dom/umd/react-dom.production.min.js" ]; then
    echo "  ✓ React UMD assets are present."
  else
    echo "  ! React UMD assets are missing; dashboard UI tests/builds may be skipped or fail."
    echo "    Fix: npm ci"
  fi
  if command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1 || command -v google-chrome >/dev/null 2>&1; then
    echo "  ✓ Chromium is available on PATH."
  elif python3 -c 'from pathlib import Path; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); available=Path(p.chromium.executable_path).is_file(); p.stop(); raise SystemExit(0 if available else 1)' >/dev/null 2>&1; then
    echo "  ✓ Playwright-managed Chromium is available."
  else
    echo "  ! Chromium is unavailable; browser tests cannot launch."
    echo "    Fix: python3 -m playwright install chromium"
  fi
}

run_test() {
  echo "▶ Zero Factory precommit: test"
  check_ui_test_deps
  # pytest is the test framework defined by tests/conftest.py (fixtures +
  # hermetic env defaults) and the suite imports the plugin runtime deps.
  # It CANNOT run under plain unittest discovery (module-level `import pytest`
  # plus conftest fixtures cause misleading collection errors), so missing
  # test tooling is self-bootstrapped (pinned) exactly like ruff above.
  test_deps=(
    "pytest==${PYTEST_VERSION}"
    "fastapi==${FASTAPI_VERSION}"
    "httpx==${HTTPX_VERSION}"
    "pydantic==${PYDANTIC_VERSION}"
    "PyYAML==${PYYAML_VERSION}"
    "uvicorn==${UVICORN_VERSION}"
  )
  install_log=""
  if ! python3 -c "import pytest, fastapi, httpx, pydantic, yaml, uvicorn" >/dev/null 2>&1; then
    echo "  (info) pinned test stack not importable — attempting to install..."
    if command -v uv >/dev/null 2>&1; then
      # venv interpreters install directly; bare system/tool interpreters
      # need --system.
      install_log="$(uv pip install --python "$(command -v python3)" "${test_deps[@]}" 2>&1)" \
        || install_log="$(uv pip install --system --python "$(command -v python3)" "${test_deps[@]}" 2>&1)" \
        || true
    elif python3 -m pip --version >/dev/null 2>&1; then
      install_log="$(python3 -m pip install --user "${test_deps[@]}" 2>&1)" || true
    elif command -v pip3 >/dev/null 2>&1; then
      install_log="$(pip3 install --user "${test_deps[@]}" 2>&1)" || true
    fi
  fi
  if python3 -c "import pytest, fastapi, httpx, pydantic, yaml, uvicorn" >/dev/null 2>&1; then
    python3 -m pytest tests/ -q -rs
  else
    echo "  (error) pytest + plugin runtime deps (fastapi, httpx, pydantic, PyYAML, uvicorn) are"
    echo "         required for Zero Factory precommit verification but could not be installed."
    if [ -n "$install_log" ]; then
      echo "  Install failure output (why the test stack is missing):"
      printf '%s\n' "$install_log" | sed 's/^/    /'
    fi
    echo "  (hint) Install the pinned test stack into the interpreter running this gate, e.g.:"
    echo "           uv pip install --system --python \"\$(command -v python3)\" ${test_deps[*]}"
    exit 1
  fi
}

install_hook() {
  HOOK_DIR="$(git rev-parse --git-path hooks 2>/dev/null || echo ".git/hooks")"
  mkdir -p "$HOOK_DIR"
  ln -sf "../../.zerofactory/precommit.sh" "$HOOK_DIR/pre-commit"
  chmod +x "$HOOK_DIR/pre-commit"
  echo "✓ Linked .zerofactory/precommit.sh -> $HOOK_DIR/pre-commit"
}

if [ "$#" -gt 1 ]; then
  echo "Usage: $0 [all|format|build|test|install-hook]" >&2
  exit 2
fi

case "${1:-all}" in
  all)
    run_format
    run_build
    run_test
    ;;
  format)       run_format ;;
  build)        run_build ;;
  test)         run_test ;;
  install-hook) install_hook ;;
  *)
    echo "Usage: $0 [all|format|build|test|install-hook]" >&2
    exit 2
    ;;
esac

echo "✓ Zero Factory precommit checks passed!"
