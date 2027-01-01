"""Run with Python 3.10+ from repo root. No network or third party dependencies."""
import ast
import re
import subprocess
import textwrap
from pathlib import Path
from urllib.request import Request

AGENT = "show11805-cloud-health/1.0"

def valid(value):
    return isinstance(value, str) and value.strip() and not value.strip().lower().startswith(
        ("python-urllib", "python-requests", "python-httpx"))

def identified_request(*args, **kwargs):
    req = Request(*args, **kwargs)
    if not valid(req.get_header("User-agent")):
        req.add_header("User-Agent", AGENT)
    return req

def scan(source):
    tree = ast.parse(source)
    aliases = {"requests": "requests", "httpx": "httpx"}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                aliases[a.asname or a.name] = (n.module or "") + "." + a.name
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.asname:
                    aliases[a.asname] = a.name

    def name(n):
        if isinstance(n, ast.Name):
            return aliases.get(n.id, n.id)
        if isinstance(n, ast.Attribute):
            return name(n.value) + "." + n.attr
        return ""

    def arg(call, key, idx=999):
        return next((k.value for k in call.keywords if k.arg == key),
                    call.args[idx] if len(call.args) > idx else None)

    def resolve(n, scope, depth=0):
        if isinstance(n, ast.Name) and depth < 8 and n.id in scope:
            return resolve(scope[n.id], scope, depth+1)
        return n

    def tagged(n, scope):
        n = resolve(n, scope)
        if not isinstance(n, ast.Dict):
            return False
        for k, v in zip(n.keys,n.values):
            if k is None and isinstance(v, ast.Dict) and tagged(v,scope):
                return True
            if isinstance(k,ast.Constant) and str(k.value).lower()=="user-agent":
                val = resolve(v,scope)
                return valid(val.value) if isinstance(val,ast.Constant) else isinstance(val,(ast.Name,ast.JoinedStr,ast.Attribute))
        return False

    issues = []
    class Audit(ast.NodeVisitor):
        def __init__(self):
            self.scope = {}
        def visit_FunctionDef(self,n):
            old = self.scope
            self.scope = old.copy()
            for a in n.args.args+n.args.kwonlyargs+n.args.posonlyargs:
                self.scope.pop(a.arg,None)
            self.generic_visit(n)
            self.scope = old
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_Assign(self,n):
            self.generic_visit(n)
            for target in n.targets:
                if isinstance(target,ast.Name):
                    self.scope[target.id] = n.value
        def visit_Call(self,n):
            self.generic_visit(n)
            func = name(n.func)
            if func.split(".")[-1]=="urlopen":
                req = resolve(arg(n,"url",0), self.scope)
                if isinstance(req,ast.Call):
                    if name(req.func).split(".")[-1]=="identified_request":
                        return
                    if name(req.func).split(".")[-1]=="Request" and tagged(arg(req,"headers",2), self.scope):
                        return
            elif isinstance(n.func, ast.Attribute) and n.func.attr in ("get","post","put","patch","delete","request") and "workers.dev" in ast.unparse(n) and "Session" in ast.unparse(resolve(n.func.value,self.scope)):
                if tagged(arg(n,"headers"),self.scope):
                    return
            elif re.fullmatch(r"(requests|httpx)\.(get|post|put|patch|delete|head|request)",func):
                if tagged(arg(n,"headers"), self.scope):
                    return
            else:
                return
            issues.append((n.lineno,func))
    Audit().visit(tree)
    return issues

def snippets(text):
    lines = text.splitlines()
    for i,line in enumerate(lines):
        m = re.match(r"^(\s*)(?:- )?run:\s*(.*)",line)
        if not m:
            continue
        block = m[2]
        if block.startswith(("|",">")):
            end = i+1
            while end<len(lines) and (not lines[end].strip() or len(lines[end])-len(lines[end].lstrip())>len(m[1])):
                end+=1
            block = textwrap.dedent("\n".join(lines[i+1:end]))
        block = re.sub(r"\$\{\{.*?\}\}","INPUT",block)
        if not re.search(r"urlopen|requests\s*\.|httpx\s*\.|urllib|from (?:requests|httpx) import",block):
            continue
        parts = list(re.finditer(r"<<-?\s*['\"]?(\w+)['\"]?\s*\n(.*?)^\1\s*$",block,re.M|re.S))
        if parts:
            for p in parts:
                yield i+2+block[:p.start(2)].count("\n"),textwrap.dedent(p[2])
        else:
            inline = re.search(r"python[3.]*\s+-c\s+(['\"])(.*)\1",block)
            yield i+2, inline[2] if inline else block

def check():
    good = 'urlopen(Request(url, headers={"User-Agent":"sector/1"}))'
    for sample in ["urlopen(url)", "from urllib.request import urlopen as u\nu(url)",
                   "import requests as r\nr.get(url)", good.replace("sector/1","Python-urllib/3"),
                   good.replace("sector/1"," "), "req=Request(url)\nurlopen(req)"]:
        if not scan(sample):
            raise RuntimeError("missing User-Agent went undetected")
    if scan(good) or scan("urlopen(identified_request(url))"):
        raise RuntimeError("tagged request rejected")
    if not any(scan(s) for _,s in snippets("  run: |\n    python - <<'PY'\n    urlopen(url)\n    PY")):
        raise RuntimeError("embedded Python not checked")
    for ua in ["", "Python-urllib/3", "named/1"]:
        req = identified_request("https://example.invalid",headers={"User-Agent":ua})
        if req.get_header("User-agent") != (ua if valid(ua) else AGENT):
            raise RuntimeError("bad service identity")
    failed = False
    files = subprocess.check_output(["git","ls-files","-z","*.py","*.yml","*.yaml"]).decode().split("\0")
    for filename in files:
        path = Path(filename)
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix!=".py" and not filename.startswith((".github/","workflow-templates/")):
            continue
        text = path.read_text(encoding="utf-8-sig")
        if not re.search("urlopen|requests|httpx|urllib",text):
            continue
        for start,code in ([(1,text)] if path.suffix==".py" else snippets(text)):
            try:
                problems = scan(code)
            except SyntaxError as error:
                problems = [(error.lineno or 1,"unparsed Python")]
            for line,problem in problems:
                print(f"::error file={filename},line={start+line-1}::{problem}: verify explicit User-Agent")
                failed = True
    if failed:
        raise SystemExit(1)
    print("HTTP identity checks passed")

if __name__ == "__main__":
    check()
