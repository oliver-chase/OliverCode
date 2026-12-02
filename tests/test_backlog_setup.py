"""`olivercode backlog-setup` and the board part of `olivercode conform`, offline.

A fake GitHub answers the GraphQL calls `lib/backlog_setup.py` makes through `lib/board_api.py`, so no test reaches the network. The fake
can behave like the real API (an option sent with its id keeps its item values) or like the destructive case
(an update clears every value), which is how the snapshot and restore path gets tested.
"""

import contextlib
import io
import itertools
import json
import os
import re
import subprocess
import unittest
from unittest import mock

from _support import REPO_ROOT, git, load_script, scratch_repo, temp_dir

backlog_setup = load_script("scripts/lib/backlog_setup.py")
launcher = load_script("scripts/olivercode", "olivercode_launcher_setup")
kanban = backlog_setup.kanban
from lib import board_api  # noqa: E402
import batch_project  # noqa: E402  -- on the path once backlog_setup loads
import check_story_format  # noqa: E402

OPTION = re.compile(r'\{(?:id:"([^"]*)",)?name:"((?:[^"\\]|\\.)*)",color:(\w+),description:"((?:[^"\\]|\\.)*)"\}')
SET_VALUE = re.compile(r'updateProjectV2ItemFieldValue\(input:\{projectId:"([^"]+)",itemId:"([^"]+)",fieldId:"([^"]+)",'
                       r'value:\{singleSelectOptionId:"([^"]+)"\}')


class FakeGitHub:
    """The slice of GitHub Projects the setup command uses."""

    def __init__(self, preserve_ids=True, refuse_sets=False, rate_limit_after=None):
        self.projects = {}
        self.counter = itertools.count(1)
        self.preserve_ids = preserve_ids
        self.refuse_sets = refuse_sets
        self.rate_limit_after = rate_limit_after
        self.log = []
        self.writes = []
        self.labels = {}
        self.issues = []  # the REST issue list, numbered from 100 so no test board item shares a number
        self.issue_numbers = itertools.count(100)
        self.push = True
        self.rest_fails = False
        self.create_fails = False

    def uid(self, prefix):
        return f"{prefix}{next(self.counter):04d}"

    def add_project(self, title="Board", owner="acme", statuses=("Todo", "In Progress", "Done")):
        pid = self.uid("PVT_")
        project = {"id": pid, "number": len(self.projects) + 1, "title": title, "owner": owner, "fields": [], "items": []}
        project["fields"].append({"id": self.uid("PVTF_"), "name": "Title", "type": "ProjectV2Field", "options": []})
        self.add_field(project, "Status", statuses)
        self.projects[pid] = project
        return project

    def add_field(self, project, name, options):
        field = {"id": self.uid("PVTSSF_"), "name": name, "type": "ProjectV2SingleSelectField",
                 "options": [{"id": self.uid("opt"), "name": n, "color": "GRAY", "description": ""} for n in options]}
        project["fields"].append(field)
        return field

    def field(self, project, name):
        return next(f for f in project["fields"] if f["name"] == name)

    def add_item(self, project, title, **values):
        item = {"id": self.uid("PVTI_"), "title": title, "number": len(project["items"]) + 1, "values": {}}
        for name, option in values.items():
            self.set_value(project, item, self.field(project, name.replace("_", " ")), option)
        project["items"].append(item)
        return item

    def set_value(self, project, item, field, option_name):
        item["values"][field["id"]] = next(o["id"] for o in field["options"] if o["name"] == option_name)

    def value_names(self, project):
        out = {}
        for it in project["items"]:
            out[it["title"]] = {}
            for f in project["fields"]:
                if f["id"] in it["values"]:
                    out[it["title"]][f["name"]] = next(o["name"] for o in f["options"] if o["id"] == it["values"][f["id"]])
        return out

    # the runner the Api calls
    def runner(self, args, stdin=None):
        if args[0] == "label":  # `gh label list|create`, which does not go through GraphQL
            if args[1] == "list":
                return 0, json.dumps([{"name": n} for n in self.labels]), ""
            self.labels[args[2]] = args[args.index("--color") + 1]
            return 0, "", ""
        if args[0] == "api" and args[1] != "graphql":  # REST: the repo, its issues and the error epic's create
            return self.rest(args, stdin)
        variables = {args[i + 1].split("=", 1)[0]: args[i + 1].split("=", 1)[1] for i in range(2, len(args) - 1, 2)}
        query = args[3].split("=", 1)[1]
        self.log.append(query)
        if self.rate_limit_after is not None and len(self.log) > self.rate_limit_after:
            return 1, json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}), ""
        try:
            return 0, json.dumps({"data": self.handle(query, variables)}), ""
        except KeyError as exc:
            return 1, json.dumps({"errors": [{"message": f"not found: {exc}"}]}), ""

    def rest(self, args, stdin):
        if "POST" in args:
            if self.create_fails:
                return 1, "", "HTTP 500: server error"
            body = json.loads(stdin)
            number = next(self.issue_numbers)
            self.issues.append({"number": number, "title": body["title"], "body": body["body"], "state": "open",
                                "author_association": "OWNER", "labels": []})
            return 0, json.dumps({"number": number}), ""
        if self.rest_fails:
            return 1, "", "HTTP 503: unavailable"
        path = args[-1]
        if path.startswith("repos/") and "/issues" not in path:
            return 0, json.dumps({"permissions": {"push": self.push}}), ""
        return 0, json.dumps([self.issues]), ""  # --paginate --slurp: one list per page

    def handle(self, q, v):
        if q.startswith("mutation"):
            self.writes.append(q)
            return self.mutate(q, v)
        if q.startswith("query{repository(owner"):  # batch_project.py's card lookups, aliased per issue
            found = {}
            for alias, number, what in re.findall(r"(i\d+):issue\(number:(\d+)\)\{(\w+)", q):
                if what == "id":
                    found[alias] = {"id": f"I_{number}"}
                else:
                    cards = [{"id": it["id"], "isArchived": False, "project": {"id": p["id"]}}
                             for p in self.projects.values() for it in p["items"] if it["number"] == int(number)]
                    found[alias] = {"projectItems": {"nodes": cards}}
            return {"repository": found}
        if "projectsV2(" in q:
            nodes = [{"id": p["id"], "number": p["number"], "title": p["title"], "closed": p.get("closed", False)}
                     for p in self.projects.values() if v["t"].lower() in p["title"].lower()]
            return {"repositoryOwner": {"projectsV2": {"nodes": nodes}}}
        if "repositoryOwner(login" in q:
            return {"repositoryOwner": {"id": "OWNER1"}}
        if "repository(owner" in q:
            return {"repository": {"id": "REPO1"}}
        project = self.projects.get(v["p"])
        if "workflows(first" in q:
            if not project or project.get("workflows") is None:
                raise KeyError("workflows")
            return {"node": {"workflows": {"nodes": [{"name": n, "enabled": e} for n, e in project["workflows"].items()]}}}
        if "fields(first:100)" in q:
            if not project:
                return {"node": None}
            return {"node": {"id": project["id"], "title": project["title"], "number": project["number"],
                             "owner": {"login": project["owner"]},
                             "fields": {"nodes": [{"__typename": f["type"], "id": f["id"], "name": f["name"],
                                                   "dataType": "SINGLE_SELECT", **({"options": f["options"]} if f["options"] else {})}
                                                  for f in project["fields"]]}}}
        if "items(first:100" in q:
            nodes = []
            for it in project["items"]:
                values = []
                for f in project["fields"]:
                    if f["id"] in it["values"]:
                        o = next(o for o in f["options"] if o["id"] == it["values"][f["id"]])
                        values.append({"optionId": o["id"], "name": o["name"], "field": {"id": f["id"], "name": f["name"]}})
                nodes.append({"id": it["id"], "content": {"number": it["number"], "title": it["title"]},
                              "fieldValues": {"nodes": values}})
            return {"node": {"items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}
        raise KeyError(q[:60])

    def mutate(self, q, v):
        if "addProjectV2ItemById" in q:  # batch_project.py adds a card for each issue, aliased
            added = {}
            for alias, pid, number in re.findall(r'(a\d+):addProjectV2ItemById\(input:\{projectId:"([^"]+)",contentId:"I_(\d+)"\}', q):
                item = {"id": self.uid("PVTI_"), "title": f"issue {number}", "number": int(number), "values": {}}
                self.projects[pid]["items"].append(item)
                added[alias] = {"item": {"id": item["id"]}}
            return added
        if "createProjectV2(" in q:
            project = self.add_project(title=v["t"], owner="acme")
            return {"createProjectV2": {"projectV2": {"id": project["id"], "number": project["number"], "title": project["title"]}}}
        if "linkProjectV2ToRepository" in q:
            return {"linkProjectV2ToRepository": {"repository": {"id": "REPO1"}}}
        if "createProjectV2Field(" in q:
            project = self.projects[re.search(r'projectId:"([^"]+)"', q).group(1)]
            name = re.search(r'name:"([^"]+)",singleSelectOptions', q).group(1)
            self.add_field(project, name, [m[1] for m in OPTION.findall(q)])
            return {}
        if "updateProjectV2Field(" in q:
            field = next(f for p in self.projects.values() for f in p["fields"] if f["id"] == re.search(r'fieldId:"([^"]+)"', q).group(1))
            project = next(p for p in self.projects.values() if field in p["fields"])
            new = []
            for oid, name, color, desc in OPTION.findall(q):
                keep = oid and self.preserve_ids
                new.append({"id": oid if keep else self.uid("opt"), "name": name, "color": color, "description": desc})
            kept = {o["id"] for o in new}
            for it in project["items"]:
                if field["id"] in it["values"] and it["values"][field["id"]] not in kept:
                    del it["values"][field["id"]]
            field["options"] = new
            return {}
        if "updateProjectV2ItemFieldValue" in q:
            for pid, item_id, field_id, option_id in SET_VALUE.findall(q):
                if self.refuse_sets:
                    continue
                item = next(i for i in self.projects[pid]["items"] if i["id"] == item_id)
                item["values"][field_id] = option_id
            return {}
        raise KeyError(q[:60])


class SetupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self, "olivercode-setup-")
        self.repo = scratch_repo(self.tmp / "widgets")
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
        self.fake = FakeGitHub()
        self.lines = []
        # The card send checks GitHub's saved rate reading; no test reads the live one.
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "0"})
        patch.start()
        self.addCleanup(patch.stop)

    def run_setup(self, apply=True, fake=None, **kw):
        fake = fake or self.fake
        self.lines = []
        code = backlog_setup.run_setup(self.repo, apply, backlog_setup.Api(fake.runner), out=self.lines.append, **kw)
        return code

    @property
    def text(self):
        return "\n".join(self.lines)

    def config(self):
        return json.loads((self.repo / "docs" / "backlog-config.json").read_text())

    def assert_config_matches_board(self, project):
        """The project ID, each field ID and each option ID (with every board option present) match the live board."""
        board = backlog_setup.read_board(backlog_setup.Api(self.fake.runner), project["id"])
        config = self.config()
        self.assertEqual(board["id"], config["projectId"])
        live = {f["id"]: {o["name"]: o["id"] for o in f["options"]} for f in board["fields"]}
        for key, entry in config["fields"].items():
            with self.subTest(key):
                self.assertIn(entry["id"], live)
                self.assertEqual(live[entry["id"]], entry["options"])

    def seed_existing_board(self):
        project = self.fake.add_project(title="widgets")
        priority = self.fake.add_field(project, "Priority", ["P0", "P1", "P2"])
        size = self.fake.add_field(project, "Size", ["XS", "S", "M", "L", "XL"])
        self.fake.add_field(project, "Work Type", ["Epic", "Story"])
        self.fake.add_item(project, "one", Status="Todo", Priority="P0", Size="XL", Work_Type="Epic")
        self.fake.add_item(project, "two", Status="In Progress", Priority="P1", Size="S", Work_Type="Story")
        self.fake.add_item(project, "three", Status="Done", Priority="P2", Size="M", Work_Type="Story")
        self.fake.add_item(project, "four", Status="Todo")
        (self.repo / "docs").mkdir()
        backlog_setup.write_config(self.repo / "docs" / "backlog-config.json",
                                   backlog_setup.config_from_board(self.fake.projects[project["id"]] | {"owner": "acme"}, "acme", "widgets", None))
        return project


class TestNewRepo(SetupCase):
    def test_dry_run_prints_the_plan_and_changes_nothing(self):
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertEqual({}, self.fake.projects)
        self.assertEqual([], self.fake.writes)
        self.assertFalse((self.repo / "docs" / "backlog-config.json").exists())
        self.assertFalse((self.repo / ".githooks" / "commit-msg").exists())
        self.assertIn("widgets", self.text)
        self.assertIn("--apply", self.text)

    def test_apply_builds_everything_and_the_baseline_passes(self):
        self.assertEqual(0, self.run_setup())
        project = next(iter(self.fake.projects.values()))
        self.assertEqual("widgets", project["title"])
        self.assertEqual([], kanban.check_baseline(backlog_setup.gh_field_list(project), kanban.load_baseline(), self.config()))
        config = self.config()
        self.assertEqual(project["id"], config["projectId"])
        status = self.fake.field(project, "Status")
        self.assertEqual({o["name"]: o["id"] for o in status["options"]}, config["fields"]["status"]["options"])
        self.assertEqual(["Backlog", "Ready", "In Progress", "QA", "Complete"], [o["name"] for o in status["options"]])
        self.assert_config_matches_board(project)
        self.assertIn("The board matches", self.text)

    def test_apply_installs_the_hook(self):
        self.run_setup()
        self.assertEqual("", backlog_setup.commit_msg_problem(self.repo, backlog_setup.repo_gates.hook_templates(REPO_ROOT)))
        self.assertEqual(".githooks", git(self.repo, "config", "--get", "core.hooksPath").stdout.strip())

    def test_a_second_run_changes_nothing_and_says_so(self):
        self.run_setup()
        before = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file() and ".git/" not in str(p)}
        writes = len(self.fake.writes)
        self.assertEqual(0, self.run_setup())
        self.assertIn("Nothing to change", self.text)
        self.assertEqual(writes, len(self.fake.writes))
        self.assertEqual(1, len(self.fake.projects))
        after = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file() and ".git/" not in str(p)}
        self.assertEqual(before, after)
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn("Nothing to change", self.text)

    def test_a_project_created_before_a_stop_is_found_again(self):
        flaky = FakeGitHub(rate_limit_after=4)
        self.assertEqual(1, self.run_setup(fake=flaky))
        self.assertIn("rate limit", self.text)
        self.assertEqual(1, len(flaky.projects))
        flaky.rate_limit_after = None
        self.assertEqual(0, self.run_setup(fake=flaky))
        self.assertEqual(1, len(flaky.projects))


class TestProjectAlreadyExists(SetupCase):
    def seed(self, **extra):
        project = self.fake.add_project(title="widgets")
        project.update(extra)
        return project

    def test_a_dry_run_plans_the_config_for_the_existing_project_and_no_second_one(self):
        self.seed()
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn("existing 'widgets'", self.text)
        self.assertNotIn("create the Project", self.text)
        self.assertIn("write docs/backlog-config.json for the existing Project", self.text)
        self.assertEqual([], self.fake.writes)

    def test_apply_writes_the_config_for_that_project_and_creates_nothing(self):
        project = self.seed()
        self.run_setup()
        self.assertEqual(1, len(self.fake.projects))
        self.assertEqual(project["id"], self.config()["projectId"])

    def test_a_closed_project_with_the_name_is_not_reused(self):
        self.seed(closed=True)
        self.run_setup(apply=False)
        self.assertIn("create the Project 'widgets'", self.text)

    def test_two_open_projects_with_the_name_stop_for_the_owner(self):
        self.seed()
        self.seed()
        self.assertEqual(1, self.run_setup(apply=False))
        self.assertIn("2 open Projects named 'widgets'", self.text)


class TestExistingBoard(SetupCase):
    def test_repair_keeps_every_value_and_option_id(self):
        project = self.seed_existing_board()
        ids_before = {o["name"]: o["id"] for o in self.fake.field(project, "Status")["options"]}
        self.assertEqual(0, self.run_setup())
        names = self.fake.value_names(project)
        self.assertEqual({"Status": "Backlog", "Priority": "P0", "Size": "XL", "Work Type": "Epic"}, names["one"])
        self.assertEqual({"Status": "In Progress", "Priority": "P1", "Size": "S", "Work Type": "Story"}, names["two"])
        self.assertEqual("Complete", names["three"]["Status"])
        self.assertEqual({"Status": "Backlog"}, names["four"])
        status = {o["name"]: o["id"] for o in self.fake.field(project, "Status")["options"]}
        self.assertEqual(ids_before["Todo"], status["Backlog"])
        self.assertEqual(ids_before["Done"], status["Complete"])
        self.assertEqual([], kanban.check_baseline(backlog_setup.gh_field_list(project), kanban.load_baseline(), self.config()))
        self.assertEqual(0, self.run_setup())
        self.assertIn("Nothing to change", self.text)

    def test_snapshot_is_written_before_the_change(self):
        project = self.seed_existing_board()
        self.run_setup()
        files = list((self.repo / ".git" / "backlog-backups").glob("backlog-snapshot-*.json"))
        self.assertEqual(1, len(files))
        snap = json.loads(files[0].read_text())
        self.assertEqual(4, snap["itemCount"])
        self.assertEqual({"Todo": 2, "In Progress": 1, "Done": 1}, snap["counts"]["status"])
        self.assertEqual({"P0": 1, "P1": 1, "P2": 1}, snap["counts"]["priority"])
        self.assertEqual({"Epic": 1, "Story": 2}, snap["counts"]["workType"])
        self.assertEqual("one", snap["items"][0]["title"])

    def test_a_destructive_update_is_restored_from_the_snapshot(self):
        self.fake.preserve_ids = False
        project = self.seed_existing_board()
        self.assertEqual(0, self.run_setup())
        names = self.fake.value_names(project)
        self.assertEqual({"Status": "Backlog", "Priority": "P0", "Size": "XL", "Work Type": "Epic"}, names["one"])
        self.assertEqual("Complete", names["three"]["Status"])
        self.assertIn("restored", self.text)
        self.assert_config_matches_board(project)

    def test_a_restore_that_does_not_hold_exits_non_zero(self):
        self.fake.preserve_ids = False
        self.fake.refuse_sets = True
        self.seed_existing_board()
        self.assertEqual(1, self.run_setup())
        self.assertIn("do not match the snapshot", self.text)
        self.assertIn("backlog-snapshot-", self.text)

    def test_an_option_outside_the_baseline_is_kept_and_reported(self):
        project = self.seed_existing_board()
        self.fake.field(project, "Status")["options"].append({"id": "optX", "name": "In Review", "color": "GRAY", "description": ""})
        self.fake.add_item(project, "five", Status="In Review")
        self.assertEqual(1, self.run_setup())
        self.assertIn("In Review", self.text)
        self.assertEqual("In Review", self.fake.value_names(project)["five"]["Status"])

    def write_inherited_config(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "other-owner", "repoName": "other-repo", "projectOwner": "other-owner", "projectNumber": 15,
             "projectId": "PVT_x", "fields": {}}))

    def test_an_inherited_config_is_never_read_and_a_dry_run_says_apply_replaces_it(self):
        self.write_inherited_config()
        self.run_setup(apply=False)
        self.assertIn("other-owner/other-repo's config, inherited", self.text)
        self.assertIn("--apply replaces it", self.text)
        self.assertNotIn("PVT_x", json.dumps(self.fake.log))
        self.assertIn("other-repo", (self.repo / "docs" / "backlog-config.json").read_text())

    def test_apply_replaces_an_inherited_config_with_the_checkouts_own(self):
        self.write_inherited_config()
        self.run_setup(apply=True)
        written = json.loads((self.repo / "docs" / "backlog-config.json").read_text())
        self.assertNotEqual("other-owner", written["repoOwner"])
        self.assertNotEqual("PVT_x", written["projectId"])

    def test_apply_creates_the_owner_action_program_and_security_labels_once(self):
        self.write_inherited_config()
        self.run_setup(apply=False)
        self.assertIn("create the labels owner-action, program, security", self.text)
        self.assertEqual({}, self.fake.labels)
        self.run_setup(apply=True)
        self.assertEqual({"owner-action", "program", "security"}, set(self.fake.labels))
        self.run_setup(apply=True)
        self.assertNotIn("create the label", self.text)

    def test_a_label_gh_refuses_stops_the_setup_with_its_name(self):
        refuse = self.fake.runner
        self.fake.runner = lambda args, stdin=None: (1, "", "forbidden") if args[:2] == ["label", "create"] else refuse(args, stdin)
        self.assertEqual(1, self.run_setup(apply=True))
        self.assertIn("could not create the label owner-action", self.text)

    def test_a_missing_origin_stops_with_the_fix(self):
        git(self.repo, "remote", "remove", "origin")
        self.assertEqual(1, self.run_setup())
        self.assertIn("no origin remote", self.text)


class TestPlanning(unittest.TestCase):
    def test_existing_options_keep_their_ids_and_colors(self):
        existing = [{"id": "a", "name": "Todo", "color": "RED", "description": "d"}, {"id": "b", "name": "Done", "color": "BLUE", "description": ""}]
        plan = board_api.plan_options(existing, ["Backlog", "Ready", "Complete"], board_api.DEFAULT_STATUS_MAP)
        self.assertEqual(["a", None, "b"], [o.get("id") for o in plan["final"]])
        self.assertEqual("RED", plan["final"][0]["color"])
        self.assertEqual([("Todo", "Backlog"), ("Done", "Complete")], plan["renamed"])
        self.assertEqual(["Ready"], plan["added"])

    def test_a_mapped_option_merges_into_an_existing_target(self):
        existing = [{"id": "a", "name": "Backlog"}, {"id": "b", "name": "Todo"}]
        plan = board_api.plan_options(existing, ["Backlog"], board_api.DEFAULT_STATUS_MAP)
        self.assertEqual(["Todo"], plan["dropped"])
        self.assertEqual({"Todo": "Backlog"}, plan["remap"])
        self.assertEqual(["a"], [o["id"] for o in plan["final"]])


class TestConfigPath(SetupCase):
    def test_a_bare_file_name_in_prose_does_not_hide_the_real_config_path(self):
        self.run_setup()
        (self.repo / "CLAUDE.md").write_text("A repo that names a `backlog-config.json` files stories.\nThe board is `docs/backlog-config.json`.\n")
        self.assertEqual(self.repo / "docs" / "backlog-config.json", backlog_setup.config_path(self.repo))

    def test_a_bare_name_with_no_file_yet_lands_in_docs(self):
        (self.repo / "CLAUDE.md").write_text("A repo that names a `backlog-config.json` files stories.\n")
        self.assertEqual(self.repo / "docs" / "backlog-config.json", backlog_setup.config_path(self.repo))


class TestLauncher(SetupCase):
    def call(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = launcher.command_backlog_setup(list(argv))
        return code, buf.getvalue()

    def test_unknown_directory_and_flags_are_rejected(self):
        self.assertEqual(1, self.call(str(self.tmp / "nope"))[0])
        self.assertEqual(1, self.call(str(self.repo), "--bogus")[0])


class TestPaging(unittest.TestCase):
    """read_items follows every page."""

    def test_read_items_reads_every_page(self):
        pages = {None: ("c1", True, 1), "c1": (None, False, 2)}

        class Api:
            def graphql(self, query, **kw):
                cursor, more, n = pages[kw["c"]]
                return {"node": {"items": {"pageInfo": {"hasNextPage": more, "endCursor": cursor},
                                           "nodes": [{"id": f"I{n}", "content": {"number": n}}]}}}
        self.assertEqual([1, 2], [i["number"] for i in board_api.read_items(Api(), "P")])


class TestWorkflows(SetupCase):
    def test_apply_prints_both_workflow_steps_and_the_board_url(self):
        self.run_setup()
        self.assertIn("/projects/1/workflows", self.text)
        self.assertIn("Item closed", self.text)
        self.assertIn("is:issue is:open", self.text)
        self.assertEqual("https://github.com/orgs/acme/projects/3", board_api.project_url("Organization", "acme", 3))


class TestDefaultRunner(unittest.TestCase):
    def test_a_missing_gh_returns_one_line_not_a_traceback(self):  # #1884
        with mock.patch.object(board_api.subprocess, "run", side_effect=FileNotFoundError(2, "No such file or directory", "gh")):
            self.assertEqual((127, "", "gh is not installed. Install it from https://cli.github.com"), board_api.default_runner(["api"]))


class TestNextSteps(SetupCase):
    def test_workflows_are_optional_and_never_asked_off(self):
        self.run_setup()
        self.assertIn("are optional", self.text)
        self.assertIn("closing it sets Status to Complete", self.text)
        self.assertIn("opened or closed elsewhere, as does a board sweep", self.text)
        self.assertNotIn("turn those off", self.text)
        self.assertNotIn("need you", self.text)
        self.assertNotIn("Open the Project's Workflows page and turn", self.text)

    def test_apply_names_each_written_file_that_is_not_committed(self):
        self.run_setup()
        self.assertIn("not committed yet", self.text)
        self.assertIn("docs/backlog-config.json", self.text)
        self.assertIn(".githooks/commit-msg", self.text)

    def test_committed_files_are_not_listed(self):
        self.run_setup()
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "--no-verify", "-m", "setup")
        self.run_setup()
        self.assertNotIn("not committed yet", self.text)

    def test_issues_with_no_size_get_the_ready_and_size_step(self):
        self.seed_existing_board()
        self.run_setup()
        self.assertIn("1 issue has no Size yet", self.text)
        self.assertIn("built only in Ready with a Size", self.text)

    def test_no_size_step_when_every_issue_has_a_size(self):
        self.run_setup()
        self.assertNotIn("no Size yet", self.text)


class TestErrorEpic(SetupCase):
    """The error epic step: each scenario in story #1721."""
    TITLE = backlog_setup.ERROR_EPIC_TITLE
    HAND_BODY = "Priority: P1. Size: L. Work type: Epic.\n"

    def add_issue(self, title, state="open", association="OWNER", body="", pull=False):
        issue = {"number": next(self.fake.issue_numbers), "title": title, "body": body, "state": state,
                 "author_association": association, "labels": []}
        if pull:
            issue["pull_request"] = {}
        self.fake.issues.append(issue)
        return issue["number"]

    def queued_card(self, number):
        project = next(iter(self.fake.projects.values()))
        return self.fake.value_names(project).get(f"issue {number}")

    def test_no_epic_creates_one_whose_body_passes_the_epic_check_and_queues_its_card(self):
        self.assertEqual(0, self.run_setup())
        number = self.config()["errorEpic"]
        (issue,) = self.fake.issues
        self.assertEqual((number, self.TITLE, "open"), (issue["number"], issue["title"], issue["state"]))
        self.assertEqual([], check_story_format.check_body(issue["body"], kind="epic", title=self.TITLE))
        self.assertEqual({"Status": "Backlog", "Work type": "Epic"}, self.queued_card(number))
        self.assertIn(f"created the error epic #{number}", self.text)

    def test_an_existing_key_in_the_tracked_or_local_config_is_kept_and_no_epic_is_looked_up(self):
        self.seed_existing_board()
        config = self.config()
        config["errorEpic"] = 42
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(config))
        self.assertEqual(0, self.run_setup())
        self.assertEqual(42, self.config()["errorEpic"])
        self.assertEqual([], self.fake.issues)

        (self.repo / "docs" / "backlog-config.local.json").write_text(json.dumps({"errorEpic": 43}))
        self.assertEqual(0, self.run_setup())
        self.assertEqual([], self.fake.issues)

    def test_the_lowest_own_issue_with_the_exact_title_is_reused_open_or_closed(self):
        self.add_issue(self.TITLE, state="closed")
        later = self.add_issue(self.TITLE, state="open")
        self.assertEqual(0, self.run_setup())
        self.assertEqual(self.fake.issues[0]["number"], self.config()["errorEpic"])
        self.assertEqual(["closed", "open"], [i["state"] for i in self.fake.issues])
        self.assertNotEqual(later, self.config()["errorEpic"])
        self.assertEqual(2, len(self.fake.issues))
        self.assertIsNone(self.queued_card(self.fake.issues[0]["number"]))

    def test_an_outsiders_issue_with_the_title_is_neither_reused_nor_named(self):
        outsider = self.add_issue(self.TITLE, association="NONE")
        self.assertEqual(0, self.run_setup())
        self.assertNotEqual(outsider, self.config()["errorEpic"])
        self.assertEqual(2, len(self.fake.issues))
        self.assertEqual("open", self.fake.issues[0]["state"])

    def test_a_pull_request_with_the_title_is_not_reused(self):
        pull = self.add_issue(self.TITLE, pull=True)
        self.assertEqual(0, self.run_setup())
        self.assertNotEqual(pull, self.config()["errorEpic"])

    def test_a_hand_made_open_epic_is_named_and_no_second_one_is_created(self):
        epic = self.add_issue("Epic: Bugs to fix", body=self.HAND_BODY)
        self.assertEqual(0, self.run_setup())
        self.assertNotIn("errorEpic", self.config())
        self.assertEqual(1, len(self.fake.issues))
        self.assertEqual(1, self.text.count(f"#{epic}"))
        self.assertIn("docs/backlog-config.json", self.text)

    def test_an_outsiders_or_closed_hand_made_epic_is_not_named(self):
        self.add_issue("Epic: Defects", association="NONE", body=self.HAND_BODY)
        self.add_issue("Epic: Errors", state="closed", body=self.HAND_BODY)
        self.assertEqual(0, self.run_setup())
        self.assertEqual(3, len(self.fake.issues))
        self.assertIn("errorEpic", self.config())

    def test_no_push_access_creates_no_issue_and_says_why(self):
        self.fake.push = False
        self.assertEqual(0, self.run_setup())
        self.assertEqual([], self.fake.issues)
        self.assertNotIn("errorEpic", self.config())
        self.assertIn("cannot push to acme/widgets", self.text)

    def test_an_inherited_config_errorEpic_is_not_carried_over(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "other-owner", "repoName": "other-repo", "projectOwner": "other-owner", "projectNumber": 15,
             "projectId": "PVT_x", "fields": {}, "errorEpic": 7}))
        self.assertEqual(0, self.run_setup())
        self.assertNotEqual(7, self.config()["errorEpic"])
        self.assertEqual(1, len(self.fake.issues))

    def test_a_second_run_creates_nothing_and_leaves_the_config_unchanged(self):
        self.run_setup()
        path = self.repo / "docs" / "backlog-config.json"
        before = path.read_bytes()
        self.assertEqual(0, self.run_setup())
        self.assertEqual(1, len(self.fake.issues))
        self.assertEqual(before, path.read_bytes())

    def test_a_dry_run_says_what_it_would_do_and_writes_nothing(self):
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn("create the error epic 'Epic: Errors and repairs' in acme/widgets", self.text)
        self.assertEqual([], self.fake.issues)
        self.assertEqual([], self.fake.writes)
        self.assertFalse((self.repo / "docs" / "backlog-config.json").exists())

    def test_a_dry_run_with_an_existing_epic_names_its_number(self):
        number = self.add_issue(self.TITLE)
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn(f"errorEpic #{number}", self.text)
        self.assertEqual(1, len(self.fake.issues))

    def test_an_unreadable_github_writes_no_key_creates_nothing_and_keeps_the_exit_status(self):
        self.fake.rest_fails = True
        self.assertEqual(0, self.run_setup())
        self.assertEqual([], self.fake.issues)
        self.assertNotIn("errorEpic", self.config())
        self.assertIn("did not set up the error epic", self.text)
        self.assertIn("Run backlog-setup again", self.text)

    def test_a_refused_issue_create_writes_no_key(self):
        self.fake.create_fails = True
        self.assertEqual(0, self.run_setup())
        self.assertNotIn("errorEpic", self.config())
        self.assertIn("did not set up the error epic", self.text)

    def test_a_held_card_send_stays_queued_and_setup_succeeds(self):
        with mock.patch.object(batch_project.gh_budget, "refusal", return_value="GitHub's rate limit was hit"):
            self.assertEqual(0, self.run_setup())
        number = self.config()["errorEpic"]
        queued = json.loads((batch_project.gh_budget.home() / "gh-project-queue.json").read_text())
        self.assertEqual([number], [i["number"] for job in queued for i in job["issues"]])
        self.assertIn("is queued", self.text)


class TestQueuedFieldIds(unittest.TestCase):  # #1755
    """A queued update whose field ID the Project no longer has is named once and dropped; the other entries still apply."""
    CFG = {"repoOwner": "acme", "repoName": "app", "projectId": "P1",
           "fields": {"status": {"id": "GOOD", "options": {"Ready": "o1"}}, "lane": {"id": "DEAD", "options": {"Ready": "o2"}}}}

    def send(self, queued):
        batch_project.with_queue(lambda queue: (None, [{"cfg": self.CFG, "issues": issues} for issues in queued]))
        applied = []

        def runner(args):
            query = args[-1].split("query=", 1)[1]
            if "projectItems" in query:
                count = len(re.findall(r"i\d+:issue", query))
                nodes = {f"i{n}": {"projectItems": {"nodes": [{"id": f"item{n}", "isArchived": False, "project": {"id": "P1"}}]}}
                         for n in range(count)}
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"repository": nodes}}), "")
            if 'fieldId:"DEAD"' in query:
                return subprocess.CompletedProcess(args, 1, "", "GraphQL: Could not resolve to a node with the global id of 'DEAD'")
            applied.append(query)
            return subprocess.CompletedProcess(args, 0, json.dumps({"data": {}}), "")

        err, out = io.StringIO(), io.StringIO()
        # The write cap is shared by every test in this process, so the send is not held by earlier tests' writes.
        with mock.patch.object(batch_project.gh_budget, "refusal", return_value=""), \
                mock.patch.object(batch_project.gh_budget, "reserve_write", return_value=""):
            code = batch_project.report(batch_project.send(self.CFG, runner, err), out, err)
        queue = batch_project.with_queue(lambda queue: (queue, queue))
        return code, err.getvalue(), out.getvalue(), applied, queue

    def test_a_dead_field_is_named_once_dropped_and_the_other_entries_still_apply(self):
        code, err, out, applied, queue = self.send([
            [{"number": 1405, "fields": {"lane": "Ready"}}],
            [{"number": 1421, "fields": {"lane": "Ready"}}],
            [{"number": 1500, "fields": {"status": "Ready"}}],
        ])
        self.assertEqual(1, code)
        self.assertEqual(1, err.count("dropped #1405"))
        self.assertEqual(1, err.count("dropped #1421"))
        self.assertIn("applied 1 field update(s) across 1 queued issue(s)", out)
        self.assertEqual(1, sum('fieldId:"GOOD"' in query for query in applied))
        self.assertEqual([], queue)

    def test_a_clean_queue_applies_every_entry_and_empties(self):
        code, err, out, applied, queue = self.send([
            [{"number": 1500, "fields": {"status": "Ready"}}],
            [{"number": 1501, "fields": {"status": "Ready"}}],
        ])
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertIn("applied 2 field update(s) across 2 queued issue(s)", out)
        self.assertEqual([], queue)
