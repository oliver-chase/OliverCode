"""`olivercode guide` prints the approved copy from the archive, with the commands today's launcher has (#1333)."""

import ast
import contextlib
import importlib
import inspect
import io
import json
import os
import re
import textwrap
import unittest
from unittest import mock
from _support import REPO_ROOT, load_script, quiet, temp_dir

launcher = load_script("scripts/olivercode", "olivercode_launcher_guide")
from lib import cli, cmd_guide, cmd_health, cmd_install, cmd_owner, local_config  # noqa: E402

# The fleet commands #1286 removes. The guide names none of them.
FLEET = ("discover", "policy")
# The headings the approved copy prints, in order.
HEADINGS = ("How work runs", "How the work is split", "Getting started", "How it works", "An example", "Using it well",
            "What to use when", "Commands", "Your projects, your rules")


def _names():
    return [re.match(r"olivercode (\S+)", c).group(1) for c, _ in cli.COMMANDS]


def _called(node):
    """The name a call node calls, such as `load_local` for `local_config.load_local()`, else ""."""
    func = node.func if isinstance(node, ast.Call) else None
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def settings_read(files):
    """{setting: file} for each setting the Python files read: a text or module constant given to `setting()`, and each key
    read from `load_local()`, from `local_config.settings()` or from a name assigned from `load_local()`."""
    found = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assigns = [(t.id, n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)]
        consts = {name: v.value for name, v in assigns if isinstance(v, ast.Constant) and isinstance(v.value, str)}
        held = {name for name, v in assigns if _called(v) == "load_local"}

        def local(node):
            if isinstance(node, ast.Name):
                return node.id in held
            return _called(node) == "load_local" or (_called(node) == "settings" and ast.unparse(node.func) == "local_config.settings")

        for node in ast.walk(tree):
            key = None
            if isinstance(node, ast.Call) and node.args:
                if _called(node) == "setting" or (_called(node) == "get" and isinstance(node.func, ast.Attribute) and local(node.func.value)):
                    key = node.args[0]
            elif isinstance(node, ast.Subscript) and local(node.value):
                key = node.slice
            elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)) and local(node.comparators[0]):
                key = node.left
            value = key.value if isinstance(key, ast.Constant) else consts.get(key.id) if isinstance(key, ast.Name) else None
            if isinstance(value, str):
                found[value] = path.name
    return found


# What a user can ask for that no launcher row or tour line names, each with the reason (#1747). A command with no row has the name "".
UNLISTED = {
    ("conform", ""): "an older release's `update` runs it in the code it just pulled",
    ("version", ""): "only `version cut`, the older spelling of version-cut, is answered",
    ("version-cut", "--commit"): "the nightly job passes it, and a cut commits with or without it",
    ("validated", "snapshot"): "scripts/validate.sh passes it before the gates start",
}
# A message prefix a hook reads that the user never types, each with the reason.
UNTYPED_PREFIXES = {"system-notification:": "the app opens its own notices with it"}
OPTION_RE = re.compile(r"(?<![\w-])--[a-z][a-z-]*")
WORD_NAME_RE = re.compile(r"--[a-z][a-z-]*|[a-z][a-z-]*")
PREFIX_RE = re.compile(r"[a-z][a-z -]*:")


def usage_names(text, commands):
    """{command: names} for each option and subcommand the usage lines in TEXT show. `|` parts the forms of a line, and a part that opens with no
    command belongs to the one before it."""
    found = {}
    for line in text.splitlines():
        command = None
        for part in line.split("|"):
            head = re.match(r"[\s\[(]*(?:.*?Usage:\s*)?(?:olivercode ([a-z][a-z-]*))?\s*(.*)", part)
            rest = head[2]
            if head[1]:
                command = head[1]
            elif command and (other := re.match(r"([a-z][a-z-]*)\s*(.*)", rest)) and other[1] in commands:
                command, rest = other[1], other[2]
            if command:
                sub = re.match(r"\[?([a-z][a-z-]*)(?![\w-])", rest)
                found.setdefault(command, set()).update(OPTION_RE.findall(rest), [sub[1]] if sub else [])
    return found


def usage_texts(path):
    """Each text in the file that is assigned to a name holding `usage`, or that holds `Usage:`."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and "usage" in t.id.lower() for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                yield node.value.value
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "Usage:" in node.value:
            yield node.value


class ParserReader:
    """The options and subcommands a flag parser reads, followed from the argument list through each function it is passed to. The forms read:
    a comparison of an argument, or of what was taken from the list, with a text, a tuple or a list; `"--x" in` the list; the flag sets of
    `cli.flags`; the flag of `cli.take_flag`; and the keys of a dict read with `.get(argument)`."""

    def __init__(self):
        self.found, self.seen = {}, set()

    def function(self, command, func, params):
        if (command, func, params) in self.seen:
            return
        self.seen.add((command, func, params))
        tree = ast.parse(textwrap.dedent(inspect.getsource(func))).body[0]
        self.block(command, tree, func.__globals__, set(params))

    def block(self, command, tree, namespace, lists):
        """Read TREE, in which the names in LISTS hold argument lists."""
        namespace, held, lists, tables = dict(namespace), set(lists), set(lists), {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "lib":
                for alias in node.names:
                    module = importlib.import_module(node.module)
                    value = getattr(module, alias.name, None) or importlib.import_module(f"{node.module}.{alias.name}")
                    namespace[alias.asname or alias.name] = value

        def derived(e):
            if isinstance(e, ast.Name):
                return e.id in held
            if isinstance(e, (ast.Subscript, ast.Starred, ast.NamedExpr)):
                return derived(e.value)
            if isinstance(e, ast.IfExp):
                return derived(e.body) or derived(e.orelse)
            if isinstance(e, (ast.Tuple, ast.List)):
                return any(map(derived, e.elts))
            if isinstance(e, ast.BoolOp):
                return any(map(derived, e.values))
            if isinstance(e, ast.ListComp):
                return derived(e.generators[0].iter)
            if isinstance(e, ast.Call):
                name = _called(e)
                if name in ("pop", "lower", "strip") and isinstance(e.func, ast.Attribute):
                    return derived(e.func.value)
                return name in ("list", "set", "dict", "zip", "flags", "_flags", "take_flag", "_take_flag", "_take_root_flag") and any(map(derived, e.args))
            return False

        def listed(e):
            """Whether E is a list of arguments, which a function it is passed to may parse, and not one argument."""
            if isinstance(e, ast.Name):
                return e.id in lists
            if isinstance(e, ast.Subscript):
                return isinstance(e.slice, ast.Slice) and listed(e.value)
            if isinstance(e, ast.List):
                return any(isinstance(x, ast.Starred) and listed(x.value) for x in e.elts)
            if isinstance(e, ast.ListComp):
                return listed(e.generators[0].iter)
            return isinstance(e, ast.Call) and _called(e) == "list" and any(map(listed, e.args))

        def assign(target, value):
            if isinstance(value, ast.IfExp) and isinstance(value.body, ast.Tuple):
                value = value.body
            if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
                for t, v in zip(target.elts, value.elts):
                    assign(t, v)
            elif isinstance(target, ast.Tuple) and derived(value):
                held.update(t.id for t in target.elts if isinstance(t, ast.Name))
                if _called(value) in ("take_flag", "_take_flag", "_take_root_flag"):
                    lists.add(target.elts[1].id)
            elif isinstance(target, ast.Name):
                if derived(value):
                    held.add(target.id)
                if listed(value):
                    lists.add(target.id)
                if _called(value) == "get" and isinstance(value.func.value, ast.Dict) and value.args and derived(value.args[0]):
                    tables[target.id] = value.func.value

        before = None
        while before != (len(held), len(lists), len(tables)):
            before = (len(held), len(lists), len(tables))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        assign(target, node.value)
                elif isinstance(node, ast.NamedExpr):
                    assign(node.target, node.value)
                elif isinstance(node, ast.comprehension):
                    assign(node.target, node.iter)

        names = self.found.setdefault(command, set())

        def texts(e):
            return [n.value for n in ast.walk(e) if isinstance(n, ast.Constant) and isinstance(n.value, str) and WORD_NAME_RE.fullmatch(n.value)]

        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                left, right = node.left, node.comparators[0]
                if derived(left):
                    names.update(texts(right))
                elif derived(right):
                    names.update(t for t in texts(left) if t.startswith("--"))
            if not isinstance(node, ast.Call):
                continue
            if _called(node) == "get" and isinstance(node.func.value, ast.Dict) and node.args and derived(node.args[0]):
                names.update(t for key in node.func.value.keys for t in texts(key))
            if isinstance(node.func, ast.Name) and node.func.id in tables:
                for value in tables[node.func.id].values:
                    self.call(command, value, node, namespace, listed)
                continue
            called = self.resolve(node.func, namespace)
            if called is cli.flags:  # its flag sets are read here, and its own body names no command's flag
                names.update(t for arg in node.args[1:] for t in texts(arg) if t.startswith("--"))
                continue
            if called is cli.take_flag:
                names.update(texts(node.args[1]))
            self.call(command, node.func, node, namespace, listed)

    @staticmethod
    def resolve(expr, namespace):
        if isinstance(expr, ast.Name):
            return namespace.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            return getattr(namespace.get(expr.value.id), expr.attr, None)
        return None

    def call(self, command, expr, node, namespace, listed):
        func = self.resolve(expr, namespace)
        if not inspect.isfunction(func) or not func.__code__.co_filename.startswith(str(REPO_ROOT / "scripts")):
            return
        order = list(inspect.signature(func).parameters)
        params = [order[i] for i, arg in enumerate(node.args[:len(order)]) if listed(arg)]
        params += [k.arg for k in node.keywords if k.arg and listed(k.value)]
        if params:
            self.function(command, func, tuple(params))


def accepted_names():
    """{command: names} the launcher accepts: what each command's flag parser reads, what each usage line in scripts/ shows and the guide's topics."""
    reader = ParserReader()
    main = ast.parse(textwrap.dedent(inspect.getsource(launcher.main))).body[0]
    for node in main.body:
        if not isinstance(node, ast.If):
            continue
        for test in ast.walk(node.test):
            if isinstance(test, ast.Compare) and ast.unparse(test.left) == "cmd" and isinstance(test.comparators[0], ast.Constant):
                reader.block(test.comparators[0].value, ast.Module(body=[ast.Expr(node.test), *node.body], type_ignores=[]), vars(launcher), {"argv"})
    found = reader.found
    found["guide"] |= set(cmd_guide.TOPICS)
    for path in [REPO_ROOT / "scripts" / "olivercode", *sorted((REPO_ROOT / "scripts" / "lib").glob("*.py"))]:
        for text in usage_texts(path):
            for command, names in usage_names(text, found).items():
                if command in found:
                    found[command] |= names
    return found


def unnamed_options(commands, accepted):
    """(command, name) for each accepted option or subcommand that the usage in the command's rows does not name, and (command, "") with no row."""
    rows = {}
    for row, _ in commands:
        parts = row.split(None, 2)
        rows[parts[1]] = rows.get(parts[1], "") + " " + "".join(parts[2:])
    missing = []
    for command, names in sorted(accepted.items()):
        if command not in rows:
            missing.append((command, ""))
            continue
        missing += [(command, name) for name in sorted(names) if not re.search(rf"(?<![\w-]){name}(?![\w-])", rows.get(command, ""))]
    return missing


def skill_modes(skills):
    """{phrase: where} for each skill section whose heading is one of that skill's quoted trigger phrases."""
    found = {}
    for md in sorted(skills.glob("*/SKILL.md")):
        text = md.read_text(encoding="utf-8")
        phrases = {p.lower() for p in quoted_phrases(text.split("\n---", 1)[0])}
        for heading in re.findall(r"(?m)^##+ +(.+?)\s*$", text):
            if heading.lower() in phrases:
                found[heading.lower()] = f"the section '{heading}' of the {md.parent.name} skill"
    return found


def quoted_phrases(text):
    """The phrases TEXT puts in quotes. An apostrophe inside a word opens and closes none."""
    body = re.sub(r"(?s)^.*?description:\s*[\"'>|-]*", "", text)
    return [a or b for a, b in re.findall(r"(?<!\w)'(.+?)'(?!\w)|\"([^\"]+)\"", body)]


def hook_prefixes(hooks):
    """{prefix: file} for each message prefix a hook reads, in two forms: a pattern given to `re.compile` that is a word and a colon, after an
    optional `^` and `\\s*`, and such a text given to `startswith`, alone, in a tuple or through a module constant."""
    found = {}
    for path in sorted(hooks.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        consts = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            arg = node.args[0]
            if _called(node) == "compile" and isinstance(arg, ast.Constant):
                texts = [re.sub(r"^\^?(?:\\s\*)?", "", str(arg.value))]
            elif _called(node) == "startswith":
                arg = consts.get(arg.id, arg) if isinstance(arg, ast.Name) else arg
                texts = [n.value for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            else:
                continue
            found.update({text: path.name for text in texts if PREFIX_RE.fullmatch(text)})
    return found


def unlisted_features(commands, accepted, skills, hooks, mode_lines):
    """One line for each option, subcommand, skill mode and hook prefix a user has no way to learn of, naming what to add."""
    out = [f"olivercode {command}: add {name or 'a row'} to cli.COMMANDS" for command, name in unnamed_options(commands, accepted)
           if (command, name) not in UNLISTED]
    out += [f"{phrase}: add a line to cmd_guide.MODE_LINES for {where}" for phrase, where in skill_modes(skills).items() if phrase not in mode_lines]
    out += [f"{prefix}: add a line to cmd_guide.MODE_LINES for the prefix {name} reads" for prefix, name in hook_prefixes(hooks).items()
            if prefix not in mode_lines and prefix not in UNTYPED_PREFIXES]
    return out


class LocalFile(unittest.TestCase):
    def save(self, values):
        """Point the local config at a scratch file that holds VALUES, and return its path."""
        path = temp_dir(self) / "olivercode.local.json"
        path.write_text(json.dumps(values))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))
        return path


class TestTour(LocalFile):
    def _tour(self):
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")
        self.assertEqual(0, code)
        return text.splitlines()

    def test_it_lists_every_command_skill_job_gate_guard_and_setting_with_one_line_each(self):
        lines = self._tour()
        guards = [p.stem for p in (REPO_ROOT / "scripts" / "hooks").glob("*guard.py")] + ["main_checkout_guard"]
        skills = [p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md")]
        gates = [name for name, _ in cmd_guide.gate_rows(REPO_ROOT)]
        for want in ("Secrets", "Story reference", "History rewrite"):  # one from each table in docs/GATES.md
            self.assertIn(want, gates)
        self.assertNotIn("Gate", gates)
        for name in [*_names(), *skills, *cmd_guide.JOBS, *gates, *guards]:
            self.assertTrue(any(re.match(rf"  {re.escape(name)}: \S", line) for line in lines), name)
        for key in local_config.DEFAULTS:
            self.assertTrue(any(re.match(rf"  {key} \((saved|default)\): \S", line) for line in lines), key)

    def test_each_setting_reads_saved_or_default_and_no_value_is_printed(self):
        self.save({"allowedAuthors": ["sentinel-login"], "privateRepos": {"sentinel-repo": "/sentinel/path"},
                   "timeZone": "Sentinel/Zone", "maxBuilders": None, "autoStartNextChat": True, "closeHandedOffChats": True})
        lines = self._tour()
        for key in local_config.DEFAULTS:
            state = "saved" if key in ("allowedAuthors", "privateRepos", "timeZone", "maxBuilders") else "default"
            self.assertTrue(any(line.startswith(f"  {key} ({state}): ") for line in lines), key)
        self.assertNotRegex("\n".join(lines), "(?i)sentinel")
        for retired in ("autoStartNextChat", "closeHandedOffChats"):  # an old saved value is neither listed nor read
            self.assertNotIn(retired, "\n".join(lines))

    def test_the_command_that_turns_each_job_on_schedules_it(self):
        commands = re.findall(r"`olivercode ([^`]+ --schedule)` turns it on", "\n".join(self._tour()))
        self.assertEqual(len(cmd_guide.JOBS), len(commands))
        for command in commands:
            with mock.patch("lib.launchd.schedule", return_value=0) as scheduled, mock.patch("sys.argv", ["olivercode", *command.split()]):
                code, text = quiet(launcher.main)
            self.assertEqual(0, code, f"{command}: {text}")
            self.assertTrue(scheduled.call_args.args[0], command)


class TestNothingIsMissed(unittest.TestCase):
    def test_every_setting_the_code_reads_has_a_line(self):
        files = [p for root in ("scripts", "skills") for p in (REPO_ROOT / root).rglob("*.py") if not p.name.startswith("test_")]
        read = settings_read(files)
        for known in ("engineBranch", "repoRoot", "watchRoots", "auditMode", "schedules"):
            self.assertIn(known, read)
        missing = sorted((set(read) | set(local_config.DEFAULTS)) - set(cmd_guide.SETTING_LINES))
        self.assertEqual([], missing, f"add a line to cmd_guide.SETTING_LINES for: {', '.join(missing)}")
        # the tour walks DEFAULTS, so a setting with a line and no default would not show
        self.assertEqual([], sorted(set(cmd_guide.SETTING_LINES) - set(local_config.DEFAULTS)))

    def test_the_scan_names_a_setting_in_each_form_the_code_reads_one(self):
        source = temp_dir(self) / "reader.py"
        source.write_text('KEY = "byConstant"\nsetting(KEY)\nlocal_config.setting("bySetting")\nload_local().get("byGet")\n'
                          'local = load_local()\nlocal["byIndex"]\n"byMember" in local\nlocal_config.settings()["bySettings"]\n'
                          'other.get("notASetting")\n')
        self.assertEqual({"byConstant", "bySetting", "byGet", "byIndex", "byMember", "bySettings"}, set(settings_read([source])))


class TestEveryFeatureCanBeLearned(LocalFile):
    SKILLS, HOOKS = REPO_ROOT / "skills", REPO_ROOT / "scripts" / "hooks"

    def test_every_option_subcommand_mode_and_prefix_is_listed(self):
        missing = unlisted_features(cli.COMMANDS, accepted_names(), self.SKILLS, self.HOOKS, cmd_guide.MODE_LINES)
        self.assertEqual([], missing, "\n".join(missing))

    def test_the_check_reads_each_part_it_checks_and_no_exemption_is_stale(self):
        accepted = accepted_names()
        for command, names in (("status", "digest usage --days --hours --root"), ("dispatch", "--plan --from --dry-run"),
                               ("install", "--show-allow"), ("owner", "add done --answer --session --tab --after --check --decision"),
                               ("backlog-setup", "--apply --commit --story"), ("board", "fit --title --config"),
                               ("drain", "--stop --hours --parallel --goal"), ("wip", "save --session --to"), ("discover", "--root"),
                               ("handoff", "write check"), ("guide", "tour skills design")):
            self.assertEqual(set(), set(names.split()) - accepted[command], command)
        self.assertIn("heads down", skill_modes(self.SKILLS))
        self.assertIn("ask:", hook_prefixes(self.HOOKS))
        self.assertEqual(set(), set(UNLISTED) - set(unnamed_options(cli.COMMANDS, accepted)))
        self.assertEqual(set(), set(UNTYPED_PREFIXES) - set(hook_prefixes(self.HOOKS)))

    def test_it_reports_an_option_taken_out_a_skill_mode_and_a_hook_prefix_with_no_line(self):
        commands = [(row.replace(" [--show-allow]", ""), desc) for row, desc in cli.COMMANDS]
        folder = temp_dir(self)
        (folder / "skills" / "sample").mkdir(parents=True)
        (folder / "skills" / "sample" / "SKILL.md").write_text("---\nname: sample\ndescription: Trigger on 'quiet mode'.\n---\n## Quiet mode\n")
        (folder / "hooks").mkdir()
        (folder / "hooks" / "reader.py").write_text('SKIPS = ("later:",)\nprompt.startswith(SKIPS)\nre.compile(r"\\s*now:")\n')
        found = unlisted_features(commands, accepted_names(), folder / "skills", folder / "hooks", cmd_guide.MODE_LINES)
        self.assertEqual(["olivercode install", "quiet mode", "later", "now"], [line.split(":")[0] for line in found])
        self.assertIn("--show-allow", found[0])

    def test_the_tour_shows_each_usage_each_skills_phrases_and_each_mode(self):
        text = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")[1]
        lines = text.splitlines()
        for row, _ in cli.COMMANDS:
            if len(row.split()) > 2:
                self.assertIn(f"      {row}", lines)
        for md in self.SKILLS.glob("*/SKILL.md"):
            line = next(l for l in lines if l.startswith(f"  {md.parent.name}: "))
            phrases = quoted_phrases(md.read_text(encoding="utf-8").split("\n---", 1)[0])
            self.assertTrue(phrases, md.parent.name)
            for phrase in phrases:
                self.assertIn(phrase, line)
        for mode in ("heads down", "audit and fix", "ask:", "stop", "do this first", "drop that"):
            rows = [l for l in lines if l.startswith(f"  {mode.rstrip(':')}: ")]
            self.assertEqual(1, len(rows), mode)
            self.assertIn(mode, rows[0].split(": ", 1)[1])


class TestAdoptionTour(unittest.TestCase):
    def test_the_skill_shows_the_tour_in_groups_and_changes_a_setting_only_after_a_yes_for_it(self):
        skill = (REPO_ROOT / "skills" / "olivercode-adoption" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("run `olivercode guide tour` and show it one group at a time", skill)
        self.assertIn("change a setting only after the user's yes for that setting", skill)


class TestLeftOff(LocalFile):
    def _health(self, values):
        path = self.save(values)
        before = path.read_text()
        still = ("_check_remotes_resolve", "_check_long_claude", "_check_pressure", "_check_temp_folder")  # the network, and readings that change between two runs
        with mock.patch.multiple(cmd_health, **{name: mock.Mock(return_value=(0, 0, 0)) for name in still}):
            code, text = quiet(cmd_health.command_health)
        self.assertEqual(before, path.read_text())
        return code, text.splitlines()

    def test_health_adds_one_information_line_and_changes_nothing_else(self):
        queue = cmd_owner.items()
        saved_code, saved = self._health({"allowedAuthors": [], "auditMode": "gated"})
        code, lines = self._health({})
        added = [line for line in lines if "olivercode guide tour" in line]
        self.assertEqual(1, len(added))
        self.assertTrue(added[0].startswith("  [INFO] "))
        for key in ("allowedAuthors", "auditMode"):
            self.assertIn(f"{key} ({cmd_guide.SETTING_LINES[key]})", added[0])
        self.assertFalse([line for line in saved if "olivercode guide tour" in line])
        counted = lambda out: [line for line in out if re.search(r"\[(WARN|FAIL)\]|HEALTHY", line)]
        self.assertEqual((saved_code, counted(saved)), (code, counted(lines)))
        self.assertEqual(queue, cmd_owner.items())

    def test_the_line_names_only_the_setting_never_saved(self):
        self.save({"auditMode": "full"})
        line = cmd_health.left_off_line()
        self.assertIn("allowedAuthors", line)
        self.assertNotIn("auditMode", line)


class TestGuide(LocalFile):
    def _guide(self):
        return quiet(cmd_guide.command_guide, REPO_ROOT)

    def test_prints_every_command_and_every_skill_with_its_phrases(self):
        code, text = self._guide()
        self.assertEqual(code, 0)
        for name in set(_names()) - set(FLEET):
            self.assertIn(name, text)
        _, skills = quiet(cmd_guide.command_guide, REPO_ROOT, "skills")
        rows = cmd_guide.skill_triggers(REPO_ROOT)
        self.assertGreaterEqual(len(rows), 6)
        for name, phrases in rows:
            self.assertIn(name, skills)
            self.assertTrue(phrases)
            self.assertIn(phrases, skills)
            self.assertRegex(phrases, r"(?i)\b(trigger|use when)", name)

    def test_the_guide_prints_every_how_work_runs_sentence_and_habit(self):
        _, text = self._guide()
        for line in [*cmd_guide.HOW_WORK_RUNS, *cmd_guide.USING_IT_WELL]:
            self.assertIn(line, text)
        root = temp_dir(self)
        for name in ("adopted", "unadopted"):
            (root / name / ".git").mkdir(parents=True)
        (root / "adopted" / "QUALITY_BASELINE.md").write_text("")
        for listed in ({}, {"adopted": str(root / "adopted")}):
            with self.subTest(privateRepos=listed):
                self.save({"repoRoot": str(root), "privateRepos": listed})
                self.assertIn("\n  1 project connected.\n", self._guide()[1])

    def test_the_launcher_runs_guide_and_rejects_extra_arguments(self):
        import sys
        from unittest import mock
        with mock.patch.object(sys, "argv", ["olivercode", "guide"]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launcher.main(), 0)
        with mock.patch.object(sys, "argv", ["olivercode", "guide", "x", "y"]), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                launcher.main()


class TestApprovedCopy(unittest.TestCase):
    def test_the_headings_print_in_the_archived_order(self):
        _, text = quiet(cmd_guide.command_guide, REPO_ROOT)
        positions = [text.index(f"\n{heading}\n") for heading in HEADINGS]
        self.assertEqual(positions, sorted(positions))

    def test_every_command_the_guide_names_exists_in_the_launcher(self):
        _, text = quiet(cmd_guide.command_guide, REPO_ROOT)
        named = set(re.findall(r"olivercode ([a-z][a-z-]*)", text))
        self.assertTrue(named)
        self.assertEqual(set(), named - set(_names()))

    def test_the_guide_names_no_fleet_command(self):
        _, text = quiet(cmd_guide.command_guide, REPO_ROOT)
        for name in FLEET:
            self.assertNotRegex(text, rf"\b{name}\b", name)
        for gone in ("status publish", "candidates", "olivercode story", "status page", "guide city"):  # retired commands and topics the guide must not name
            self.assertNotIn(gone, text)


class TestCommandsByJob(unittest.TestCase):
    def test_the_command_sets_cover_every_launcher_command_except_the_fleet_ones(self):
        # A subcommand line such as `board groom` is listed under its launcher name, `board`.
        listed = [c for _, cmds in cmd_guide.COMMAND_SETS for c in cmds.split(" · ")]
        self.assertEqual(len(listed), len(set(listed)), "a command line appears twice")
        self.assertEqual({c.split()[0] for c in listed}, set(_names()) - set(FLEET))

    def test_the_commands_print_under_their_job_titles(self):
        _, text = quiet(cmd_guide.command_guide, REPO_ROOT)
        for title, cmds in cmd_guide.COMMAND_SETS:
            self.assertIn(f"  {title}\n    {cmds}\n", text)

    def test_a_name_says_what_a_command_gate_guard_job_or_skill_does_and_where_it_lives(self):
        for name, wants in (("land", ("Command:", "scripts/lib/cmd_land.py")), ("pii", ("Gate: PII", "docs/GATES.md")),
                            ("commit_guard", ("Guard:", "scripts/hooks/commit_guard.py")),                            ("audit", ("Skill: audit", "skills/audit/SKILL.md")), ("board groom", ("Command: olivercode board", "cmd_board.py"))):
            code, text = quiet(cmd_guide.command_guide, REPO_ROOT, name)
            self.assertEqual(0, code, name)
            for want in wants:
                self.assertIn(want, text, name)

    def test_an_unknown_name_exits_one_and_points_at_the_guide(self):
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "nothing-here")
        self.assertEqual(1, code)
        self.assertIn("olivercode guide", text)


class TestTopics(unittest.TestCase):
    def test_the_design_topic_names_the_design_file_and_the_relink_command(self):
        _, out = quiet(cmd_guide.command_guide, REPO_ROOT, "design")
        line = next(l for l in out.splitlines() if "designFile" in l)
        self.assertIn("olivercode install", line)
        self.assertIn("~/.claude/DESIGN.md", line)


class TestStatusSteps(unittest.TestCase):
    """#1059: install, the adoption skill and `olivercode guide status` print one set of steps to follow a run from a terminal."""

    def test_guide_status_prints_the_steps_with_this_checkout_path(self):
        code, text = quiet(cmd_guide.command_guide, REPO_ROOT, "status")
        self.assertEqual(0, code)
        self.assertIn("Command: olivercode status", text)
        for step in cmd_guide.status_steps(REPO_ROOT):
            self.assertIn(step, text)
        self.assertIn(f"olivercode status --root {REPO_ROOT}", text)
        self.assertIn("Terminal", text)
        self.assertIn("no model turn", text)

    def test_the_steps_teach_watch_first_then_status_and_say_both_cost_no_model_turn(self):
        steps = cmd_guide.status_steps(REPO_ROOT)
        watch = next(i for i, s in enumerate(steps) if "olivercode watch REPO" in s)
        status = next(i for i, s in enumerate(steps) if "olivercode status`" in s)
        self.assertLess(watch, status)
        self.assertEqual(0, watch)
        self.assertIn("Watch and status cost no model turn", steps[-1])

    def test_install_says_once_that_no_figure_is_billed_and_watch_names_what_it_prints(self):
        closing = cmd_install.closing_lines(REPO_ROOT)
        billing = "Builds run on the signed-in Claude subscription, and watch and status show tokens with an API-price equivalent that is not billed."
        self.assertEqual(1, closing.count(billing))
        self.assertIn("with its time, tokens and API-price equivalent.", cmd_guide.status_steps(REPO_ROOT)[0])

    def test_install_closes_with_the_same_steps_and_the_adoption_pointer(self):
        closing = cmd_install.closing_lines(REPO_ROOT)
        for step in cmd_guide.status_steps(REPO_ROOT):
            self.assertIn(step, closing)
        self.assertIn("olivercode-adoption", closing)
        self.assertNotIn("Run `olivercode guide` to see how work runs.", closing)

    def test_the_introduction_and_the_guide_say_the_thread_steers_a_run_and_status_is_free(self):
        line = "The thread that started a run is the one to steer it."
        free = "`olivercode status` answers status from any thread or terminal at no token cost."
        self.assertIn(line, cmd_install.INTRODUCTION.replace("\n  ", " "))
        self.assertIn(free, cmd_install.INTRODUCTION.replace("\n  ", " "))
        _, text = quiet(cmd_guide.command_guide, REPO_ROOT)
        self.assertIn(line, text)
        self.assertIn(free, text)


class TestLauncherSetupDoc(unittest.TestCase):
    def test_every_setup_launcher_bullet_names_a_real_command(self):
        setup = (REPO_ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
        section = setup.split("## Launcher commands", 1)[1].split("\n## ", 1)[0]
        bullets = re.findall(r"(?m)^- `([a-z-]+)", section)
        self.assertTrue(bullets)
        for name in bullets:
            self.assertIn(name, _names(), f"docs/SETUP.md describes {name}, which olivercode --help does not list")


class TestBareUsage(unittest.TestCase):
    """Bare `olivercode` prints each command's first sentence; the guide keeps the rest (#1544)."""

    def test_every_row_stops_at_its_first_sentence(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.print_usage()
        rows = [line for line in out.getvalue().splitlines() if line.startswith("  ")]
        self.assertEqual(len(rows), len(cli.COMMANDS))
        for row in rows:
            self.assertNotRegex(row, r"\. [A-Z]", row)

    def test_the_guide_keeps_the_full_description(self):
        promote = next(desc for cmd, desc in cli.COMMANDS if cmd == "olivercode promote")
        self.assertGreater(promote.count(". "), 0)
        self.assertEqual(cli.first_sentence(promote), promote.split(". ")[0] + ".")
        self.assertIn(promote, cmd_guide.explain(REPO_ROOT, "promote")[0])


class TestHeadsDown(unittest.TestCase):
    """#1746: the guide, the first install and the tour say what heads down does, and the backlog skill offers it, stops it and stays quiet otherwise."""
    SKILL = (REPO_ROOT / "skills" / "backlog" / "SKILL.md").read_text(encoding="utf-8")

    def _section(self):
        return self.SKILL.split("## Heads down", 1)[1].split("\n## ", 1)[0]

    def test_the_line_says_what_it_does_how_to_ask_stop_and_what_it_spends(self):
        for want in ("Say heads down", "for a set time or until none is left", "pushed", "drain --stop", "API prices", "100 US dollars", "another cap"):
            self.assertIn(want, cmd_guide.HEADS_DOWN)

    def test_the_guide_the_first_install_and_the_tour_print_the_line(self):
        _, guide = quiet(cmd_guide.command_guide, REPO_ROOT)
        self.assertIn(cmd_guide.HEADS_DOWN, guide)
        self.assertIn(cmd_guide.HEADS_DOWN, cmd_install.INTRODUCTION)
        _, tour = quiet(cmd_guide.command_guide, REPO_ROOT, "tour")
        self.assertIn(f"  heads down: {cmd_guide.HEADS_DOWN}", tour.splitlines())

    def test_the_backlog_description_names_the_away_and_finish_cues_and_holds_no_more_words(self):
        desc = next(text for name, text in cmd_guide.skill_triggers(REPO_ROOT) if name == "backlog")
        self.assertIn("I'll be away", desc)
        self.assertIn("finish everything", desc)
        frontmatter = re.search(r"^description:\s*>\n((?:  .*\n)+)", self.SKILL, re.M).group(1)
        self.assertLessEqual(len(frontmatter.split()), 59, "the description held 59 words before #1746")  # the always-loaded text does not grow

    def test_the_skill_offers_once_with_the_four_facts_and_starts_only_after_a_yes(self):
        section = self._section()
        for want in ("**Offer it once**", "whose CLAUDE.md names a backlog config", "no run is in progress", "the session is not headless",
                     "A message that says neither gets no offer", "**What it does:**", "**How to ask:**", "**How it stops:**",
                     "**What it spends:**", "100 US dollars at API prices", "the computer has to stay on", "a Mac is kept from sleeping",
                     "Start a run only after the owner's yes"):
            self.assertIn(want, section)

    def test_the_skill_says_the_phrase_starts_at_once_with_the_cap_and_the_stop_ends_the_run(self):
        section = self._section()
        self.assertIn("**Start at once**", section)
        self.assertIn("tell the owner the cap in force and that stop ends the run", section)
        self.assertIn("**On stop**", section)
        self.assertIn("run `olivercode drain --stop` and say the run ends after the work in progress", section)
