"""The gate: what a candidate may change, decided by the wrapper from policy that lives outside the candidate."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping

from .gitpolicy import (
    Credentials,
    changed_in_checkout,
    changed_in_commit,
    git,
    validate_checkout,
    validate_commit,
)
from .repair import validate_sources

# The manifest in each repo, read from the job's base commit. A repo with no entry has no manifest.
MANIFESTS = {"fri": "src/fri/kernel/KERNEL_PATHS"}


class GateRefused(ValueError):
    """The candidate (or the job's own paths) broke a rule. The message names a rule and a path, never content."""


def _glob_regex(glob: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))


def matches(path: str, glob: str) -> bool:
    # shortcut: replace with fri.kernel.paths.matches when A adds it (same semantics: anchored at the repo
    # root, `**` crosses directories, `*` and `?` stay inside one).
    return _glob_regex(glob).fullmatch(path) is not None


def kernel_globs(root: Path, base: str, repo: str) -> list[str]:
    """The manifest as text at `base` (`git show`), never the working tree: a candidate can't edit its own gate."""
    name = MANIFESTS.get(repo)
    if name is None:
        return []
    lines = git(root, "show", f"{base}:{name}").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def intersects(prefix: str, glob: str) -> bool:
    """Could a path under `prefix` match `glob`? Conservative: compares the literal part before a wildcard."""
    literal = re.split(r"[*?]", glob, maxsplit=1)[0]
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    return matches(prefix + "x", glob) or literal.startswith(prefix) or prefix.startswith(literal)


@dataclass(frozen=True)
class Policy:
    base: str
    allowed: tuple[str, ...]
    kernel: tuple[str, ...]
    credentials: Credentials
    frozen: Mapping[str, str] = field(default_factory=dict)  # repair jobs: test path -> sha256
    secrets: tuple[str, ...] = ()  # exact strings (the job token, the forge bearer) no candidate path or file may hold

    def __post_init__(self):
        for prefix in self.allowed:
            if (not prefix or prefix.startswith("/") or ".." in Path(prefix).parts
                    or any(intersects(prefix, glob) for glob in self.kernel)):
                raise GateRefused(f"Allowed path is invalid or reaches the kernel: {prefix}")


def _scope(paths: Iterable[str], policy: Policy) -> None:
    for name in paths:
        if any(matches(name, glob) for glob in policy.kernel):
            raise GateRefused(f"Change touches a kernel path: {name}")


def check_worktree(root: Path, policy: Policy) -> list[str]:
    """Before the candidate's tests run: its checkout may change only what the job allows."""
    _guard(lambda: _scope(changed_in_checkout(root), policy))  # the kernel rule is reported first
    return _finish(root, policy, _guard(lambda: validate_checkout(root, policy.allowed, policy.credentials)),
                   lambda name: (root / name).read_bytes())


def _no_secrets(root: Path, sha: str, policy: Policy) -> None:
    """Byte match, so a path or file that holds a secret in any encoding the agent can write plainly is refused.
    The reasons name the rule, never the value."""
    wanted = [s.encode() for s in policy.secrets if s]
    changes = changed_in_commit(root, policy.base, sha)
    if any(w in name.encode() for _, name in changes for w in wanted):
        raise GateRefused("Candidate path contains a job credential")
    for mode, name in changes:
        if mode != "000000" and any(w in git(root, "show", f"{sha}:{name}", raw=True) for w in wanted):
            raise GateRefused("Candidate file contains a job credential")


def check_commit(root: Path, sha: str, policy: Policy) -> list[str]:
    """After the commit: the same rules on the committed tree and its Git modes."""
    _guard(lambda: _scope([n for _, n in changed_in_commit(root, policy.base, sha)], policy))
    _guard(lambda: _no_secrets(root, sha, policy))
    paths = _guard(lambda: validate_commit(root, policy.base, sha, policy.allowed, policy.credentials))
    return _finish(root, policy, paths, lambda name: git(root, "show", f"{sha}:{name}", raw=True))


def _guard(call):
    try:
        return call()
    except GateRefused:
        raise
    except Exception as exc:  # NoChanges, ValueError, a git failure: all refuse
        raise GateRefused(str(exc) if isinstance(exc, ValueError) else f"Git check failed: {type(exc).__name__}") from None


def _finish(root: Path, policy: Policy, paths: list[str], read) -> list[str]:
    _scope(paths, policy)
    if policy.frozen:
        try:
            validate_sources(root, policy.base, paths, read, policy.frozen)
        except ValueError as exc:
            raise GateRefused(str(exc)) from None
        except Exception as exc:  # a deleted file or a git failure: refuse, naming only the type
            raise GateRefused(f"Repair check failed: {type(exc).__name__}") from None
    return paths
