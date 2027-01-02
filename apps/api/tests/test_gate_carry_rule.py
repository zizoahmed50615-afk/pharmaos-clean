"""
The carry rule compares the WHOLE TREE, because the suite can read any path in it.

THE DEFECT THIS PINS, in the shape it had on 2 Jan 2027. `certified_ancestor_with_same_api` asked
whether `apps/api` was byte-identical and handed an ancestor's certificate over on that answer
alone. Before that it compared four path patterns, which fixed the migrations half and left the
rest. Both were claims about a subtree, and the suite inside the image is a program that can read
any path: `apps/api/tests/test_api_gate_measured_paths.py` reads `.github/workflows/gate-image.yml`
and `test_gate_records_are_dated.py` reads `tools/design-rules/check-dynamic-keys.mjs`,
`check-state-pages.mjs` and four `apps/web` files. A commit that changed any of them left apps/api
identical, answered CARRIED, and the suite it claimed to have carried would have measured a
different file.

So the rule is the root tree id. Every direction is asserted here, because a rule narrowed in one
direction and left open in another is the same defect wearing the fix's clothes: a change anywhere
in the tree - web, migrations, tools, the workflow itself - must break the carry, and a commit that
changed nothing must still inherit.

WHAT THIS COSTS, stated so the cost is a decision rather than a surprise: every merge whose tree
differs now needs its own run. Merges batch rather than trickle, and a release freezes the tip and
certifies it once.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "apps" / "api" / "scripts" / "gate_last_green.py"


def _load():
    spec = importlib.util.spec_from_file_location("gate_last_green_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed arguments, resolved interpreter and path
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def _commit(root: Path, message: str, *, allow_empty: bool = False) -> str:
    # EVERY COMMIT THIS FILE MAKES CARRIES ITS OWN IDENTITY, AND ONE OF THEM DID NOT (2 Jan 2027).
    # The empty-commit test called `_git(root, "commit", "--allow-empty", ...)` directly, so it used
    # whatever identity the machine had: green on a laptop that has one, red inside the gate image,
    # which does not - `git commit` exits 128 and the chunk fails with "returned non-zero exit
    # status 128" rather than with anything about the carry rule. Measured in the image on run
    # 53338916283,
    # chunk 104, and reproduced here by running the same test with GIT_CONFIG_GLOBAL=/dev/null.
    args = [
        "git",
        "-c",
        "user.email=carry-rule@test.invalid",
        "-c",
        "user.name=carry rule test",
        "commit",
        "-q",
    ]
    if allow_empty:
        args.append("--allow-empty")
    args += ["-m", message]
    subprocess.run(  # noqa: S603
        args,
        cwd=root,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "apps" / "api").mkdir(parents=True)
    (root / "apps" / "web").mkdir(parents=True)
    (root / "supabase" / "migrations").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / "apps" / "api" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "apps" / "web" / "page.tsx").write_text("export {}\n", encoding="utf-8")
    (root / "supabase" / "migrations" / "001_init.sql").write_text("select 1;\n", encoding="utf-8")
    (root / "Dockerfile.gate").write_text("FROM python:3.12\n", encoding="utf-8")
    (root / ".github" / "workflows" / "gate-image.yml").write_text("name: gate\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    return root


def test_a_web_only_commit_does_not_carry(repo: Path) -> None:
    """It carried under the subtree rule and must not now: the suite reads apps/web files."""
    module = _load()
    _commit(repo, "base")
    before = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    (repo / "apps" / "web" / "page.tsx").write_text("export const a = 1;\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _commit(repo, "web only")
    after = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    assert before is not None and after is not None
    assert before != after, (
        "a web-only change must NOT carry: test_gate_records_are_dated.py reads four "
        "apps/web files at runtime, so the certificate never saw this tree"
    )


def test_a_tools_change_does_not_carry_either(repo: Path) -> None:
    """The case that was still open: the suite reads tools/design-rules, outside apps/api."""
    module = _load()
    (repo / "tools" / "design-rules").mkdir(parents=True)
    (repo / "tools" / "design-rules" / "check-dynamic-keys.mjs").write_text(
        "// a\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _commit(repo, "base")
    before = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    (repo / "tools" / "design-rules" / "check-dynamic-keys.mjs").write_text(
        "// b\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _commit(repo, "tools only")
    after = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    assert before is not None and after is not None
    assert before != after, (
        "a tools/design-rules change must NOT carry: test_gate_records_are_dated.py "
        "reads two of those scripts at runtime"
    )


def test_a_commit_that_changed_nothing_still_carries(repo: Path) -> None:
    """The direction that must not break: identical tree, inherited certificate."""
    module = _load()
    _commit(repo, "base")
    first = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "empty", allow_empty=True)
    second = _git(repo, "rev-parse", "HEAD")
    before = module._measured_tree_ids(repo, first)
    after = module._measured_tree_ids(repo, second)
    assert before is not None and after is not None
    assert before == after, "an empty commit has the same tree and must still carry"


def test_a_migrations_only_commit_does_not(repo: Path) -> None:
    module = _load()
    _commit(repo, "base")
    before = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    (repo / "supabase" / "migrations" / "001_init.sql").write_text("select 2;\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _commit(repo, "migrations only")
    after = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    assert before is not None and after is not None
    assert before != after, (
        "a migrations-only change must NOT carry an ancestor's certificate: the gate measures that "
        "tree and the certificate never saw it"
    )


def test_the_workflow_file_alone_also_breaks_the_carry(repo: Path) -> None:
    module = _load()
    _commit(repo, "base")
    before = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    (repo / ".github" / "workflows" / "gate-image.yml").write_text(
        "name: gate2\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _commit(repo, "workflow only")
    after = module._measured_tree_ids(repo, _git(repo, "rev-parse", "HEAD"))
    assert before is not None and after is not None
    assert before != after
