#!/usr/bin/env python3
"""The backend tests a hotfix candidate runs (the reduced hotfix lane; stdlib only).

Only the Tests workflow's explicit hotfix dispatch (``workflow_dispatch`` with
``hotfix: true``) uses this. A push, a pull request and every dispatch without
``hotfix`` run the whole suite exactly as before; nothing here is ever inferred
from a version or a branch name.

The comparison is the one Release Promotion's hotfix rule uses: the newest
``v*`` tag before the candidate (``git describe --tags --abbrev=0 --match 'v*'
<candidate>^``) against the candidate itself, both trees read from git, never
from the working tree.

What a change selects (docs/RELEASE_PROCESS.md, "Reduced hotfix lane"):

* ``backend/tests/test_*.py`` added or modified: that file. A deleted test
  file selects nothing (it no longer exists to run).
* a backend module (``backend/<package>/.../<module>.py``): every test that
  imports it, or any module that imports it, transitively (the import graph of
  the candidate's backend source, ``a.b.c`` also counting as an import of
  ``a`` and ``a.b``; the walk never passes through the wiring hubs ``HUBS``
  or ``core``), or names its dotted path (``monkeypatch`` strings,
  ``importlib``), or names its file in quotes.
* a test helper module (``backend/tests/<helper>.py``): the tests importing it.
* any other file (workflows, frontend, docs, release-identity files): every
  test that names its file (``"name.ext"``) or its repository path.

The full suite is selected instead -- never a guess -- when:

* there is no earlier ``v*`` tag;
* anything shared or infrastructural changed (``FULL_SUITE``: dependency
  manifests, the Dockerfile, ``backend/main.py``, ``backend/core``,
  ``backend/db`` and its migrations, ``conftest.py`` and fixtures, the
  qualification scripts and this one, the Tests workflow, the packaging
  recipes the image installs);
* a changed path selects no test at all;
* a test the change selects has ``real_runtime`` cases (they need the runtime
  layer's provisioned aria2/rsync/ffmpeg, which only the full matrix has);
* the selection exceeds ``MAX_SHARE`` of all test files (narrowing gains
  nothing).

The always-run core (``CORE``: the release, supply-chain and qualification
contracts, the version surface, this selection's own test and a small server
smoke set) is added to every narrow selection; tests that scan the whole
source tree (``rglob(``) are added whenever backend source changed, because a
module-level mapping cannot see what they check. A narrow run is the contract
layer only (``-m "not real_runtime"``): a core or tree-scanning file's runtime
cases are left to the full suite.

Exit codes: 0 a decision was made (narrow or full), 2 usage or git failure.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import PurePosixPath

TESTS_DIR = "backend/tests/"

# Shared or infrastructural: a change here runs the full suite.
FULL_SUITE = (
    "backend/requirements*",
    "backend/main.py",
    "backend/core/*",
    "backend/db/*",
    "backend/tests/conftest.py",
    "backend/tests/fixtures/*",
    "Dockerfile",
    ".dockerignore",
    "packaging/*",
    ".github/qualification/*",
    ".github/workflows/tests.yml",
)

# Always run in a narrow selection.
CORE = (
    # release and promotion contracts, supply chain, version surface
    "backend/tests/test_release_promotion_contract.py",
    "backend/tests/test_v114_desktop_artifacts_contract.py",
    "backend/tests/test_release_version_surface.py",
    "backend/tests/test_supply_chain_contract.py",
    "backend/tests/test_image_job_paths_contract.py",
    "backend/tests/test_candidate_image_wait_contract.py",
    "backend/tests/test_testing_alias_contract.py",
    "backend/tests/test_hotfix_lane_contract.py",
    # server smoke: the application module imports, its middleware, health and auth
    "backend/tests/test_static_frontend_cache_policy.py",
    "backend/tests/test_cors_origins_configuration.py",
    "backend/tests/test_auth_phase1.py",
    "backend/tests/test_v105_deployment_hardening.py",
)

# The wiring hubs: modules that import (nearly) everything. The importer walk
# never passes through them, or every change would reach every test; a change
# that matters only through them is what the CORE smoke set and the full suite
# (on the release branch push) cover.
HUBS = frozenset({"main", "application.composition", "integrations.catalog", "api.routes"})

MAX_SHARE = 0.5
RUNTIME_MARKER = "mark.real_runtime"
_DOTTED = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b")


@dataclass
class Selection:
    mode: str                                   # "narrow" or "full"
    base: str | None
    candidate: str
    reasons: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)

    def as_json(self) -> dict:
        return {"mode": self.mode, "base": self.base, "candidate": self.candidate,
                "reasons": self.reasons, "tests": self.tests}


def _matches(path: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def module_of(path: str) -> str | None:
    """``backend/a/b/c.py`` -> ``a.b.c``; ``backend/a/__init__.py`` -> ``a``."""
    if not path.startswith("backend/") or not path.endswith(".py"):
        return None
    parts = list(PurePosixPath(path[len("backend/"):]).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or None


def _with_parents(name: str) -> set[str]:
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def imports_of(source: str, module: str, *, is_package: bool) -> set[str]:
    """Every module name ``source`` imports, with each one's parent packages."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found |= _with_parents(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                anchor = package.split(".") if package else []
                anchor = anchor[: len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                base = ".".join(anchor + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            if not base:
                continue
            found |= _with_parents(base)
            for alias in node.names:
                found.add(f"{base}.{alias.name}")
    return found


def select(changes: list[tuple[str, str]], files: dict[str, str], *, base: str | None,
           candidate: str) -> Selection:
    """The decision, from facts alone.

    ``changes``: (status letter, path) pairs of ``git diff --name-status``
    (a rename gives its old path as D and its new path as A). ``files``: the
    candidate tree's backend Python files and test files, path -> text."""
    full = Selection("full", base, candidate)
    if base is None:
        full.reasons.append("no earlier v* tag: nothing to narrow against")
        return full

    tests = {path: text for path, text in files.items()
             if path.startswith(TESTS_DIR) and PurePosixPath(path).name.startswith("test_") and path.endswith(".py")}
    sources = {path: text for path, text in files.items()
               if path.startswith("backend/") and not path.startswith(TESTS_DIR) and path.endswith(".py")}
    helpers = {path: text for path, text in files.items()
               if path.startswith(TESTS_DIR) and path.endswith(".py") and path not in tests}

    def imports(path: str, text: str) -> set[str]:
        if path.startswith(TESTS_DIR):
            # tests import their helpers top-level (backend/tests is on sys.path)
            module = PurePosixPath(path).stem
            return imports_of(text, module, is_package=False)
        return imports_of(text, module_of(path) or "", is_package=path.endswith("__init__.py"))

    importers: dict[str, set[str]] = {}
    for path, text in sources.items():
        own = module_of(path)
        for name in imports(path, text):
            importers.setdefault(name, set()).add(own)
    test_imports = {path: imports(path, text) for path, text in {**tests, **helpers}.items()}
    test_tokens = {path: set().union(*(_with_parents(t) for t in _DOTTED.findall(text))) if text else set()
                   for path, text in tests.items()}

    def closure(module: str) -> set[str]:
        seen, todo = {module}, [module]
        while todo:
            for importer in importers.get(todo.pop(), ()):
                if importer not in seen and importer not in HUBS and not importer.startswith("core."):
                    seen.add(importer)
                    todo.append(importer)
        return seen

    def naming(path: str) -> set[str]:
        name = PurePosixPath(path).name
        needles = [path, path[len("backend/"):] if path.startswith("backend/") else path]
        if name != "__init__.py":
            needles += [f'"{name}"', f"'{name}'"]
        return {test for test, text in tests.items() if any(needle in text for needle in needles)}

    selected: set[str] = set()
    source_changed = False
    escalate = False
    for status, path in changes:
        if _matches(path, FULL_SUITE):
            full.reasons.append(f"{path}: shared or infrastructural (full suite)")
            escalate = True
            continue
        if path in tests or (path.startswith(TESTS_DIR) and PurePosixPath(path).name.startswith("test_")):
            if status == "D":
                full.reasons.append(f"{path}: deleted test file (nothing to run)")
                continue
            selected.add(path)
            full.reasons.append(f"{path}: changed test file")
            continue
        if path.startswith(TESTS_DIR) and path.endswith(".py"):
            helper = PurePosixPath(path).stem
            users = {test for test, names in test_imports.items() if helper in names and test in tests}
            if not users:
                full.reasons.append(f"{path}: test helper no test imports (full suite)")
                escalate = True
                continue
            selected |= users
            full.reasons.append(f"{path}: test helper -> {len(users)} test(s)")
            continue
        module = module_of(path)
        if module is not None:
            source_changed = True
            reach = closure(module)
            users = {test for test in tests
                     if test_imports[test] & reach or test_tokens[test] & reach}
            users |= naming(path)
            if not users:
                full.reasons.append(f"{path}: module no test reaches (full suite)")
                escalate = True
                continue
            selected |= users
            full.reasons.append(f"{path}: module {module}, {len(reach)} importing module(s) -> {len(users)} test(s)")
            continue
        users = naming(path)
        if not users:
            full.reasons.append(f"{path}: no test names this file (full suite)")
            escalate = True
            continue
        selected |= users
        full.reasons.append(f"{path}: named by {len(users)} test(s)")

    if escalate:
        return full
    runtime = sorted(test for test in selected if RUNTIME_MARKER in tests[test])
    if runtime:
        full.reasons.append(f"a mapped test has real_runtime cases (full suite): {', '.join(runtime[:5])}"
                            + (" ..." if len(runtime) > 5 else ""))
        return full

    missing = [path for path in CORE if path not in tests]
    if missing:
        raise SystemExit(f"hotfix selection: core test file(s) missing from the candidate: {', '.join(missing)}")
    selected |= set(CORE)
    if source_changed:
        scanners = {test for test, text in tests.items() if "rglob(" in text}
        selected |= scanners
        full.reasons.append(f"backend source changed: + {len(scanners)} tree-scanning test(s) (their contract cases)")

    if len(selected) > MAX_SHARE * len(tests):
        full.reasons.append(f"selection is {len(selected)} of {len(tests)} test files (> {MAX_SHARE:.0%}): full suite")
        return full
    return Selection("narrow", base, candidate, full.reasons, sorted(selected))


# -- git -------------------------------------------------------------------------------------------

def _git(*args: str, repo: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def previous_tag(candidate: str, *, repo: str) -> str | None:
    """The newest v* tag before the candidate (Release Promotion's rule)."""
    answer = subprocess.run(["git", "-C", repo, "describe", "--tags", "--abbrev=0", "--match", "v*", f"{candidate}^"],
                            capture_output=True, text=True)
    return answer.stdout.strip() or None if answer.returncode == 0 else None


def changed(base: str, candidate: str, *, repo: str) -> list[tuple[str, str]]:
    result = []
    for line in _git("diff", "--name-status", "--no-renames", base, candidate, repo=repo).splitlines():
        status, _, path = line.partition("\t")
        if path:
            result.append((status[:1], path))
    return result


def tree_files(candidate: str, *, repo: str) -> dict[str, str]:
    paths = [p for p in _git("ls-tree", "-r", "--name-only", candidate, "--", "backend/", repo=repo).splitlines()
             if p.endswith(".py")]
    batch = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], check=True, capture_output=True,
                           input="".join(f"{candidate}:{p}\n" for p in paths).encode())
    out, files, offset = batch.stdout, {}, 0
    for path in paths:
        header_end = out.index(b"\n", offset)
        size = int(out[offset:header_end].split()[2])
        start = header_end + 1
        files[path] = out[start:start + size].decode("utf-8", "replace")
        offset = start + size + 1
    return files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", required=True, help="the candidate commit (full SHA or any revision)")
    parser.add_argument("--base", help="compare against this revision instead of the newest v* tag before the candidate")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--github-output", help="append mode=, base= and tests= to this file")
    parser.add_argument("--summary", help="append a Markdown summary to this file")
    args = parser.parse_args(argv)
    try:
        candidate = _git("rev-parse", "--verify", f"{args.candidate}^{{commit}}", repo=args.repo).strip()
        base = args.base or previous_tag(candidate, repo=args.repo)
        changes = changed(base, candidate, repo=args.repo) if base else []
        files = tree_files(candidate, repo=args.repo)
    except (subprocess.CalledProcessError, ValueError) as exc:
        print(f"hotfix selection: git failed: {exc}", file=sys.stderr)
        return 2
    selection = select(changes, files, base=base, candidate=candidate)
    print(json.dumps(selection.as_json(), indent=2))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as out:
            out.write(f"mode={selection.mode}\nbase={selection.base or ''}\n")
            out.write(f"tests={' '.join(t[len('backend/'):] for t in selection.tests)}\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as out:
            out.write(f"### Hotfix test selection: {selection.mode}\n\n"
                      f"- candidate `{candidate}`, compared with `{selection.base or 'none'}`\n")
            out.writelines(f"- {reason}\n" for reason in selection.reasons)
            if selection.mode == "narrow":
                out.write(f"- {len(selection.tests)} test file(s): " + ", ".join(f"`{t}`" for t in selection.tests) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
