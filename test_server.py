"""Tests for server.py against a tiny fake repository."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

import server
from server import ToolError, load_mapping, resolve_in_repo


def test_main_requires_repo_root(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(server, "_root_override", None)
    monkeypatch.delenv("INVARIANTS_REPO_ROOT", raising=False)
    with pytest.raises(SystemExit):
        server.main([])
    assert "no repository root configured" in capsys.readouterr().err


def test_main_rejects_root_without_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(server, "_root_override", None)  # main() sets it; restore after the test
    with pytest.raises(SystemExit):
        server.main(["--repo-root", str(tmp_path)])
    assert "invariants.tsv not found" in capsys.readouterr().err


TSV_HEADER = "# GENERATED\n# Columns (TAB): id\tfile\tpath_re\tcontent_re\n"
INV_FILE = ".ai/domain/demo/inv/INV-DEMO-1.md"
INV_BODY = """---
id: INV-DEMO-1
domain: demo
status: binding
consumers: ["src/governed.ts"]
content: ["rpc_magic"]
tests: ["src/__tests__/governed.test.ts"]
related: []
---

<!-- Binding invariant of [`demo.domain.md`](../../demo.domain.md). -->

- **INV-DEMO-1 — Demo rule.** Volume is weight times reps.
"""
GOOD_ROWS = [
    f"INV-DEMO-1\t{INV_FILE}\t(^|/)src/governed\\.ts$\t-",
    f"INV-DEMO-1\t{INV_FILE}\t-\trpc_magic",
]


def make_repo(root: Path, rows: list[str]) -> Path:
    (root / ".ai/rule/gate").mkdir(parents=True)
    (root / ".ai/rule/gate/invariants.tsv").write_text(TSV_HEADER + "".join(r + "\n" for r in rows))
    (root / ".ai/domain/demo/inv").mkdir(parents=True)
    (root / INV_FILE).write_text(INV_BODY)
    (root / "src").mkdir()
    (root / "src/governed.ts").write_text("export const x = 1\n")
    (root / "src/plain.ts").write_text("export const y = 2\n")
    (root / "src/calls_rpc.ts").write_text("await supabase.rpc('rpc_magic')\n")
    return root.resolve()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo", GOOD_ROWS)


def test_mapping_loads(repo: Path) -> None:
    rows = load_mapping(repo)
    assert [(r.id, r.path_re is None, r.content_re is None) for r in rows] == [
        ("INV-DEMO-1", False, True),
        ("INV-DEMO-1", True, False),
    ]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (f"INV-DEMO-1\t{INV_FILE}\t(^|/)src/governed\\.ts$", "expected 4 tab-separated columns"),
        (f"INV-DEMO-1\t{INV_FILE}\t(^|/)src/(unclosed\t-", "regex does not compile"),
        ("INV-DEMO-1\t../../etc/passwd\t-\trpc_magic", "bad invariant file"),
        (f"not-an-id\t{INV_FILE}\t-\trpc_magic", "bad id"),
        (f"INV-DEMO-1\t{INV_FILE}\t-\t-", "both patterns are '-'"),
    ],
)
def test_malformed_mapping_line(tmp_path: Path, row: str, reason: str) -> None:
    repo = make_repo(tmp_path / "repo", [*GOOD_ROWS, row])
    with pytest.raises(ToolError, match=f"malformed mapping entry at .*invariants.tsv:5: {re.escape(reason)}"):
        load_mapping(repo)


def test_missing_mapping(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="mapping file not found"):
        load_mapping(tmp_path)


def test_path_inside_repo(repo: Path) -> None:
    real, rel = resolve_in_repo(repo, "src/../src/governed.ts")
    assert rel == "src/governed.ts"
    assert real == repo / "src/governed.ts"
    assert resolve_in_repo(repo, str(repo / "src/governed.ts"))[1] == "src/governed.ts"


def test_missing_file(repo: Path) -> None:
    with pytest.raises(ToolError, match="file not found"):
        resolve_in_repo(repo, "src/missing.ts")


def test_directory_is_not_a_file(repo: Path) -> None:
    with pytest.raises(ToolError, match="not a regular file"):
        resolve_in_repo(repo, "src")


@pytest.mark.parametrize("path", ["../outside.txt", "src/../../outside.txt", "/etc/passwd", "../missing-outside.txt"])
def test_path_escaping_repo(repo: Path, path: str) -> None:
    (repo.parent / "outside.txt").write_text("rpc_magic\n")
    with pytest.raises(ToolError, match="outside the repository"):
        resolve_in_repo(repo, path)


def test_symlink_escaping_repo(repo: Path) -> None:
    secret = repo.parent / "secret.ts"
    secret.write_text("rpc_magic\n")
    os.symlink(secret, repo / "src/link.ts")
    with pytest.raises(ToolError, match="outside the repository \\(symlink\\)"):
        resolve_in_repo(repo, "src/link.ts")
