"""MCP server: which domain invariants govern a file in a repository.

The mapping is a generated tab-separated table (`.ai/rule/gate/invariants.tsv`) that an editor
hook already reads to push invariants at edit time. This server reads the same table, so there is
one source of truth: the hook pushes invariants, this server lets an agent pull them on demand.

Read-only, stdio only. It reads files under the configured repository root and nothing else:
no network, no writes, no subprocesses.
"""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

MAPPING_REL = ".ai/rule/gate/invariants.tsv"
INV_FILE_RE = re.compile(r"^\.ai/domain/[a-z0-9_]+/inv/INV-[A-Za-z0-9-]+\.md$")
INV_ID_RE = re.compile(r"^INV-[A-Za-z0-9-]+$")


@dataclass(frozen=True)
class Row:
    """One mapping line: `path_re` / `content_re` are None where the table says `-` (= any)."""

    id: str
    file: str
    path_re: re.Pattern[str] | None
    content_re: re.Pattern[str] | None


def parse_mapping_line(line: str, lineno: int) -> Row:
    """Parse one tsv line; a bad line is an error, never skipped, so a lookup can't silently shrink."""
    cols = line.rstrip("\n").split("\t")
    if len(cols) != 4:
        raise ToolError(f"malformed mapping entry at {MAPPING_REL}:{lineno}: expected 4 tab-separated columns, got {len(cols)}")
    inv_id, file, path_src, content_src = cols
    if not INV_ID_RE.match(inv_id):
        raise ToolError(f"malformed mapping entry at {MAPPING_REL}:{lineno}: bad id {inv_id!r}")
    if not INV_FILE_RE.match(file):
        raise ToolError(f"malformed mapping entry at {MAPPING_REL}:{lineno}: bad invariant file {file!r}")
    if path_src == "-" and content_src == "-":
        raise ToolError(f"malformed mapping entry at {MAPPING_REL}:{lineno}: both patterns are '-'")
    try:
        path_re = None if path_src == "-" else re.compile(path_src)
        content_re = None if content_src == "-" else re.compile(content_src)
    except re.error as e:
        raise ToolError(f"malformed mapping entry at {MAPPING_REL}:{lineno}: regex does not compile ({e})") from None
    return Row(inv_id, file, path_re, content_re)


@lru_cache(maxsize=4)
def _load_mapping_cached(mapping: Path, _mtime_ns: int, _size: int) -> tuple[Row, ...]:
    rows: list[Row] = []
    with mapping.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip() or line.startswith("#"):
                continue
            rows.append(parse_mapping_line(line, lineno))
    return tuple(rows)


def load_mapping(root: Path) -> tuple[Row, ...]:
    """All mapping rows, re-read only when the tsv changes (keyed on mtime + size)."""
    mapping = root / MAPPING_REL
    try:
        st = mapping.stat()
    except FileNotFoundError:
        raise ToolError(f"mapping file not found: {MAPPING_REL}") from None
    return _load_mapping_cached(mapping, st.st_mtime_ns, st.st_size)


_root_override: Path | None = None


def repo_root() -> Path:
    """The repository root: `--repo-root` if given, else `INVARIANTS_REPO_ROOT`."""
    if _root_override is not None:
        return _root_override
    env = os.environ.get("INVARIANTS_REPO_ROOT")
    if not env:
        raise ToolError("no repository root configured: pass --repo-root or set INVARIANTS_REPO_ROOT")
    return Path(env).resolve()


def resolve_in_repo(root: Path, path: str) -> tuple[Path, str]:
    """Return (real file, repo-relative path as given) or raise; rejects `..` and symlink escapes.

    Two checks: a lexical one on the normalised path (catches `../x` and absolute paths elsewhere,
    even when the target does not exist), then one on the fully resolved path (catches a symlink
    inside the repo that points outside it).
    """
    if not path or "\x00" in path:
        raise ToolError("path is empty or contains a NUL byte")
    candidate = Path(path) if os.path.isabs(path) else root / path
    lexical = Path(os.path.normpath(candidate))
    if not lexical.is_relative_to(root):
        raise ToolError(f"path is outside the repository: {path}")
    try:
        real = lexical.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        raise ToolError(f"file not found: {path}") from None
    if not real.is_relative_to(root):
        raise ToolError(f"path is outside the repository (symlink): {path}")
    if not real.is_file():
        raise ToolError(f"not a regular file: {path}")
    return real, lexical.relative_to(root).as_posix()


mcp = MCPServer(
    "invariants",
    instructions="Look up the binding domain invariants that govern a repository file before you change it.",
)


def main(argv: list[str] | None = None) -> None:
    """Entry point (`invariants-mcp --repo-root <path>`): speaks MCP over stdio until the client closes."""
    global _root_override
    parser = argparse.ArgumentParser(prog="invariants-mcp", description="Read-only MCP server for domain invariants (stdio).")
    parser.add_argument("--repo-root", type=Path, help="repository root (default: $INVARIANTS_REPO_ROOT)")
    args = parser.parse_args(argv)
    if args.repo_root is not None:
        _root_override = args.repo_root.resolve()
    try:
        root = repo_root()
    except ToolError as e:
        parser.error(str(e))
    if not (root / MAPPING_REL).is_file():
        parser.error(f"{MAPPING_REL} not found under {root}")
    mcp.run()


if __name__ == "__main__":
    main()
