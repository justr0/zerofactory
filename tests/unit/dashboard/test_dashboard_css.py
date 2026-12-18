"""Check dashboard utility selectors, portability, and build reproducibility."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest


_REPO = Path(__file__).resolve().parents[3]
_DASH = _REPO / "dashboard"
_STYLE = _DASH / "dist" / "style.css"
_NODE_MODULES = _REPO / "node_modules"

# These classes are used by the board but had no rule in the broken build.
_REGRESSION_UTILITIES = """
ml-auto mr-2 mr-1.5 mr-auto mb-1.5 max-w-full max-w-xl min-h-screen
translate-x-0 translate-x-4 list-decimal lowercase pl-5 pr-1 pb-2.5 rounded-b-xl
bg-slate-400 bg-slate-600 bg-slate-950/20 bg-emerald-950/60 bg-indigo-500/30
bg-indigo-600/30 bg-indigo-950/30 border-slate-800/50 divide-slate-800/50
to-indigo-600 text-amber-400/90 text-indigo-200/90 text-purple-400/90
text-rose-200/90 text-slate-600 shadow-indigo-600/20 shadow-indigo-950/20
shadow-indigo-950/40
""".split()


def _class_selectors(css):
    # Tailwind emits selector headers on one line. Compare entire selectors,
    # not substrings that could also occur in comments or longer class names.
    return {
        selector
        for selector in re.findall(r"^[ \t]*([.:][^{}\n]*?) \{$", css, re.MULTILINE)
        if "." in selector
    }


def test_committed_dashboard_css_is_portable_and_covers_missing_utilities():
    style = _STYLE.read_text(encoding="utf-8")
    for file, text in (
        ("input.css", (_DASH / "input.css").read_text(encoding="utf-8")),
        ("style.css", style),
    ):
        assert not re.search(r"/home/|/Users/|C:\\", text), (
            f"{file} contains absolute machine-specific paths"
        )

    selectors = _class_selectors(style)
    missing = []
    for utility in _REGRESSION_UTILITIES:
        selector = "." + re.sub(r"[./]", lambda match: "\\" + match[0], utility)
        if utility.startswith("divide-"):
            selector = f":where({selector} > :not(:last-child))"
        if selector not in selectors:
            missing.append(utility)
    assert not missing, f"dist/style.css is missing rules for: {', '.join(missing)}"


@pytest.fixture
def node():
    executable = shutil.which("node")
    if executable is None:
        pytest.skip("node not on PATH")
    if not all(
        (_NODE_MODULES / pkg / "package.json").is_file()
        for pkg in ("vite", "tailwindcss")
    ):
        pytest.skip("dashboard build dependencies not installed; run npm ci")
    return executable


def _run_node(node, *args, cwd):
    result = subprocess.run(
        [node, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_committed_dashboard_css_covers_source_utilities(node):
    # Parse the original JSX/JS independently of the bundle extractor. Include
    # strings outside JSX attributes: helper functions and maps supply classes
    # too. Let Tailwind decide which tokens actually generate selectors.
    reference = _run_node(
        node,
        "--input-type=module",
        "-e",
        r"""
        import { readFileSync } from 'node:fs';
        import { dirname } from 'node:path';
        import { fileURLToPath } from 'node:url';
        import { compile } from 'tailwindcss';
        import { parseSync, Visitor } from 'vite';

        const candidates = new Set();
        function add(value) {
          if (typeof value !== 'string') return;
          for (const token of value.match(/\S+/g) ?? []) candidates.add(token);
        }
        const visitor = new Visitor({
          Literal: ({value}) => add(value),
          TemplateElement: ({value}) => add(value.cooked),
        });
        for (const file of process.argv.slice(1)) {
          const { program, errors } = parseSync(file, readFileSync(file, 'utf8'));
          if (errors.length) throw new Error(`${file}: ${JSON.stringify(errors)}`);
          visitor.visit(program);
        }
        const compiler = await compile(readFileSync('dashboard/input.css', 'utf8'), {
          base: 'dashboard',
          loadStylesheet(id) {
            const filename = fileURLToPath(import.meta.resolve(id));
            return { content: readFileSync(filename, 'utf8'), base: dirname(filename) };
          },
        });
        process.stdout.write(compiler.build([...candidates]));
        """,
        *sorted(p for p in (_DASH / "src").rglob("*") if p.suffix in {".js", ".jsx"}),
        cwd=_REPO,
    )
    missing = _class_selectors(reference) - _class_selectors(
        _STYLE.read_text(encoding="utf-8")
    )
    assert not missing, "dist/style.css missing selectors:\n" + "\n".join(
        sorted(missing)
    )


def _build_css(node, tmp_path, bundle):
    # Build in isolation; a stale asset must fail without rewriting the checkout.
    (tmp_path / "node_modules").symlink_to(_NODE_MODULES, target_is_directory=True)
    dash = tmp_path / "dashboard"
    (dash / "dist").mkdir(parents=True)
    shutil.copyfile(_DASH / "build_css.mjs", dash / "build_css.mjs")
    shutil.copyfile(_DASH / "input.css", dash / "input.css")
    (dash / "dist" / "index.js").write_bytes(bundle)
    _run_node(node, dash / "build_css.mjs", cwd=tmp_path)
    return (dash / "dist" / "style.css").read_bytes()


def test_dashboard_css_build_handles_javascript_syntax(node, tmp_path):
    css = _build_css(
        node,
        tmp_path,
        rb"""
        // " hidden "
        /* ` block ` */
        const marker = /" absolute "/;
        const width = 12 / 3;
        const classes = `grid ${width > 2
            ? `place-items-center ${"justify-center"}`
            : 'items-start'} p-\x34`;
        """,
    )
    selectors = _class_selectors(css.decode("utf-8"))
    assert {
        ".grid",
        ".place-items-center",
        ".justify-center",
        ".items-start",
        ".p-4",
    } <= selectors
    assert selectors.isdisjoint({".hidden", ".block", ".absolute"})


def test_committed_dashboard_css_matches_build(node, tmp_path):
    rebuilt = _build_css(node, tmp_path, (_DASH / "dist" / "index.js").read_bytes())
    assert rebuilt == _STYLE.read_bytes(), (
        "committed dist/style.css does not match output of build_css.mjs"
    )
