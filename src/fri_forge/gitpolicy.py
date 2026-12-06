"""Hardened git and path checks, ported from Gene's `src/gene/policy.py` (commit dfaab9f, GPL-3.0; same author).

Changes from the original: allowed prefixes are a parameter, modes are read from the diff of the changed
paths only (a trunk may hold ordinary symlinks), the credential check is a parameter, and git can take
extra environment (the fetch's proxy header).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Mapping

SUFFIXES = (".py", ".json", ".md", ".txt")
MAX_BYTES = 1_000_000
SHA = re.compile(r"[0-9a-f]{40}")
Credentials = Callable[[str, bool], bool]


HELD_OUT = "src/fri/evals/fixtures/held_out/"  # the evals the agent is scored on: never in its tree


def exclude_held_out(root: Path) -> None:
    """Sparse checkout, set before the first checkout: the held-out folder is never written into the agent's
    tree. Its files stay in the index (skip-worktree), so a diff against the base shows them neither deleted
    nor changed, and the commit still carries them."""
    (root / ".git" / "info").mkdir(exist_ok=True)
    (root / ".git" / "info" / "sparse-checkout").write_text(f"/*\n!/{HELD_OUT}\n")
    git(root, "config", "core.sparseCheckout", "true")


class NoChanges(ValueError):
    pass


def git(root: Path, *args: str, raw: bool = False, env: Mapping[str, str] | None = None,
        timeout: float = 300):
    # Disable hooks, file protocols and user-supplied Git configuration.
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_TERMINAL_PROMPT": "0", **(env or {})})
    result = subprocess.run(
        ["git", "-c", f"safe.directory={root}", "-c", "core.hooksPath=/dev/null",
         "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=never",
         "-c", "http.followRedirects=false", *args],
        cwd=root, env=environment, capture_output=True, text=not raw, check=True, timeout=timeout)
    return result.stdout if raw else result.stdout.strip()


def git_z(root: Path, *args: str) -> list[str]:
    """The NUL-separated fields of a `-z` command. Never stripped: a file name may start or end with whitespace."""
    return git(root, *args, "-z", raw=True).decode().split("\0")


def under(path: str, prefixes: Iterable[str]) -> bool:
    return any(path.startswith(p if p.endswith("/") else p + "/") or path == p for p in prefixes)


def validate_paths(paths: list[str], allowed: Iterable[str]) -> None:
    if not paths:
        raise NoChanges("No changes were produced")
    for path in paths:
        if "\\" in path or "\x00" in path or any(p in (".git", "..", ".", "") for p in path.split("/")):
            raise ValueError(f"Job changed a protected path: {path}")
        if not under(path, allowed):
            raise ValueError(f"Job changed a path outside its allowed paths: {path}")
        if Path(path).suffix not in SUFFIXES:
            raise ValueError(f"Unsupported file: {path}")


def _check_text(name: str, data: bytes, credentials: Credentials) -> None:
    if len(data) > MAX_BYTES:
        raise ValueError(f"Unsupported or oversized file: {name}")
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise ValueError(f"Unsupported or oversized file: {name}") from None
    if credentials(text, Path(name).suffix == ".py"):
        raise ValueError(f"Potential credentials found in candidate file: {name}")


def changed_in_checkout(root: Path) -> list[str]:
    """Tracked changes and every untracked file, ignored ones included: an ignore rule hides nothing."""
    tracked = git_z(root, "diff", "--name-only", "--no-renames", "HEAD")
    untracked = git_z(root, "ls-files", "--others")
    return sorted({p for p in tracked + untracked if p})


def validate_checkout(root: Path, allowed: Iterable[str], credentials: Credentials) -> list[str]:
    paths = changed_in_checkout(root)
    validate_paths(paths, allowed)
    for name in paths:
        path = root / name
        # Reject symlinks anywhere in the path, including deleted files' parents.
        for item in (path, *path.parents):
            if item == root:
                break
            if item.is_symlink():
                raise ValueError(f"Symlinks are not allowed: {name}")
        if path.exists() or path.is_symlink():
            if not path.is_file():
                raise ValueError(f"Unsupported or oversized file: {name}")
            _check_text(name, path.read_bytes(), credentials)
    return paths


def changed_in_commit(root: Path, base: str, sha: str) -> list[tuple[str, str]]:
    """(mode, path) for each path `sha` changes from `base`; mode 000000 is a deletion."""
    if not SHA.fullmatch(base) or not SHA.fullmatch(sha):
        raise ValueError("Invalid SHA")
    git(root, "merge-base", "--is-ancestor", base, sha)
    fields = git_z(root, "diff", "--raw", "--no-renames", "--no-abbrev", base, sha)
    return [(meta.split()[1], name) for meta, name in zip(fields[0::2], fields[1::2])]


def validate_commit(root: Path, base: str, sha: str, allowed: Iterable[str],
                    credentials: Credentials) -> list[str]:
    changes = changed_in_commit(root, base, sha)
    names = [name for _, name in changes]
    for mode, name in changes:
        # Git mode 120000 is a symlink, 160000 a submodule. Only ordinary files ship.
        if mode not in ("100644", "100755", "000000"):
            raise ValueError(f"Unsupported Git object: {name}")
    validate_paths(names, allowed)
    for mode, name in changes:
        if mode != "000000":
            _check_text(name, git(root, "show", f"{sha}:{name}", raw=True), credentials)
    return names
