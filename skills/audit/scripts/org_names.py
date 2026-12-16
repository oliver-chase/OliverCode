"""For portability.py's org-name row: the company names a skill's org or brand config holds,
and the lines a commit adds."""
import collections
import json
import re
from pathlib import Path

from _fleet import git

# shortcut: an org or brand config is JSON only, no YAML or TOML, until a skill ships one of those
ORG_FILE = re.compile(r"(org|brand)[\w.-]*\.json$", re.I)
NO_NAMES = ("org-name check had no names to look for; add company_name to an org config file "
            "or organizationNames to olivercode.local.json")


def company_names(texts):
    """Company names in the org or brand config files: company_name, company.name and aliases."""
    names = set()
    for rel, text in texts.items():
        if not ORG_FILE.search(Path(rel).name):
            continue
        try:
            data = json.loads(text or "")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        company = data.get("company") if isinstance(data.get("company"), dict) else {}
        aliases = company.get("aliases") if isinstance(company.get("aliases"), list) else []
        values = [data.get("company_name"), company.get("name"), *aliases]
        names |= {v.strip() for v in values if isinstance(v, str)} - {""}
    return names


def added_lines(repo):
    """{path: the line numbers the commit adds}, read from the index diff with no context lines."""
    added, path, line_no = collections.defaultdict(set), None, 0
    diff = git(repo, "-c", "core.quotepath=false", "diff", "--cached", "-U0", "--no-renames", "--no-prefix", "--no-color")
    for text in diff.splitlines():
        if text.startswith("+++ "):
            path = text[4:].rstrip("\t")   # git ends a name that holds a space with a tab
        elif text.startswith("@@"):
            line_no = int(re.search(r"\+(\d+)", text)[1])
        elif text.startswith("+") and path:
            added[path].add(line_no)
            line_no += 1
    return added
