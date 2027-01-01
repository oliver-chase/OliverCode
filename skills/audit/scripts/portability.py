#!/usr/bin/env python3
"""Portability: what stops a repo or a skill from working for someone else, found with no model.

Usage:
    portability.py [repo]            # the repo rows, then the skill rows of each skill in it; exit 1 when any
    portability.py --skills [path]   # the skill rows alone, for a skill folder or any folder that holds skills
    portability.py --staged [repo]   # the skill rows of each skill that holds a path named on standard input, as the index holds it,
                                     # and the needs-olivercode and runs-olivercode rows of the code the commit adds
    portability.py --help            # prints this text
Exit codes: 0 for no blockers, 1 when any blocker is found, 2 when --skills finds no SKILL.md.
Each blocker prints as one `kind  where  detail` row. A repo row that docs/AUDIT-ACCEPTED.md accepts prints and is not counted. The repo scan reads every ref of the repo's history (`git log --all`), so one run covers each branch and tag. The output holds
counts and file paths only: never an address, a secret value or a commit hash. A path with a space prints in double quotes. A home-path row names the account folder.
Kinds:
    secret-file      a tracked credential file (.env, key, token or credentials file)
    home-path        a tracked text file with an absolute home path of a real user
    owner-identity   a file that holds an owner identifier: a full author name, a personal address, an address local part or domain,
                     or the origin owner. One of five or more characters is searched, anywhere in the text; the leak scan
                     uses the same list (the row gives a count, never the text)
    personal-email   `N-addresses`: author or committer addresses in history that are not noreply or example addresses
    history-secret   `N-commits`: commits whose diff changes a secret-shaped value or a private key (an added or a removed one)
    missing          no LICENSE, no README, or a .gitignore that does not ignore .env
A skill is each folder with a SKILL.md at or below the path, links followed. Test files, binaries, `.env`, `.env.local`, files
git ignores and tests, fixtures, node_modules, .venv, __pycache__ and dot folders are not read. A skill row names
`file:line` and ends with the fix. Under a `vendor` folder only home-path and email apply. Skill kinds:
    home-path        a macOS, Linux or Windows home path whose account is no placeholder
    email            an address that is not a noreply, example, test or git@host one
    platform         a macOS command or AppleScript file, with no Mac or macOS named and no darwin test
    setup            an example config, dependency file, plist or job-loading script, and no setup step
    cache-folder     a `cache` or `.cache` folder that holds a file, ignored files included
    outside-read     a path that leaves the skill folder, or another skill's scripts or .env.local
    org-name         a company name its org or brand config holds (company_name, company.name,
                     company.aliases) or the owner's settings list; --staged flags only added lines
    note             no company name is known, so the org-name check had nothing to look for
Code kinds, in script files and files with a shebang, comments and docstrings left out (the whole-repo run prints one row for each
file and kind; --staged refuses a commit that adds more of a need than HEAD holds in the files it changes; an OliverCode checkout
and the files OliverCode manages are skipped):
    needs-olivercode a `lib` import the repo does not track and OliverCode has, or in a file that names OliverCode; `~/.olivercode`;
                     an `OLIVERCODE_` variable. `Accepted: needs-olivercode FILE - reason` keeps one file
    runs-olivercode  a run of the `olivercode` command. `Accepted: runs-olivercode PATH - reason` marks an extension, a PATH that
                     ends in / covers its folder; .githooks/pre-commit.local is always allowed
Both rows are read from HEAD, or from the index when the repo has no commit; a repo recorded as personal counts them too. A file that does not parse prints `not-checked:`.
`metadata:` with `portable: "false"` in a SKILL.md's frontmatter opts that skill out of the skill rows. An `Accepted: <kind>
<file> - <reason>` row in docs/AUDIT-ACCEPTED.md of the repo that holds the skill, the file path from that repo's root,
drops a skill row.
`--staged` is the commit hook's run. It reads accepted rows from HEAD, and its opt-out counts when HEAD holds the line too, when HEAD does
not hold the skill, or when the commit's only change to the skill adds the line.
The first line is `sharing:` with the recorded choice, or the line to add; under `Sharing: personal - reason` only a secret-file, history-secret, needs-olivercode or runs-olivercode row counts. The current-file rows print before the history search, which `history-search: running` announces and the history-secret row follows. A `signals:` line lists personal-account terms in the docs, which help decide whether the repo should be
shared at all. The rows are blockers to judge, never a verdict. Tests: python3 -m unittest test_portability
"""

import ast
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from org_names import NO_NAMES, ORG_FILE, added_lines, company_names
from _fleet import (ACCEPTED, ACCEPTED_FILE, accepted, git, is_test, load_local, quoted, read,
                     scan_root, tracked)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from lib.owner_queue import raw_secret_shapes  # noqa: E402 -- the one home for the vendor and secret-named shapes

SECRET_NAME = re.compile(r"(^|/)(\.env(?!\.[^/]*(example|sample|template)$)(\.[^/]+)?|id_rsa(?![^/]*\.pub$)[^/]*|[^/]*\.(pem|key|p12)|([^/]*[-_.])?(token|credentials)s?([-_.][^/]*)?\.json)$", re.I)
PLACEHOLDER_USERS = {"you", "name", "user", "username", "example", "me", "yourname", "your-name", "runner", "shared", "someone", "nobody", "public", "linuxbrew", "foo", "test", "x"}
# "personal" counts only with its reason after a dash or colon.
VERDICT = re.compile(r"^\W*Sharing:\W*\s*(portable\b|personal(?=[ \t]*[-:\u2013\u2014][ \t]*\S)).*", re.I | re.M)
PERSONAL_BLOCKERS = {"secret-file", "history-secret", "needs-olivercode", "runs-olivercode"}
SAFE_EMAIL = re.compile(r"noreply|no-reply|@example\.|\.invalid$|\.test$|@localhost", re.I)
IMAGE_NAME = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|woff2?|ttf|otf|eot)$", re.I)  # an image or font file name is an asset, not an address
PERSONAL = re.compile(r"Apple (Notes|Photos|Reminders)|iCloud|Obsidian|Instagram|personal vault|\bmy (family|kids|health|finances)\b", re.I)
GENERIC = {"claude", "anthropic", "github", "noreply", "bot", "root", "user", "users", "test", "example"}
QUIET = {"LICENSE", "LICENSE.md", "CHANGELOG.md", "AUTHORS", "COPYING"}

# Skill rules.
OC_ROOT = Path(__file__).resolve().parents[3]
OC_SKILLS = Path(__file__).resolve().parents[2]   # OliverCode's own skills/ folder, whose skills may read $OC/
SKIP_DIRS = {"tests", "fixtures", "node_modules", ".venv", "__pycache__"}
LOCAL_ENV = {".env", ".env.local"}
SKILL_HOME_RES = [re.compile(r"(?<![\w.~}-])/(?:Users|home)/([A-Za-z0-9._-]+)"),
                  re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}([A-Za-z0-9._-]+)")]


def home_users(text):
    """The account names of the home paths in text, minus the placeholders (compared lowercased)."""
    users = (u.rstrip(".") for rx in SKILL_HOME_RES for u in rx.findall(text))
    return [u for u in users if u and u.lower() not in PLACEHOLDER_USERS]
EMAIL =re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PARENT = re.compile(r"(?<![\w.])((?:\.\./)+[\w./-]+)")   # a bare `../` in prose is a mention, not a read
OTHER_SKILL = re.compile(r"(?:\$\{?OC\}?|~|/)[^\s`'\"]*?skills/([\w.-]+)/(?:scripts/|\.env\.local)")
SEP = r"(?:\s+|[\"'],\s*[\"'])"   # between a command and its next word, in a shell line or an argument list
# Commands that only macOS has.
MAC_COMMAND = re.compile(rf"\b(?:osascript|launchctl|pbcopy|pbpaste|mdfind|caffeinate|pmset|open{SEP}-a|defaults{SEP}(?:read|write))\b")
MAC_NAMED = re.compile(r"(?i:\bmac ?os\b|\bOS X\b)|\bMacs?\b")
LOADS_JOB = re.compile(rf"\blaunchctl{SEP}(?:load|bootstrap|submit)\b|\|\s*crontab\b(?!{SEP}-[lr])|\bcrontab{SEP}-(?![\w-])"
                       r"|^\s*crontab\s+[\"']?[\w$./~{}][\w$./~{}-]*[\"']?\s*$", re.M)
SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".applescript"}
DEPENDENCY_FILES = {"requirements.txt", "Brewfile", "package.json"}
EXAMPLE = r"\.(?:example|sample|template)"
CONFIG_SUFFIX = r"\.(?:json|ya?ml|toml|ini|cfg|conf|env|plist|properties)"
EXAMPLE_CONFIG = re.compile(rf"(?:^\..*|{CONFIG_SUFFIX}|config|settings|^env){EXAMPLE}$|{EXAMPLE}{CONFIG_SUFFIX}$", re.I)
OPTED_OUT = re.compile(r"^metadata:[ \t]*\n(?:[ \t]+.*\n|\n)*?[ \t]+portable:[ \t]*([\"'])false\1", re.M)
OPT_LINE = re.compile(r"metadata:|[ \t]+portable:[ \t]*([\"']?)(?:true|false)\1")   # the lines an opt-out edit may touch


def verdict(repo):
    """(`portable` or `personal`, the recorded line) from docs/SHARING.md or README.md, or None."""
    for name in ("docs/SHARING.md", "README.md"):
        f = Path(repo) / name
        if f.exists():
            m = VERDICT.search(f.read_text(encoding="utf-8"))
            if m:
                return m.group(1).lower(), m.group(0).strip()
    return None


def secret_pattern():
    """The history-secret regex, built from core/hooks/secret-patterns.sh's own shapes (the one home for every
    vendor and secret-named shape), so a bare GitHub, AWS, Slack, Google or Stripe token in history is caught
    the same as one named key, secret, token or password."""
    # POSIX extended regex, which git -E uses, has no non-capturing group.
    return "|".join(f"({s})" for s in raw_secret_shapes())


def identities(repo):
    """{(name, address): commits} over every author and committer in all history."""
    seen = {}
    for line in git(repo, "log", "--all", "--format=%an%x09%ae%n%cn%x09%ce").splitlines():
        if "\t" in line:
            key = tuple(line.split("\t", 1))
            seen[key] = seen.get(key, 0) + 1
    return seen


def identifiers(repo):
    """(the owner identifiers to search, how many could not be searched), the one rule portability and the leak scan share.
    Each author and committer contributes a full name, a personal address, its local part and its domain; the origin remote
    contributes its owner. An identifier under five characters, inside the repo folder name or generic is not searched
    and is counted."""
    found = set()
    for name, mail in identities(repo):
        mail = mail.lower()
        if "[bot]" in name.lower() or mail.endswith("@anthropic.com"):
            continue
        local, _, domain = mail.partition("@")
        found.update([name.lower(), local.split("+")[-1] if "noreply.github.com" in domain else local])
        if not SAFE_EMAIL.search(mail):
            found.update([mail, domain])
    origin = git(repo, "remote", "get-url", "origin").strip()
    match = re.search(r"[:/]([^/:]+)/[^/]+?(?:\.git)?$", origin) if re.match(r"[a-z][a-z0-9+.-]*://|[^/\s]+@[^/\s]+:", origin) else None  # a local path names a folder, not an owner
    if match:
        found.add(match.group(1).lower())
    product = {Path(repo).resolve().name.lower(), "olivercode"}
    found = {i for i in found if re.search(r"[a-z]", i) and i not in GENERIC}
    ok = {i for i in found if len(i) >= 5 and not any(i in q or i.startswith(q + " ") for q in product)}
    return sorted(ok), len(found - ok)


def scan(repo, early=None, unchecked=None):
    """(rows, signals). `early` gets the current-file rows before the slow history search starts; `unchecked` collects the files that are not code."""
    files = tracked(repo)
    rows, texts = [], {f: read(repo, f) for f in files}
    for f in files:
        if SECRET_NAME.search(f):
            rows.append(("secret-file", f, "credential file is tracked"))
    for f, t in texts.items():
        users = set(home_users(t))
        if users:
            rows.append(("home-path", f, "names " + ", ".join(sorted(users))))
    people = identities(repo)
    personal = {a for (_, a) in people if a and not SAFE_EMAIL.search(a)}
    if personal:
        entries = sum(n for (_, a), n in people.items() if a in personal)
        rows.append(("personal-email", f"{len(personal)}-addresses", f"{entries} author or committer entries; use a noreply address"))
    needles = identifiers(repo)[0]
    for f, t in texts.items():
        if Path(f).name in QUIET:
            continue
        lowered = t.lower()
        hits = sum(1 for needle in needles if needle in lowered)
        if hits:
            rows.append(("owner-identity", f, f"holds {hits} owner identifier"))
    need_rows, not_code = repo_needs(repo)
    rows += need_rows
    if unchecked is not None:
        unchecked += not_code
    names = {Path(f).name for f in files}
    if not any(n.startswith(("LICENSE", "COPYING")) for n in names):
        rows.append(("missing", "LICENSE", "no license"))
    if not any(n.lower().startswith("readme") for n in names):
        rows.append(("missing", "README", "no README"))
    if not re.search(r"^/?\.env\*?/?\s*$", texts.get(".gitignore", ""), re.M):
        rows.append(("missing", ".gitignore", "does not ignore .env"))
    signals = collections.Counter(m.group(0).lower() for f, t in texts.items() if f.endswith(".md") for m in PERSONAL.finditer(t))
    if early:
        early(rows)
    shas = git(repo, "log", "--all", "-E", "-i", "-G", secret_pattern(), "--format=%h").split()
    if shas:
        where = f"{len(shas)}-commits"
        kept = ("history-secret", where) in accepted(repo)
        detail = f"accepted in {ACCEPTED_FILE}" if kept else "a diff changes a secret-shaped value; revoke it first, then decide on a history rewrite"
        rows.append(("history-secret", where, detail))
    return rows, signals


def repo_root(folder):
    """The git repo that holds `folder`, links resolved, or None."""
    real = Path(folder).resolve()
    return next((d for d in (real, *real.parents) if (d / ".git").exists()), None)


def ignored(folder, memo):
    """The paths git ignores in the repo that holds `folder`. `memo` keeps one listing per repo."""
    root = repo_root(folder)
    if root not in memo:
        listed = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory") if root else ""
        memo[root] = {os.path.join(root, p.rstrip("/")) for p in listed.split("\0") if p}
    return memo[root]


def walk(top, memo=None):
    """(folder, subfolder names, file names) from `top` down, links followed and each real folder once. With a `memo`,
    what git ignores is left out. SKIP_DIRS and dot folders are listed and not entered; the caller may clear the list."""
    seen = set()
    for folder, dirs, files in os.walk(top, followlinks=True):
        real = os.path.realpath(folder)
        if real in seen:
            dirs.clear()
            continue
        seen.add(real)
        if memo is not None:
            skip = ignored(real, memo)
            dirs[:], files = ([n for n in names if os.path.join(real, n) not in skip] for names in (dirs, files))
        dirs.sort()
        yield Path(folder), dirs, sorted(files)
        dirs[:] = [n for n in dirs if n not in SKIP_DIRS and not n.startswith(".")]


def own(skill, memo=None):
    """`walk` over one skill's folders, a skill nested inside it left out."""
    for folder, dirs, files in walk(skill, memo):
        if folder != skill and "SKILL.md" in files:
            dirs.clear()
        else:
            yield folder, dirs, files


def text_of(path):
    """A file's text, or None for a binary or unreadable file."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return None if b"\0" in data else data.decode("utf-8", errors="replace")


def has_setup_section(text):
    """Whether a markdown heading that contains "setup" has text under it."""
    level, fenced = 0, False
    for line in text.splitlines():
        fenced ^= line.lstrip().startswith("```")
        heading = None if fenced else re.match(r"(#{1,6})\s+(.*)", line)
        if heading:
            depth = len(heading[1])
            level = 0 if depth <= level else level
            if not level and "setup" in heading[2].lower():
                level = depth
        elif level and line.strip():
            return True
    return False


def needs_setup(rel, text):
    """Whether this file means a fresh copy of the skill needs a setup step."""
    path = Path(rel)
    if path.name == "package.json":
        try:
            return bool(json.loads(text or "").get("dependencies"))
        except (ValueError, AttributeError):
            return False
    if path.name in DEPENDENCY_FILES or path.suffix == ".plist" or EXAMPLE_CONFIG.search(path.name):
        return True
    script = path.suffix in SCRIPT_SUFFIXES or (text or "").startswith("#!")
    return bool(script and LOADS_JOB.search(text or ""))


def setup_finding(texts):
    """The fix when the skill needs a setup step and has none, else None."""
    skill_md = texts.get("SKILL.md") or ""
    needs = [rel for rel, t in texts.items() if "vendor" not in rel.split("/")[:-1] and needs_setup(rel, t)]
    if not needs or has_setup_section(skill_md) or any(
            rel.split("/")[0] in ("modes", "references") and "setup" in Path(rel).name.lower() and (t or "").strip()
            for rel, t in texts.items()):
        return None
    names = ", ".join(needs)
    if all(Path(rel).name in DEPENDENCY_FILES for rel in needs):
        if all(Path(rel).name in skill_md for rel in needs):
            return None
        return f"no setup step for {names}; add this line to SKILL.md: `Before the first run, install from {names}.`"
    return f"no setup step for {names}; add a `## Setup` heading to SKILL.md with the steps for each under it"


def _check_text_file(rel, text, skill, skill_md, skill_root, inside_oc, org_names):
    """Line-by-line findings for one text file."""
    out = {}
    if text is None:
        return out
    vendored = "vendor" in rel.split("/")[:-1]
    mac_ok = (vendored or MAC_NAMED.search(skill_md) or MAC_NAMED.search(text) or
              "darwin" in text.lower())
    mac_fix = "add this line to SKILL.md: `Needs macOS.`"
    if rel.endswith(".applescript") and not mac_ok:
        out["platform", rel, 1, f"AppleScript runs on macOS only; {mac_fix}"] = None
    for n, line in enumerate(text.splitlines(), 1):
        for user in home_users(line):
            out["home-path", rel, n, f"names {user}; write the path from `~` or `$HOME`"] = None
        for address in EMAIL.findall(line):
            if (address.rsplit(".", 1)[1].isalpha() and not address.startswith("git@") and
                    not SAFE_EMAIL.search(address) and not IMAGE_NAME.search(address)):
                msg = "personal address; use an example.com one, or ask in chat"
                out["email", rel, n, msg] = None
        if (not is_test(rel) and not EXAMPLE_CONFIG.search(rel) and
                not ORG_FILE.search(Path(rel).name) and org_names):
            for name in org_names:
                if name in line:
                    msg = f"organization name `{name}`; ask in chat for it"
                    out["org-name", rel, n, msg] = None
        if vendored:
            continue
        for command in [] if mac_ok else MAC_COMMAND.findall(line):
            out["platform", rel, n, f"`{command}` runs on macOS only; {mac_fix}"] = None
        for token in PARENT.findall(line):
            target = os.path.normpath(os.path.join((skill / rel).resolve().parent, token))
            if target != skill_root and not target.startswith(skill_root + os.sep):
                msg = f"`{token}` leaves the skill folder; copy it in"
                out["outside-read", rel, n, msg] = None
        for other in [] if inside_oc else OTHER_SKILL.findall(line):
            if other not in (skill.name, skill.resolve().name):
                msg = f"reads `{other}` skill files; copy what is needed"
                out["outside-read", rel, n, msg] = None
    return out


def skill_findings(skill, memo=None, home=None):
    """[(kind, path in the skill, line or None, fix)] of every skill rule on one skill folder, whether or not the skill
    opted out or a row is accepted. `home` is the folder the skill sits in when `skill` is a copy of it."""
    skill, memo = Path(skill), {} if memo is None else memo
    texts = {}
    for folder, _, files in own(skill, memo):
        for name in files:
            rel = (folder / name).relative_to(skill).as_posix()
            if name not in LOCAL_ENV and not is_test(rel) and (folder / name).is_file():
                texts[rel] = text_of(folder / name)
    skill_md = texts.get("SKILL.md") or ""
    inside_oc = Path(home or skill).resolve().is_relative_to(OC_SKILLS.resolve())
    skill_root = os.path.normpath(skill.resolve())
    org_names = company_names(texts) | set(load_local().get("organizationNames", []))
    out = {}
    for rel, text in texts.items():
        out.update(_check_text_file(rel, text, skill, skill_md, skill_root, inside_oc, org_names))
    if not org_names:
        out["note", "SKILL.md", None, NO_NAMES] = None
    fix = setup_finding(texts)
    if fix:
        out["setup", "SKILL.md", 1, fix] = None
    for folder, dirs, _ in own(skill):
        for name in dirs:
            rel = (folder / name).relative_to(skill)
            if name in ("cache", ".cache") and "vendor" not in rel.parts and any(f for _, _, f in os.walk(folder / name)):
                out["cache-folder", rel.as_posix(), None, "delete the folder, and have the skill cache outside its own folder"] = None
    return list(out)


def opted_out(skill_md):
    """Whether a SKILL.md's frontmatter holds the opt-out line."""
    front = re.match(r"---\n(.*?\n)---", skill_md.replace("\r\n", "\n"), re.S)
    return bool(front and OPTED_OUT.search(front[1]))


def skill_scan(target):
    """(rows, opted-out skills, skills found) for each skill at or below `target`. A path prints from the repo root when
    the skill sits in the target's repo, else from the target."""
    target, memo, rows, opted, found = Path(target), {}, [], [], 0
    home = repo_root(target)
    for skill in [folder for folder, _, files in walk(target, memo) if "SKILL.md" in files]:
        found += 1
        root = repo_root(skill)
        shown = lambda rel: ((skill.resolve() / rel).relative_to(root) if root and root == home
                             else (skill / rel).relative_to(target)).as_posix()
        if opted_out(text_of(skill / "SKILL.md") or ""):
            opted.append(shown("SKILL.md"))
            continue
        kept = accepted(root) if root else set()
        for kind, rel, line, fix in skill_findings(skill, memo):
            if root and (kind, (skill.resolve() / rel).relative_to(root).as_posix()) in kept:
                continue
            rows.append((kind, f"{shown(rel)}:{line}" if line else shown(rel), fix))
    return rows, opted, found


def staged_scan(repo, paths):
    """(rows, opted-out skills) per skill holding one of `paths`, in the index."""
    held = set(git(repo, "ls-files", "-z").split("\0")) - {""}
    added = added_lines(repo)
    # The folder of the nearest SKILL.md above a path, "." for the repo's root, or None.
    skill_of = lambda path: next((p for p in PurePosixPath(path).parents if (p / "SKILL.md").as_posix() in held), None)
    skills = {skill_of(p) for p in paths if p} - {None}
    changed = [c for c in git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z").split("\0") if c]
    kept = {(k, w.strip('"')) for k, w in ACCEPTED.findall(git(repo, "show", f"HEAD:{ACCEPTED_FILE}"))}
    rows, opted = [], []
    for folder in sorted(skills):
        if any(part in SKIP_DIRS or part.startswith(".") for part in folder.parts):
            continue
        skill_md = (folder / "SKILL.md").as_posix()
        new = git(repo, "show", f":{skill_md}")
        if opted_out(new):
            in_head = git(repo, "ls-tree", "--name-only", "HEAD", "--", skill_md)
            old = git(repo, "show", f"HEAD:{skill_md}") if in_head else ""
            rest = lambda text: [line for line in text.splitlines() if not OPT_LINE.fullmatch(line.rstrip())]
            if (not in_head or opted_out(old)
                    or [c for c in changed if skill_of(c) == folder] == [skill_md] and rest(old) == rest(new)):
                opted.append(skill_md)
                continue
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / repo.name   # a skill at the repo's root keeps its folder name
            files = "".join(f"{f}\0" for f in held if PurePosixPath(f).is_relative_to(folder))
            subprocess.run(["git", "-C", str(repo), "checkout-index", f"--prefix={copy}/", "-z", "--stdin"],
                           input=files, text=True, check=True, capture_output=True)
            for link in [f for f in copy.rglob("*") if f.is_symlink()]:   # one that leaves the copy would read the disk
                if not Path(os.path.realpath(link)).is_relative_to(os.path.realpath(copy)):
                    link.unlink()
            for kind, rel, line, fix in skill_findings(copy / folder, home=repo / folder):
                where = (folder / rel).as_posix()
                if (kind, where) not in kept and (kind != "org-name" or line in added[where]):
                    rows.append((kind, f"{where}:{line}" if line else where, fix))
    return rows, opted


NEEDS = "needs-olivercode"
RUNS = "runs-olivercode"
RUN_CALLS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen", "getoutput", "getstatusoutput"}
PRIVATE = re.compile(r"(?:~|\$\{?HOME\}?)/\.olivercode|\bOLIVERCODE_[A-Z0-9_]+")
SHELL_RUN = re.compile(r"(?:^|[;&|(`]|\$\(|\b(?:then|do|else|if|exec))\s*olivercode\b")
LOCAL_HOOK = ".githooks/pre-commit.local"
FIX = {NEEDS: "needs OliverCode ({}). Product code keeps its own copy of what it needs; an extension of OliverCode uses the places "
              "docs/REFERENCE.md lists under Your own changes, or runs an `olivercode` command. One file the owner keeps gets "
              "`Accepted: needs-olivercode FILE - reason` in docs/AUDIT-ACCEPTED.md",
       RUNS: "runs the `olivercode` command; product code works without it. An extension of OliverCode marks its folder with "
             "`Accepted: runs-olivercode PATH/ - reason` in docs/AUDIT-ACCEPTED.md; commit that row by itself first, then the call"}


def python_needs(text, mine, oc_lib):
    """[(line, kind, key)] a Python file needs, or None when it does not parse. Docstrings are blanked first."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    nodes = list(ast.walk(tree))
    for node in nodes:
        doc = node.body[0].value if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body and isinstance(node.body[0], ast.Expr) else None
        if isinstance(doc, ast.Constant) and isinstance(doc.value, str):
            doc.value = ""
    named = "olivercode" in ast.unparse(tree).lower()
    lines, out = text.splitlines(), []
    for node in nodes:
        modules = []
        if isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == "lib":
            modules = [node.module.split(".")[1]] if "." in node.module else [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            modules = [a.name.split(".")[1] for a in node.names if a.name.startswith("lib.")]
        out += [(node.lineno, NEEDS, f"lib.{m}") for m in modules if m not in mine and m != "*" and (m in oc_lib or named)]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            hit = PRIVATE.search(node.value)
            if hit or (re.search(r"(?:^|/)\.olivercode\b", node.value) and re.search(r"home|expanduser", lines[node.lineno - 1], re.I)):
                out.append((node.lineno, NEEDS, hit.group(0) if hit else "~/.olivercode"))
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            arg = node.args[0] if node.args else None
            while isinstance(arg, ast.BinOp):
                arg = arg.left
            arg = arg.elts[0] if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts else arg
            first = (arg.value.split() or [""])[0] if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ""
            if name in RUN_CALLS and PurePosixPath(first).name == "olivercode":
                out.append((node.lineno, RUNS, "olivercode"))
    return out


def needs_olivercode(rel, text, mine, oc_lib):
    """[(line, kind, key)] of what a script needs from OliverCode, None when it is no script or does not parse. `mine` holds the
    lib modules the repo tracks and `oc_lib` the ones OliverCode has."""
    first = text.split("\n", 1)[0]
    if Path(rel).suffix not in SCRIPT_SUFFIXES and not first.startswith("#!"):
        return []
    if Path(rel).suffix == ".py" or (first.startswith("#!") and "python" in first):
        return python_needs(text, mine, oc_lib)
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"(?:^|\s)#.*$", "", line)
        if re.match(r"\s*(?:echo|printf|//)", line):
            continue
        hit = PRIVATE.search(line)
        if hit:
            out.append((n, NEEDS, hit.group(0)))
        if SHELL_RUN.search(line):
            out.append((n, RUNS, "olivercode"))
    return out


def managed_paths():
    """The files OliverCode writes into a repo: its hooks, the test runner and the bootstrap manifest's targets."""
    from lib import repo_gates
    manifest = json.loads((OC_ROOT / "shared" / "project-bootstrap-manifest.json").read_text(encoding="utf-8"))
    return {*repo_gates.MANAGED_PATHS, repo_gates.RUNNER, *(f["target"] for f in manifest["templatedFiles"])}


def need_finder(repo):
    """(found, HEAD commit or '', tracked files) of a repo. `found(ref, rel)` is what a file holds that no accepted row covers, None when
    it is not parseable code."""
    head = git(repo, "rev-parse", "-q", "--verify", "HEAD").strip()
    kept = [(k, w.strip('"')) for k, w in ACCEPTED.findall(git(repo, "show", f"HEAD:{ACCEPTED_FILE}" if head else f":{ACCEPTED_FILE}"))]
    held = git(repo, "ls-files", "-z").split("\0")
    mine = {m.group(1) for f in held if (m := re.search(r"(?:^|/)lib/([^/]+?)(?:\.py)?(?:/.*)?$", f))}
    oc_lib = {p.stem for p in (OC_ROOT / "scripts" / "lib").iterdir()}
    managed = managed_paths()

    def found(ref, rel):
        got = needs_olivercode(rel, git(repo, "show", f"{ref}:{rel}"), mine, oc_lib)
        covered = lambda kind: rel in managed or (kind == RUNS and (rel == LOCAL_HOOK or any(
            k == RUNS and (w == rel or w.endswith("/") and rel.startswith(w)) for k, w in kept))) or (kind, rel) in kept
        return None if got is None else [g for g in got if not covered(g[1])]
    return found, head, held


def repo_needs(repo):
    """([(kind, file, detail)], [file that could not be read as code]): one row per file and kind for the need in the whole repo as
    HEAD holds it (the index before a first commit), less what an accepted row, an extension or a managed file covers."""
    repo = Path(repo)
    if (repo / "scripts" / "olivercode").exists():
        return [], []
    found, head, held = need_finder(repo)
    rows, unchecked = [], []
    # shortcut: a file with a suffix that is no script suffix is skipped unread, so a shebang there is missed; read every file if that matters
    for rel in sorted(f for f in held if f and (not Path(f).suffix or Path(f).suffix in SCRIPT_SUFFIXES)):
        got = found("HEAD" if head else "", rel)
        if got is None:
            unchecked.append(rel)
        for kind in (NEEDS, RUNS):
            keys = sorted({k for _, kd, k in got or [] if kd == kind})
            if keys:
                rows.append((kind, rel, FIX[kind].format(", ".join(keys))))
    return rows, unchecked


def staged_needs(repo):
    """([row], [file that could not be read as code]) for each need the commit adds: more of it in the index than in HEAD (and in
    a merge's other parent) over the files the commit changes. An extension, a kept file and a managed file add none."""
    if (repo / "scripts" / "olivercode").exists():
        return [], []
    found, head, _ = need_finder(repo)
    bases = ["HEAD"] * bool(head) + ["MERGE_HEAD"] * bool(git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").strip())
    changed = [c for c in git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z").split("\0") if c]
    now, before, unchecked = {}, collections.Counter(), []
    for rel in changed:
        got = found("", rel)
        if got is None:
            unchecked.append(rel)
        else:
            now[rel] = got
    for ref in bases:
        before |= collections.Counter(g[1:] for rel in changed for g in found(ref, rel) or [])
    total = collections.Counter(g[1:] for got in now.values() for g in got)
    rows = [(kind, f"{rel}:{line}", FIX[kind].format(key)) for rel, got in now.items() for line, kind, key in got
            if total[kind, key] > before[kind, key]]
    return rows, unchecked


def main(argv):
    if "--help" in argv or "-h" in argv:
        print(__doc__.strip())
        return 0
    target, staged = scan_root(argv[1:], Path(".")), "--staged" in argv
    skills_only = staged or "--skills" in argv
    choice = None if skills_only else verdict(target)
    if not skills_only:
        print("sharing: " + (choice[1] if choice else 'none recorded; add "Sharing: portable" or "Sharing: personal - reason" to README.md or docs/SHARING.md'))
    shown, unchecked = 0, []

    def show(batch):
        for kind, where, detail in batch:
            print(f"{kind:15} {quoted(where)}  {detail}")
        sys.stdout.flush()

    def early(current):
        nonlocal shown
        show(current)
        shown = len(current)
        print("history-search: running", flush=True)

    rows, signals = ([], {}) if skills_only else scan(target, early, unchecked)
    if staged:
        root = repo_root(target) or target.resolve()
        skill_rows, opted = staged_scan(root, sys.stdin.read().splitlines())
        need_rows, unchecked = staged_needs(root)
        skill_rows += need_rows
    else:
        skill_rows, opted, found = skill_scan(target)
        if skills_only and not found:
            print(f"portability: no SKILL.md at or below {target}", file=sys.stderr)
            return 2
    show(rows[shown:])
    rows += skill_rows
    show(skill_rows)
    for path in opted:
        print(f"opted-out: {quoted(path)}")
    for path in unchecked:
        print(f"not-checked: {quoted(path)} does not parse as code")
    if not skills_only:
        print("signals: " + (", ".join(f"{k} x{v}" for k, v in sorted(signals.items())) or "none"))
    kept = set() if skills_only else accepted(target)  # skill rows come filtered, and --staged reads HEAD's list
    blockers = [r for r in rows if r[0] != "note" and r[:2] not in kept and (not choice or choice[0] != "personal" or r[0] in PERSONAL_BLOCKERS)]
    print(f"portability: {len(blockers)} blocker(s)")
    return 1 if blockers else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
