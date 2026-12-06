"""Where the kernel's types may be built or called (D-004 item 2): AST rules, each with a listed
allowlist and a self-test that it catches what it should."""

import ast
from pathlib import Path

from kernel_astutil import import_map, in_kernel, package_of, qualified

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "fri"
KERNEL = "src/fri/kernel/"

# Files that may create a MEMBER_TO_OWNER audience. Only the request, report and support intake
# paths may, as a fact about the row; model output alone never does. Add a path here on purpose,
# in review, when an intake path joins the kernel.
MEMBER_TO_OWNER_SITES: frozenset[str] = frozenset()

# Files outside the kernel that call `derive(...)`: the escape hatch for a new `Readable` that is
# neither `.map`, `map_n` nor `join`. Each one is reviewed.
DERIVE_SITES: frozenset[str] = frozenset()


def fixed_sites() -> frozenset[str]:
    lines = (SRC / "kernel" / "FIXED_SITES").read_text().splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


def calls(name: str):
    """Calls of the kernel's `name`, resolved through imports: `sensor.Readable(1)` isn't one."""

    def find(tree, imap):
        return [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and in_kernel(qualified(n.func, imap), name)
        ]

    return find


def literal_text_or_number(arg):
    """A str literal, or a number literal (a negative one is `-` on a constant): never bytes or a bool."""
    if isinstance(arg, ast.UnaryOp) and isinstance(arg.op, (ast.USub, ast.UAdd)):
        arg = arg.operand
    return isinstance(arg, ast.Constant) and type(arg.value) in (str, int, float)


def fixed_not_a_literal(tree, imap):
    """A str or number literal is fine anywhere; bytes (literal or not) and anything computed are
    listed. Fri's own arithmetic goes through `kernel.compute` and `kernel.now`."""
    out = []
    for n in calls("Fixed")(tree, imap):
        arg = n.args[0] if n.args else next((k.value for k in n.keywords), None)
        if not literal_text_or_number(arg):
            out.append(n)
    return out


MTO = {"MEMBER_TO_OWNER", "member_to_owner"}


def member_to_owner(tree, imap):
    """Construction of the audience: its constructor, or the kind named outside a comparison or
    `case` pattern. A bare string that happens to say the same is nothing."""
    inspected = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare):
            for operand in (n.left, *n.comparators):
                inspected.add(id(operand))
                if isinstance(operand, (ast.Tuple, ast.List, ast.Set)):
                    inspected |= {id(e) for e in operand.elts}
        elif isinstance(n, ast.MatchValue):
            inspected.add(id(n.value))

    def is_kind(node):
        return in_kernel(qualified(node, imap), "Kind")

    def text(node):
        return isinstance(node, ast.Constant) and node.value in MTO

    out = []
    for n in ast.walk(tree):
        if id(n) in inspected:
            continue
        if isinstance(n, ast.Call):
            if in_kernel(qualified(n.func, imap), "member_to_owner"):
                out.append(n)
            elif (
                isinstance(n.func, ast.Name)
                and n.func.id == "getattr"
                and len(n.args) == 2
                and is_kind(n.args[0])
                and text(n.args[1])
            ):
                out.append(n)
            elif is_kind(n.func) and n.args and text(n.args[0]):  # Kind("member_to_owner")
                out.append(n)
        elif isinstance(n, ast.Attribute) and n.attr in MTO and is_kind(n.value):
            out.append(n)
        elif isinstance(n, ast.Subscript) and is_kind(n.value) and text(n.slice):
            out.append(n)
    return out


def kernel_derive(tree, imap):
    return calls("derive")(tree, imap)


# rule name -> (finder, is this relative path allowed to have a hit?)
DISCORD_TRANSPORT = KERNEL + "discord_transport.py"
RULES = {
    "Authorized( only in kernel/policy.py": (
        calls("Authorized"),
        lambda r: r == KERNEL + "policy.py",
    ),
    "Formatted( only in the kernel": (
        calls("Formatted"),
        lambda r: r.startswith(KERNEL),
    ),
    "Readable( only in state and kernel": (
        calls("Readable"),
        lambda r: r.startswith(("src/fri/state/", KERNEL)),
    ),
    "Fixed( with bytes or a computed value only at listed sites": (
        fixed_not_a_literal,
        lambda r: r.startswith(KERNEL) or r in fixed_sites(),
    ),
    "MEMBER_TO_OWNER only at listed sites": (
        member_to_owner,
        lambda r: r == KERNEL + "audience.py" or r in MEMBER_TO_OWNER_SITES,
    ),
    "derive( only at listed sites": (
        kernel_derive,
        lambda r: r.startswith(KERNEL) or r in DERIVE_SITES,
    ),
    "synthetic( only in evals": (
        calls("synthetic"),
        lambda r: r.startswith(("src/fri/evals/", KERNEL)),
    ),
}
# the fence primitives: kernel files only, and not the Discord module, which uses the helpers
for _name in ("fence", "check_fence", "from_message"):
    RULES[f"{_name}( only in the kernel, not the Discord module"] = (
        calls(_name),
        lambda r: r.startswith(KERNEL) and r != DISCORD_TRANSPORT,
    )
# the helpers: the Discord module only (the file does not exist yet; the rule lists it)
for _name in ("fenced_fetch", "fenced_scan", "from_cache"):
    RULES[f"{_name}( only in kernel/discord_transport.py"] = (
        calls(_name),
        lambda r: r == DISCORD_TRANSPORT,
    )
RULES["_store_changed( only in the kernel, not the Discord module"] = (
    calls("_store_changed"),
    lambda r: r.startswith(KERNEL) and r != DISCORD_TRANSPORT,
)
# the counter's reader has one site, as its docstring says
RULES["store_changes( only in kernel/fenced.py"] = (
    calls("store_changes"),
    lambda r: r == KERNEL + "fenced.py",
)


def find(rule: str, source: str, rel: str) -> list[ast.AST]:
    finder, allowed = RULES[rule]
    if allowed(rel):
        return []
    tree = ast.parse(source)
    return finder(tree, import_map(tree, package_of(rel)))


def test_the_rules_hold_over_the_source():
    bad = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        text = path.read_text()
        bad += [f"{rel}: {rule}" for rule in RULES if find(rule, text, rel)]
    assert bad == []


def test_the_allowlists_start_empty():
    assert MEMBER_TO_OWNER_SITES == DERIVE_SITES == frozenset()
    # The persona's core texts and per-turn rules are the only listed Fixed sites (C-5a.2).
    assert fixed_sites() == {"src/fri/persona/core.py", "src/fri/persona/rules.py"}
