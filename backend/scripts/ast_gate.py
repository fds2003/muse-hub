import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

bad = []
for p in [
    *list((ROOT / "app").rglob("*.py")),
    *list((ROOT / "tests").rglob("*.py")),
    *list((ROOT / "scripts").rglob("*.py")),
]:
    tree = ast.parse(p.read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.end_lineno - n.lineno + 1 > 50:
            bad.append((str(p), n.name, n.end_lineno - n.lineno + 1))
print(bad)
sys.exit(1 if bad else 0)
