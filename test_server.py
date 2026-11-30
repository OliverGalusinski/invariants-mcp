"""Tests for server.py against a tiny fake repository."""

from __future__ import annotations

from pathlib import Path

import pytest

import server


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
