import ast
import sys
from pathlib import Path

from kernel_astutil import import_map, qualified, resolve_from

SRC = Path(__file__).resolve().parents[2] / "src"
KERNEL = "fri.kernel"
# E-4a's Discord module: the one kernel file that may import the third-party discord library.
KERNEL_THIRD_PARTY = {"src/fri/kernel/discord_transport.py": ("discord",)}


def imports(path: Path, src: Path) -> list[tuple[int, str]]:
    """Every module a file imports, as an absolute dotted name (relative imports resolved)."""
    package = list(path.relative_to(src).parent.parts)
    found = []
    tree = ast.parse(path.read_text())
    imap = import_map(tree, package)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_from(package, node.level, node.module)
            if module is None:
                found.append((node.lineno, "<beyond the top-level package>"))
            elif node.module is None or module == "fri":  # `from . import x`: x is the module
                found += [(node.lineno, f"{module}.{a.name}") for a in node.names]
            else:
                found.append((node.lineno, module))
        elif isinstance(node, ast.Call):
            target = qualified(node.func, imap)
            if target in ("importlib.import_module", "importlib.__import__") or (
                isinstance(node.func, ast.Name) and node.func.id == "__import__"
            ):
                arg = node.args[0] if node.args else None
                literal = isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                found.append((node.lineno, arg.value if literal else "<dynamic import>"))
    return found


def in_package(module: str, package: str) -> bool:
    return module == package or module.startswith(package + ".")


def kernel_allows(module: str, rel: str) -> bool:
    top = module.split(".")[0]
    return (
        top in sys.stdlib_module_names
        or in_package(module, KERNEL)
        or top in KERNEL_THIRD_PARTY.get(rel, ())
    )


def state_allows(module: str, rel: str) -> bool:
    if module.startswith(("<", ".")):  # dynamic or out-of-package: not resolvable, so refused
        return False
    return not (module == "fri" or in_package(module, "fri")) or any(
        in_package(module, p) for p in (KERNEL, "fri.state")
    )


def violations(src: Path, package: str, allows) -> list[str]:
    bad = []
    for path in sorted((src / "fri" / package).rglob("*.py")):
        rel = path.relative_to(src.parent).as_posix()
        bad += [f"{rel}:{n} imports {m}" for n, m in imports(path, src) if not allows(m, rel)]
    return bad


def test_kernel_imports_only_the_stdlib_and_itself():
    assert violations(SRC, "kernel", kernel_allows) == []


def test_state_imports_only_kernel_and_state_from_fri():
    assert violations(SRC, "state", state_allows) == []


def tree(tmp_path: Path, package: str, source: str, name: str = "a.py") -> Path:
    pkg = tmp_path / "src" / "fri" / package
    pkg.mkdir(parents=True)
    (pkg / name).write_text(source)
    return tmp_path / "src"


def test_the_kernel_rule_catches_violations(tmp_path):
    src = tree(
        tmp_path,
        "kernel",
        "import fri.fri\nfrom fri import x\nfrom .. import y\nimport requests\n"
        "import importlib\nimportlib.import_module('fri.fri')\n__import__('fri.fri')\n"
        "from importlib import import_module\nimport_module(name)\n"
        "from ... import z\nimport discord\nfrom fri.state import q\n",
    )
    assert len(violations(src, "kernel", kernel_allows)) == 10


def test_the_kernel_rule_passes_what_it_should(tmp_path):
    src = tree(
        tmp_path,
        "kernel",
        "from __future__ import annotations\nimport json, asyncio\nfrom . import ids\n"
        "from .ids import X\nfrom fri.kernel import ids as i\nfrom fri.kernel.ids import Y\n"
        "from .. kernel import z\nfrom fri import kernel\nimport fri.kernel.sinks\n",
    )
    assert violations(src, "kernel", kernel_allows) == []


def test_only_the_discord_transport_may_import_discord(tmp_path):
    ok = tree(tmp_path / "ok", "kernel", "import discord\n", name="discord_transport.py")
    assert violations(ok, "kernel", kernel_allows) == []
    other = tree(tmp_path / "other", "kernel", "import discord\n", name="sinks.py")
    assert len(violations(other, "kernel", kernel_allows)) == 1
    assert kernel_allows("discord.ui", "src/fri/kernel/discord_transport.py")
    assert not kernel_allows("discord.ui", "src/fri/kernel/sinks.py")
    assert not kernel_allows("aiohttp", "src/fri/kernel/discord_transport.py")


def test_the_state_rule(tmp_path):
    bad = tree(
        tmp_path / "bad",
        "state",
        "from .. import fri_agent\nimport fri.fri\nfrom fri import fri_chat\n",
    )
    assert len(violations(bad, "state", state_allows)) == 3
    dynamic = tree(
        tmp_path / "dynamic",
        "state",
        "import importlib\nfrom importlib import import_module as im\nfrom ... import z\n"
        "importlib.import_module(name)\nim('fri.fri_agent')\nim(name)\n__import__(name)\n",
    )
    assert len(violations(dynamic, "state", state_allows)) == 5
    good = tree(
        tmp_path / "good",
        "state",
        "from .. import kernel\nfrom ..kernel import ids\nfrom . import facade\n"
        "import fri.state.facade\nimport pydantic\nfrom fri.kernel.ids import X\n",
    )
    assert violations(good, "state", state_allows) == []
