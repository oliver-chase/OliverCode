"""Launcher command `docs-check`: a thin wrapper over the managed script in core/templates/project/scripts/.

OliverCode runs the same file it ships to fleet repos, so the docs check cannot drift from the managed copy.
"""

from __future__ import annotations

import importlib.util

from lib.local_config import OC_ROOT

TEMPLATE_SCRIPTS = OC_ROOT / "core" / "templates" / "project" / "scripts"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, TEMPLATE_SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def command_docs_check() -> int:
    return load("docs_check").main([str(OC_ROOT)])
