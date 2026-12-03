"""#726 Phase 1 measurement: LOC buckets, src subpackages, lab/research reachability. Run from repo root."""
import ast, io, json, re, subprocess, sys, tokenize
from collections import defaultdict
from pathlib import Path

ROOT = Path(".")
files = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True).stdout.split()


def counts(text: str):
    lines = text.splitlines()
    phys = len(lines)
    nonblank = sum(1 for line in lines if line.strip())
    code = set()
    doc_lines = set()
    try:
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", [])
                if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                        and isinstance(body[0].value.value, str):
                    doc_lines.update(range(body[0].lineno, body[0].end_lineno + 1))
    except SyntaxError:
        pass
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                            tokenize.DEDENT, tokenize.ENDMARKER):
                continue
            for ln in range(tok.start[0], tok.end[0] + 1):
                if ln not in doc_lines:
                    code.add(ln)
    except (tokenize.TokenError, IndentationError):
        pass
    return phys, nonblank, len(code)


def bucket(f):
    for b in ("src", "tests", "scripts"):
        if f.startswith(b + "/"):
            return b
    return "other"


per_file = {}
agg = defaultdict(lambda: [0, 0, 0, 0])
sub = defaultdict(lambda: [0, 0, 0, 0])
for f in files:
    try:
        text = Path(f).read_text(encoding="utf-8")
    except Exception:
        continue
    c = counts(text)
    per_file[f] = c
    a = agg[bucket(f)]
    a[0] += 1; a[1] += c[0]; a[2] += c[1]; a[3] += c[2]
    if f.startswith("src/menhir/"):
        parts = f.split("/")
        key = parts[2] if len(parts) > 3 else "(top-level)"
        s = sub[key]
        s[0] += 1; s[1] += c[0]; s[2] += c[1]; s[3] += c[2]

# ---- import graph over src/menhir ----
mods = {}
for f in files:
    if f.startswith("src/") and f.endswith(".py"):
        m = f[len("src/"):-3].replace("/", ".")
        if m.endswith(".__init__"):
            m = m[: -len(".__init__")]
        mods[m] = f
modset = set(mods)
STR_MOD = re.compile(r"^menhir(\.[A-Za-z_][A-Za-z0-9_]*)+(:[A-Za-z_][A-Za-z0-9_.]*)?$")
REL_MOD = re.compile(r"^(\.+)([A-Za-z_][A-Za-z0-9_.]*)$")


def resolve(cur, level, name):
    pkg = cur if mods[cur].endswith("__init__.py") else cur.rsplit(".", 1)[0]
    for _ in range(level - 1):
        pkg = pkg.rsplit(".", 1)[0]
    return f"{pkg}.{name}" if name else pkg


def closest(name):
    while name and name not in modset:
        if "." not in name:
            return None
        name = name.rsplit(".", 1)[0]
    return name


edges = defaultdict(set)
dynamic = defaultdict(set)
for m, f in mods.items():
    tree = ast.parse(Path(f).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Import):
            targets = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve(m, node.level, node.module) if node.level else (node.module or "")
            targets = [base] + [f"{base}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and STR_MOD.match(node.value):
            t = closest(node.value.split(":", 1)[0])
            if t:
                dynamic[m].add(t)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and REL_MOD.match(node.value):
            dots, rest = REL_MOD.match(node.value).groups()
            t = closest(resolve(m, len(dots), rest))
            if t:
                dynamic[m].add(t)
        for t in targets:
            r = closest(t)
            if r:
                edges[m].add(r)
    # importing a submodule runs its parent packages' __init__
    parts = m.split(".")
    for i in range(1, len(parts)):
        p = ".".join(parts[:i])
        if p in modset:
            edges[m].add(p)
for m, ds in dynamic.items():
    edges[m] |= ds

roots = ["menhir.main", "menhir.__main__", "menhir"]
MAIN_GUARD = re.compile(r"^if __name__ == ['\"]__main__['\"]", re.M)
roots += [m for m, f in mods.items() if m.endswith(".__main__") or MAIN_GUARD.search(Path(f).read_text(encoding="utf-8"))]
print("roots:", sorted(set(roots)), file=sys.stderr)
seen, stack = set(), [r for r in roots if r in modset]
while stack:
    m = stack.pop()
    if m in seen:
        continue
    seen.add(m)
    stack.extend(edges[m] - seen)

# who imports each lab module (tests/scripts too)
LAB = re.compile(r"(_lab(_|\.py$)|extraction_lab|research_scalar|/recall_lab\.py$)")
lab_files = sorted(f for f in mods.values() if LAB.search(f))
test_script_text = {f: Path(f).read_text(encoding="utf-8") for f in files if bucket(f) in ("tests", "scripts")}
lab_rows = []
for f in lab_files:
    m = [k for k, v in mods.items() if v == f][0]
    leaf = m.rsplit(".", 1)[1]
    importers_src = sorted(k for k, v in edges.items() if m in v and k != m)
    ts = sorted({b for t, txt in test_script_text.items() if re.search(rf"\b{re.escape(leaf)}\b", txt) for b in [bucket(t)]})
    lab_rows.append({"file": f, "physical": per_file[f][0], "code": per_file[f][2],
                     "reachable": m in seen, "src_importers": importers_src[:6], "tests_scripts": ts})

src_total = [sum(per_file[f][i] for f in mods.values()) for i in range(3)]
unreached = sorted(f for m, f in mods.items() if m not in seen)
out = {
    "buckets": {k: v for k, v in agg.items()},
    "src_subpackages": dict(sorted(sub.items(), key=lambda kv: -kv[1][1])),
    "src_modules": len(mods), "reachable_from_main": len(seen),
    "unreached_count": len(unreached),
    "unreached_physical": sum(per_file[f][0] for f in unreached),
    "unreached_code": sum(per_file[f][2] for f in unreached),
    "unreached": [(f, per_file[f][0]) for f in unreached],
    "labs": lab_rows,
    "dynamic_edge_modules": sum(1 for v in dynamic.values() if v),
}
json.dump(out, open(sys.argv[1], "w"), indent=1)
print(json.dumps({k: out[k] for k in ("buckets", "src_modules", "reachable_from_main", "unreached_count",
                                      "unreached_physical", "unreached_code", "dynamic_edge_modules")}, indent=1))
