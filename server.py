"""MCP server: which domain invariants govern a file in a repository.

The mapping is a generated tab-separated table (`.ai/rule/gate/invariants.tsv`) that an editor
hook already reads to push invariants at edit time. This server reads the same table, so there is
one source of truth: the hook pushes invariants, this server lets an agent pull them on demand.

Read-only, stdio only. It reads files under the configured repository root and nothing else:
no network, no writes, no subprocesses.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# Pydantic builds the tools' output schema from these TypedDicts and, before Python 3.12, only
# accepts the typing_extensions version; with typing's, the SDK silently drops structured output.
if sys.version_info >= (3, 12):
    from typing import TypedDict
else:
    from typing_extensions import TypedDict

MAPPING_REL = ".ai/rule/gate/invariants.tsv"
INV_FILE_RE = re.compile(r"^\.ai/domain/[a-z0-9_]+/inv/INV-[A-Za-z0-9-]+\.md$")
INV_ID_RE = re.compile(r"^INV-[A-Za-z0-9-]+$")
# The hook skips keyword-only rows for these trees: docs and tooling quote table names as fixtures.
KEYWORD_EXEMPT_RE = re.compile(r"(^|/)(\.ai|\.claude|tools|docs)/")
MAX_CONTENT_BYTES = 2_000_000
FRONT_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)


class Invariant(TypedDict):
    id: str
    domain: str
    status: str
    has_test: bool
    tests: list[str]
    related: list[str]
    source: str
    matched_by: list[str]
    text: str


class FileInvariants(TypedDict):
    path: str
    count: int
    invariants: list[Invariant]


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


def build_invariant(root: Path, rel: str, matched_by: list[str]) -> Invariant:
    """Front matter + body of one invariant file, read the way the mapping generator reads it."""
    try:
        text = (root / rel).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ToolError(f"malformed mapping entry: invariant file missing: {rel}") from None
    m = FRONT_RE.match(text)
    if not m:
        raise ToolError(f"malformed invariant file (no front matter): {rel}")
    front = m.group(1)

    def scalar(key: str) -> str:
        hit = re.search(rf"^{key}: (.*)$", front, re.M)
        return hit.group(1).strip() if hit else ""

    def str_list(key: str) -> list[str]:
        raw = scalar(key)
        try:
            value = json.loads(raw) if raw else []
        except json.JSONDecodeError:
            raise ToolError(f"malformed invariant file ({key} is not JSON): {rel}") from None
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ToolError(f"malformed invariant file ({key} is not a list of strings): {rel}")
        return value

    body = "\n".join(ln for ln in text[m.end() :].splitlines() if not ln.startswith("<!-- Binding invariant")).strip()
    tests = str_list("tests")
    return Invariant(
        id=scalar("id"),
        domain=scalar("domain"),
        status=scalar("status"),
        has_test=bool(tests),
        tests=tests,
        related=str_list("related"),
        source=rel,
        matched_by=matched_by,
        text=body,
    )


def invariants_for_file(root: Path, path: str) -> FileInvariants:
    """Path rows match the repo-relative path; keyword rows match the file's current text.

    The hook matches keyword rows against the text of an edit; with no edit in hand, the whole
    file is the closest equivalent (broader: any keyword anywhere in the file counts).
    """
    real, rel = resolve_in_repo(root, path)
    rows = load_mapping(root)
    content: str | None = None
    keyword_ok = not KEYWORD_EXEMPT_RE.search(rel)
    hits: dict[str, tuple[str, list[str]]] = {}
    for row in rows:
        if row.path_re is not None and not row.path_re.search(rel):
            continue
        if row.content_re is not None:
            if row.path_re is None and not keyword_ok:
                continue
            if content is None:
                with real.open("rb") as fh:
                    content = fh.read(MAX_CONTENT_BYTES).decode("utf-8", errors="replace")
            if not row.content_re.search(content):
                continue
        reason = "path" if row.content_re is None else f"keyword: {row.content_re.pattern}"
        file, reasons = hits.setdefault(row.id, (row.file, []))
        if reason not in reasons:
            reasons.append(reason)
    if not hits:
        raise ToolError(f"no invariants apply to {rel}")
    invariants = [build_invariant(root, file, reasons) for file, reasons in hits.values()]
    return FileInvariants(path=rel, count=len(invariants), invariants=invariants)


def invariant_by_id(root: Path, inv_id: str) -> Invariant:
    """One invariant by id, found through the mapping (the id must appear in it)."""
    if not INV_ID_RE.match(inv_id):
        raise ToolError(f"not an invariant id: {inv_id!r} (expected e.g. INV-ORDER-3)")
    for row in load_mapping(root):
        if row.id == inv_id:
            return build_invariant(root, row.file, [])
    raise ToolError(f"invariant not in mapping: {inv_id}")


READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


mcp = MCPServer(
    "invariants",
    instructions="Look up the binding domain invariants that govern a repository file before you change it.",
)


@mcp.tool(annotations=READ_ONLY)
def get_invariants_for_file(path: str) -> FileInvariants:
    """Domain invariants that govern a repo file (path relative to the repo root).

    Same mapping the edit hook reads (.ai/rule/gate/invariants.tsv). Each result says why it
    matched ('path' or 'keyword: <regex>') and whether a test is listed for it.
    """
    return invariants_for_file(repo_root(), path)


@mcp.tool(annotations=READ_ONLY)
def get_invariant(id: str) -> Invariant:
    """One invariant by id, e.g. INV-ORDER-3: its text, domain, status and listed tests."""
    return invariant_by_id(repo_root(), id)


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
