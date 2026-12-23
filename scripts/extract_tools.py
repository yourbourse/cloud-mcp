"""Extract MCP tool inventory from server.py: section, name, args, docstring, title, access.

title is the decorator's `title=`; access is what its `annotations=` constant stands for:
"read" (_READ_ONLY), "cloud" (_CLOUD_WRITE) or "file" (_FILE_WRITE). Both are "" for a tool
registered without them.
"""
import ast, json, re, sys

path = sys.argv[1]
src = open(path, encoding="utf-8").read()
lines = src.splitlines()

# --- find section headers: a "# Title" line fenced by "# ====" lines ---
sections = []  # (lineno, title)
for i, ln in enumerate(lines):
    if re.match(r'^#\s*={5,}\s*$', ln):
        # title is the next non-fence comment line
        if i + 1 < len(lines):
            m = re.match(r'^#\s*(.+?)\s*$', lines[i + 1])
            if m and not re.match(r'^={5,}$', m.group(1)):
                title = m.group(1).strip()
                if title and (i + 2 < len(lines) and re.match(r'^#\s*={5,}\s*$', lines[i + 2])):
                    sections.append((i + 1, title))

def section_for(lineno):
    cur = "(uncategorized)"
    for ln_no, title in sections:
        if ln_no <= lineno:
            cur = title
        else:
            break
    return cur

# The annotation constants of server.py -> what the tool can change.
ACCESS = {"_READ_ONLY": "read", "_CLOUD_WRITE": "cloud", "_FILE_WRITE": "file"}

tree = ast.parse(src)
tools = []
for node in ast.walk(tree):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        is_tool = False
        title, access = "", ""
        for dec in node.decorator_list:
            d = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(d, ast.Attribute) and d.attr == "tool":
                is_tool = True
            if isinstance(d, ast.Name) and d.id == "tool":
                is_tool = True
            for kw in dec.keywords if isinstance(dec, ast.Call) else []:
                if kw.arg == "title" and isinstance(kw.value, ast.Constant):
                    title = str(kw.value.value)
                if kw.arg == "annotations" and isinstance(kw.value, ast.Name):
                    access = ACCESS.get(kw.value.id, "")
        if not is_tool:
            continue
        args = []
        a = node.args
        defaults = [None] * (len(a.args) - len(a.defaults)) + [ast.unparse(d) for d in a.defaults]
        for arg, dflt in zip(a.args, defaults):
            ann = f": {ast.unparse(arg.annotation)}" if arg.annotation else ""
            args.append(f"{arg.arg}{ann}" + (f" = {dflt}" if dflt is not None else ""))
        doc = ast.get_docstring(node) or ""
        tools.append({
            "section": section_for(node.lineno),
            "name": node.name,
            "args": args,
            "doc": doc.strip(),
            "title": title,
            "access": access,
        })

tools.sort(key=lambda t: (0,))  # keep source order (ast.walk isn't ordered); re-sort by lineno below
# re-extract in source order
order = {}
for node in ast.walk(tree):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        order[node.name] = node.lineno
tools.sort(key=lambda t: order.get(t["name"], 0))

print(json.dumps({"count": len(tools), "sections": [s[1] for s in sections], "tools": tools}, indent=2))
