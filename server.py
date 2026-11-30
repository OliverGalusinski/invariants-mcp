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
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

MAPPING_REL = ".ai/rule/gate/invariants.tsv"


_root_override: Path | None = None


def repo_root() -> Path:
    """The repository root: `--repo-root` if given, else `INVARIANTS_REPO_ROOT`."""
    if _root_override is not None:
        return _root_override
    env = os.environ.get("INVARIANTS_REPO_ROOT")
    if not env:
        raise ToolError("no repository root configured: pass --repo-root or set INVARIANTS_REPO_ROOT")
    return Path(env).resolve()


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
