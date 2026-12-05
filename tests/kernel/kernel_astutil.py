"""Shared by the kernel's AST guards: resolve imports to absolute dotted names."""

import ast


def package_of(rel: str) -> list[str]:
    """`src/fri/kernel/x.py` -> ['fri', 'kernel']."""
    return rel.split("/")[1:-1]


def resolve_from(package: list[str], level: int, module: str | None) -> str | None:
    """The absolute module of a `from ... import`, or None if it climbs out of the top package."""
    if not level:
        return module or ""
    keep = len(package) - (level - 1)
    if keep < 1:
        return None
    return ".".join(package[:keep] + ([module] if module else []))


def import_map(tree: ast.AST, package: list[str]) -> dict[str, str]:
    """Local name -> the dotted name it was imported as (aliases resolved)."""
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    names[a.asname] = a.name
                else:
                    names[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_from(package, node.level, node.module)
            if module is None:
                continue
            for a in node.names:
                names[a.asname or a.name] = f"{module}.{a.name}" if module else a.name
    return names


def qualified(node: ast.AST, imap: dict[str, str]) -> str | None:
    """The dotted name an expression resolves to through imports, or None."""
    if isinstance(node, ast.Name):
        return imap.get(node.id)
    if isinstance(node, ast.Attribute):
        base = qualified(node.value, imap)
        return f"{base}.{node.attr}" if base else None
    return None


def in_kernel(dotted: str | None, name: str | None = None) -> bool:
    """Is it `fri.kernel…` (not `fri.kernel_tools`), optionally ending in `.name`?"""
    if not dotted or not (dotted == "fri.kernel" or dotted.startswith("fri.kernel.")):
        return False
    return name is None or dotted.endswith("." + name)
