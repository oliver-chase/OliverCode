#!/usr/bin/env python3
"""The layer check of validate.sh: `layer_check.py DIR` reads docs/LAYERS.json and the imports of scripts/lib.

The file lists the layers from lowest to highest, each with its modules, and `baseline`, the upward imports
that exist today as "importer -> imported". A module may import its own layer and any lower one. It fails on
a new upward import (at the top of a file or inside a function), a baseline entry whose import is gone, and a
module in no layer. A repo with no docs/LAYERS.json is not checked.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

LIB = "scripts/lib"  # shortcut: one module folder, upgrade when a repo keeps its modules elsewhere


def imports(path: Path, modules: set[str]) -> set[str]:
    """The modules of the folder that PATH imports, wherever the import sits in the file."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level + (node.module or "")).removeprefix(".")  # `from . import x` and `from .x import y`
            names = [base] + [f"{base}.{alias.name}".lstrip(".") for alias in node.names]
        else:
            continue
        for name in names:
            parts = name.removeprefix("lib.").split(".")
            if parts[0] in modules:
                found.add(parts[0])
    return found - {path.stem}


def check(dir_: str) -> int:
    root = Path(dir_)
    layers_file = root / "docs" / "LAYERS.json"
    if not layers_file.is_file():
        return 0
    print("=== validate: checking layers ===")
    spec = json.loads(layers_file.read_text(encoding="utf-8"))
    rank = {module: i for i, modules in enumerate(spec["layers"].values()) for module in modules}
    names = list(spec["layers"])
    files = {p.stem: p for p in sorted((root / LIB).glob("*.py")) if p.stem != "__init__"}
    problems = [f"{LIB}/{m}.py is in no layer; add it to a layer in docs/LAYERS.json" for m in files if m not in rank]
    upward = {f"{src} -> {dst}"
              for src, path in files.items() if src in rank
              for dst in imports(path, set(files)) if dst in rank and rank[dst] > rank[src]}
    for entry in sorted(upward - set(spec["baseline"])):
        src, dst = entry.split(" -> ")
        problems.append(f"{LIB}/{src}.py ({names[rank[src]]}) imports {LIB}/{dst}.py ({names[rank[dst]]}), a higher layer")
    problems += [f"docs/LAYERS.json lists '{entry}', which is no upward import now; remove it" for entry in sorted(set(spec["baseline"]) - upward)]
    for problem in problems:
        print(f"  [FAIL] {problem}")
    if problems:
        print(f"=== validate: layers FAILED ({len(problems)} issue(s)) ===")
        return 1
    print("=== validate: layers passed ===")
    return 0


if __name__ == "__main__":
    sys.exit(check(sys.argv[1]) if len(sys.argv) == 2 else 2)
