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
