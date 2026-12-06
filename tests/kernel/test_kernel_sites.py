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
# the store read: one listed state file calls it; the counter's mover and reader are kernel-only, and
# not the Discord module, which stays off the raw primitives
STORE_READ_SITE = "src/fri/state/facade.py"
RULES["fenced_store_read( only in state/facade.py"] = (
    calls("fenced_store_read"),
    lambda r: r == STORE_READ_SITE,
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


OUT = "src/fri/surface/x.py"
EV = "from fri.kernel.evidence import {n}\n"


def hits(rule, source, rel=OUT):
    return len(find(rule, source, rel))


def test_authorized_and_readable_rules_catch():
    rule = "Authorized( only in kernel/policy.py"
    assert hits(rule, EV.format(n="Authorized") + "a = Authorized(1)") == 1
    assert hits(rule, "import fri.kernel.evidence as ev\nev.Authorized(1)") == 1
    assert hits(rule, "from fri.kernel import evidence\nevidence.Authorized(1)") == 1
    assert hits(rule, EV.format(n="Authorized as A") + "A(1)") == 1
    assert hits(rule, EV.format(n="Authorized") + "Authorized(1)", KERNEL + "policy.py") == 0
    assert hits(rule, EV.format(n="Authorized") + "Authorized(1)", KERNEL + "sinks.py") == 1
    rule = "Readable( only in state and kernel"
    assert hits(rule, EV.format(n="Readable") + "Readable(1)") == 1
    assert hits(rule, EV.format(n="Readable as R") + "R(1)") == 1
    assert hits(rule, EV.format(n="Readable") + "Readable(1)", "src/fri/state/x.py") == 0
    assert hits(rule, EV.format(n="Readable") + "Readable(1)", KERNEL + "evidence.py") == 0
    assert hits(rule, EV.format(n="Readable") + "x = Readable") == 0  # a mention
    # a class of the same name elsewhere is not the kernel's
    assert hits(rule, "import sensor\nsensor.Readable(1)") == 0
    assert hits(rule, "from sensor import Readable\nReadable(1)") == 0
    assert hits(rule, "class Readable: pass\nReadable(1)") == 0
    assert hits(rule, "import fri.kernel_tools as kt\nkt.Readable(1)") == 0


def test_fixed_rule_catches():
    rule = "Fixed( with bytes or a computed value only at listed sites"
    head = EV.format(n="Fixed")
    for fine in (
        'Fixed("a")',
        'Fixed(text="a")',
        "Fixed(3)",
        "Fixed(1.5)",
        "Fixed(-2)",
        "Fixed(0)",
    ):
        assert hits(rule, head + fine) == 0, fine
    for bad in (
        "Fixed(n + 1)",  # computed: kernel.compute, or a listed site
        "Fixed(True)",
        "Fixed(None)",
        "Fixed(-n)",
        "Fixed(~1)",
        "Fixed(name)",
        'Fixed(f"a{x}")',
        "Fixed(text=name)",
        'Fixed("a" + b)',
        "Fixed()",
        'Fixed(b"png")',  # bytes only at listed sites, literal or not
    ):
        assert hits(rule, head + bad) == 1, bad
    for bad in (
        "from fri.kernel.evidence import Fixed as F\nF(name)",
        "from fri.kernel import evidence\nevidence.Fixed(name)",
        "import fri.kernel.evidence as ev\nev.Fixed(b'x')",
    ):
        assert hits(rule, bad) == 1, bad
    assert hits(rule, head + "Fixed(name)", KERNEL + "evidence.py") == 0
    assert hits(rule, "from other import Fixed\nFixed(name)") == 0


KIND = "from fri.kernel.audience import Audience, Kind\n"


def test_formatted_rule_catches():
    rule = "Formatted( only in the kernel"
    head = EV.format(n="Formatted")
    assert hits(rule, head + 'Formatted("<@1>", s, r)') == 1
    assert hits(rule, "from fri.kernel.evidence import Formatted as F\nF(a, b, c)") == 1
    assert hits(rule, "import fri.kernel.evidence as ev\nev.Formatted(a, b, c)") == 1
    assert hits(rule, head + "Formatted(a, b, c)", KERNEL + "evidence.py") == 0
    assert hits(rule, head + "x = Formatted") == 0  # a mention
    assert hits(rule, "from other import Formatted\nFormatted(a)") == 0


def test_member_to_owner_rule_catches_construction_not_inspection():
    rule = "MEMBER_TO_OWNER only at listed sites"
    for bad in (
        "Audience.member_to_owner(a, b)",
        "Audience(Kind.MEMBER_TO_OWNER, member=a)",
        'Kind["MEMBER_TO_OWNER"]',
        'getattr(Kind, "MEMBER_TO_OWNER")',
        'Kind("member_to_owner")',
        "kinds = [Kind.MEMBER_TO_OWNER]",
        "x = Kind.MEMBER_TO_OWNER",
    ):
        assert hits(rule, KIND + bad) == 1, bad
    assert hits(rule, "from fri.kernel.audience import Audience as A\nA.member_to_owner(a, b)") == 1
    for fine in (
        "if a.kind == Kind.MEMBER_TO_OWNER: pass",
        "if a.kind is not Kind.MEMBER_TO_OWNER: pass",
        "if a.kind in (Kind.MEMBER_TO_OWNER, Kind.OWN): pass",
        'if a.kind == Kind["MEMBER_TO_OWNER"]: pass',
        "match a.kind:\n    case Kind.MEMBER_TO_OWNER:\n        pass\n    case _:\n        pass",
        'label = "member_to_owner"',  # a string that happens to say the same
        'if row.get("kind") == "MEMBER_TO_OWNER": pass',
        "x = 1",
    ):
        assert hits(rule, KIND + fine) == 0, fine
    # another library's `member_to_owner` or Kind is nothing
    assert hits(rule, "import other\nother.member_to_owner(a)") == 0
    assert hits(rule, "from other import Kind\nx = Kind.MEMBER_TO_OWNER") == 0
    assert hits(rule, KIND + "Audience.member_to_owner(a, b)", KERNEL + "audience.py") == 0
    assert hits(rule, KIND + "Audience.member_to_owner(a, b)", KERNEL + "sinks.py") == 1


def test_derive_rule_resolves_the_kernels_derive_only():
    rule = "derive( only at listed sites"
    for bad in (
        "from fri.kernel import derive\nderive(a, b, c)",
        "from fri.kernel import derive as d\nd(a, b, c)",
        "from fri.kernel.policy import derive\nderive(a, b, c)",
        "from fri import kernel\nkernel.derive(a, b, c)",
        "import fri.kernel as k\nk.derive(a, b, c)",
        "import fri.kernel\nfri.kernel.derive(a, b, c)",
        "from fri.kernel import policy\npolicy.derive(a, b, c)",
        "from ..kernel import derive\nderive(a, b, c)",
    ):
        assert hits(rule, bad) == 1, bad
    for fine in (  # another object's derive is not the kernel's
        "key.derive(a)",
        "def derive(x): return x\nderive(1)",
        "from cryptography import derive\nderive(1)",
        "import hashlib\nhashlib.derive(1)",
        "import fri.kernel_tools\nfri.kernel_tools.derive(1)",
        "from fri import kernel_tools\nkernel_tools.derive(1)",
        "from fri.kernel import derive\nx = derive",
    ):
        assert hits(rule, fine) == 0, fine
    assert hits(rule, "from fri.kernel import derive\nderive(1)", KERNEL + "policy.py") == 0


def test_the_fence_primitives_are_for_the_kernel_not_the_discord_module():
    for name in ("fence", "check_fence", "from_message"):
        rule = f"{name}( only in the kernel, not the Discord module"
        call = f"epochs.{name}(x)"
        head = "from fri.kernel import epochs\n"
        assert hits(rule, head + call) == 1
        assert hits(rule, head + call, "src/fri/surface/x.py") == 1
        assert hits(rule, head + call, DISCORD_TRANSPORT) == 1  # it uses the helpers instead
        assert hits(rule, head + call, KERNEL + "fenced.py") == 0
        assert hits(rule, f"from fri.kernel.evidence import {name} as f\nf(x)") == 1
        assert hits(rule, f"import other\nother.{name}(x)") == 0


def test_the_fence_helpers_are_for_the_discord_module_only():
    for name in ("fenced_fetch", "fenced_scan", "from_cache"):
        rule = f"{name}( only in kernel/discord_transport.py"
        head = f"from fri.kernel.fenced import {name}\n"
        assert hits(rule, head + f"await {name}(a, b, c)") == 1
        assert hits(rule, head + f"await {name}(a, b, c)", KERNEL + "sinks.py") == 1
        # the Discord module's file does not exist yet; a fixture stands in for it
        assert hits(rule, head + f"await {name}(a, b, c)", DISCORD_TRANSPORT) == 0
        assert hits(rule, f"from other import {name}\n{name}(a)") == 0


def test_synthetic_rule_catches():
    rule = "synthetic( only in evals"
    head = EV.format(n="synthetic")
    assert hits(rule, head + "synthetic(a, b)") == 1
    assert hits(rule, "from fri.kernel import evidence\nevidence.synthetic(a, b)") == 1
    assert hits(rule, head + "synthetic(a, b)", "src/fri/evals/x.py") == 0
    assert hits(rule, head + "x = synthetic") == 0


def test_the_store_read_is_for_one_state_file_and_the_counter_for_the_kernel():
    rule = "fenced_store_read( only in state/facade.py"
    head = "from fri.kernel.fenced import fenced_store_read\n"
    assert hits(rule, head + "await fenced_store_read(a, b)") == 1
    assert hits(rule, head + "await fenced_store_read(a, b)", KERNEL + "sinks.py") == 1
    assert hits(rule, head + "await fenced_store_read(a, b)", "src/fri/state/store.py") == 1
    assert hits(rule, head + "await fenced_store_read(a, b)", STORE_READ_SITE) == 0
    assert hits(rule, head + "await fenced_store_read(a, b)", DISCORD_TRANSPORT) == 1
    assert hits(rule, "from other import fenced_store_read\nfenced_store_read(a)") == 0
    rule = "_store_changed( only in the kernel, not the Discord module"
    head = "from fri.kernel.epochs import _store_changed\n"
    assert hits(rule, head + "_store_changed()") == 1
    assert hits(rule, "from fri.kernel import epochs\nepochs._store_changed()", STORE_READ_SITE) == 1
    assert hits(rule, head + "_store_changed()", KERNEL + "fenced.py") == 0
    assert hits(rule, head + "_store_changed()", DISCORD_TRANSPORT) == 1
    assert hits(rule, "from other import _store_changed\n_store_changed()") == 0
    rule = "store_changes( only in kernel/fenced.py"
    head = "from fri.kernel.epochs import store_changes\n"
    assert hits(rule, head + "store_changes()") == 1
    assert hits(rule, "from fri.kernel import epochs\nepochs.store_changes()", STORE_READ_SITE) == 1
    assert hits(rule, head + "store_changes()", KERNEL + "sinks.py") == 1  # SF2: another kernel file
    assert hits(rule, head + "store_changes()", DISCORD_TRANSPORT) == 1
    assert hits(rule, head + "store_changes()", KERNEL + "fenced.py") == 0
    assert hits(rule, "from other import store_changes\nstore_changes()") == 0
