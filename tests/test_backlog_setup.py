"""`olivercode backlog-setup`, offline.

A fake GitHub answers the GraphQL calls `lib/backlog_setup.py` makes through `lib/board_api.py`, so no test reaches the network. The fake
can behave like the real API (an option sent with its id keeps its item values) or like the destructive case
(an update clears every value), which is how the snapshot and restore path gets tested.
"""

import itertools
import json
import os
import re
import subprocess
import unittest
from unittest import mock

from _support import REPO_ROOT, git, load_script, scratch_repo, temp_dir

backlog_setup = load_script("scripts/lib/backlog_setup.py")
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
        self.sent = []  # every argument list the runner got, so a test can see what GitHub was asked about
        self.writes = []
        self.labels = {}
        self.issues = []  # the REST issue list, numbered from 100 so no test board item shares a number
        self.issue_numbers = itertools.count(100)
        self.push = True
        self.rest_fails = False
        self.create_fails = False
        self.deletes_merged = False
        self.rulesets = [{"rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "pull_request"}]}]  # the repo's own stricter rule
        self.rules_refused = False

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
        self.sent.append(args)
        if self.rate_limit_after is not None and len(self.log) > self.rate_limit_after:
            return 1, json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}), ""
        try:
            return 0, json.dumps({"data": self.handle(query, variables)}), ""
        except KeyError as exc:
            return 1, json.dumps({"errors": [{"message": f"not found: {exc}"}]}), ""

    def add_issue(self, title, body="", state="open", association="OWNER", **extra):
        self.issues.append({"number": next(self.issue_numbers), "title": title, "body": body, "state": state,
                            "author_association": association, "labels": [], **extra})
        return self.issues[-1]["number"]

    def rest(self, args, stdin):
        if any(a.endswith("/rulesets") for a in args):  # the branch rule's create, which a plan without rules refuses
            if self.rules_refused:
                return 1, "", "HTTP 403: Upgrade to GitHub Pro to enable this feature"
            self.rulesets.append(json.loads(stdin))
            return 0, "{}", ""
        if "/rules/branches/" in args[-1]:
            if self.rules_refused:
                return 1, "", "HTTP 403: Upgrade to GitHub Pro to enable this feature"
            return 0, json.dumps([r for rs in self.rulesets for r in rs["rules"]]), ""
        if "POST" in args:
            if self.create_fails:
                return 1, "", "HTTP 500: server error"
            body = json.loads(stdin)
            return 0, json.dumps({"number": self.add_issue(body["title"], body["body"])}), ""
        if self.rest_fails:
            return 1, "", "HTTP 503: unavailable"
        if "PATCH" in args:
            self.writes.append("delete_branch_on_merge")
            self.deletes_merged = True
            return 0, "{}", ""
        if "--jq" in args:
            return 0, "true\n" if self.deletes_merged else "false\n", ""
        path = args[-1]
        if path.startswith("repos/") and "/issues" not in path:
            return 0, json.dumps({"permissions": {"push": self.push}, "default_branch": "main"}), ""
        return 0, json.dumps([self.issues]), ""  # --paginate --slurp: one list per page

    def handle(self, q, v):
        if q.startswith("mutation"):
            self.writes.append(q)
            return self.mutate(q, v)
        if q.startswith("query{repository(owner"):  # batch_project.py's card lookups, aliased per issue
            found = {}
            for alias, number in re.findall(r"(i\d+):issue\(number:(\d+)\)", q):
                cards = [{"id": it["id"], "isArchived": False, "project": {"id": p["id"]}}
                         for p in self.projects.values() for it in p["items"] if it["number"] == int(number)]
                found[alias] = {"id": f"I_{number}", "body": "", "projectItems": {"nodes": cards}}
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
                nodes.append({"id": it["id"], "content": {"number": it["number"], "title": it["title"], "state": it.get("state", "OPEN")},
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
        # The card send checks GitHub's saved rate reading; no test reads the live one.
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "0", "OLIVERCODE_HOME": str(self.tmp / "home")})  # its own write budget
        patch.start()
        self.addCleanup(patch.stop)

    def run_setup(self, apply=True, fake=None, **kw):
        self.lines = []
        return backlog_setup.run_setup(self.repo, apply, backlog_setup.Api((fake or self.fake).runner), out=self.lines.append, **kw)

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
        backlog_setup.write_config(self.repo / "docs" / "backlog-config.json",
                                   backlog_setup.config_from_board(project, "acme", "widgets", None))
        return project

    def write_inherited_config(self, **extra):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "other-owner", "repoName": "other-repo", "projectOwner": "other-owner", "projectNumber": 15,
             "projectId": "PVT_x", "fields": {}, **extra}))


class TestNewRepo(SetupCase):
    def test_dry_run_prints_the_plan_and_changes_nothing(self):
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertEqual({}, self.fake.projects)
        self.assertEqual([], self.fake.issues)
        self.assertEqual([], self.fake.writes)
        self.assertFalse((self.repo / "docs" / "backlog-config.json").exists())
        self.assertFalse((self.repo / ".githooks" / "commit-msg").exists())
        self.assertIn("widgets", self.text)
        self.assertIn("create the error epic 'Repo health repairs' in acme/widgets", self.text)
        self.assertIn("--apply", self.text)
        self.assertIn("turn on delete branch after merge", self.text)

    def test_apply_builds_everything_and_the_baseline_passes(self):
        self.assertEqual(0, self.run_setup())
        project = next(iter(self.fake.projects.values()))
        self.assertEqual("widgets", project["title"])
        self.assertEqual([], kanban.check_baseline(backlog_setup.gh_field_list(project), kanban.load_baseline()))
        status = self.fake.field(project, "Status")
        self.assertEqual(["Backlog", "Ready", "In Progress", "QA", "Complete"], [o["name"] for o in status["options"]])
        self.assert_config_matches_board(project)
        self.assertIn("The board matches", self.text)
        self.assertTrue(self.fake.deletes_merged)

    def test_apply_installs_the_hook(self):
        self.run_setup()
        self.assertEqual("", backlog_setup.commit_msg_problem(self.repo, backlog_setup.repo_gates.hook_templates(REPO_ROOT)))
        self.assertEqual(".githooks", git(self.repo, "config", "--get", "core.hooksPath").stdout.strip())

    def test_apply_keeps_the_repos_own_commit_msg_hook(self):
        own = self.repo / ".githooks" / "commit-msg"
        own.parent.mkdir()
        own.write_text("#!/bin/sh\nexit 0\n")
        self.run_setup()
        self.assertEqual("#!/bin/sh\nexit 0\n", own.read_text())
        self.assertIn("Kept", self.text)

    def test_apply_refuses_and_names_each_hook_it_would_stop(self):
        hooks = [self.repo / ".git" / "hooks" / name for name in ("pre-commit", "pre-push")]
        for hook in hooks:
            hook.write_text("#!/bin/sh\nexit 1\n")
            hook.chmod(0o755)
        self.assertEqual(1, self.run_setup())
        for hook in hooks:
            self.assertIn(str(hook.resolve()), self.text)
        self.assertEqual("", git(self.repo, "config", "--get", "core.hooksPath", check=False).stdout.strip())
        self.assertEqual(({}, [], []), (self.fake.projects, self.fake.issues, self.fake.writes))
        self.assertFalse((self.repo / ".githooks").exists())

    def test_a_second_run_changes_nothing_and_says_so(self):
        self.run_setup()
        before = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file() and ".git/" not in str(p)}
        writes = len(self.fake.writes)
        self.assertEqual(0, self.run_setup())
        self.assertIn("Nothing to change", self.text)
        self.assertEqual(writes, len(self.fake.writes))
        self.assertEqual(1, len(self.fake.projects))
        self.assertEqual(1, len(self.fake.issues))
        after = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file() and ".git/" not in str(p)}
        self.assertEqual(before, after)
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn("Nothing to change", self.text)

    def test_a_project_created_before_a_stop_is_found_again(self):
        flaky = FakeGitHub(rate_limit_after=4)
        self.assertEqual(1, self.run_setup(fake=flaky))
        self.assertIn("rate limit", self.text)
        self.assertEqual(1, len(flaky.projects))
        self.assertTrue(board_api.gh_budget.blocked_until("graphql"))  # the limit was recorded
        calls = len(flaky.log)
        self.assertEqual(1, self.run_setup(fake=flaky))
        self.assertEqual(calls, len(flaky.log))  # and the hold refuses the next run before GitHub is asked
        board_api.gh_budget.clear()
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
        self.assertEqual([], kanban.check_baseline(backlog_setup.gh_field_list(project), kanban.load_baseline()))
        self.assertEqual(0, self.run_setup())
        self.assertIn("Nothing to change", self.text)

    def test_snapshot_is_written_before_the_change(self):
        project = self.seed_existing_board()
        earlier = self.repo / ".git" / "backlog-backups" / "backlog-snapshot-2000-01-01.json"
        earlier.parent.mkdir(parents=True, exist_ok=True)
        earlier.write_text("{}")
        original = earlier.with_name("backlog-snapshot-2000-01-02.json")
        original.write_text(json.dumps({"counts": {"status": {"Todo": 9}}, "items": []}))  # the board differs from it
        self.run_setup()
        files = list((self.repo / ".git" / "backlog-backups").glob("backlog-snapshot-*.json"))
        self.assertEqual(2, len(files))  # the newest, and the older one the board no longer matches
        self.assertFalse(earlier.exists())
        self.assertTrue(original.exists())
        files.remove(original)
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

    def test_a_config_with_no_project_id_keeps_its_other_keys(self):
        project = self.seed_existing_board()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "acme", "repoName": "widgets", "errorEpic": 42, "custom": {"keep": True}}))
        self.assertEqual(0, self.run_setup())
        self.assertEqual((project["id"], 42, {"keep": True}),
                         (self.config()["projectId"], self.config()["errorEpic"], self.config()["custom"]))

    def test_restore_with_the_snapshot_file_brings_back_values_a_failed_repair_lost(self):
        self.fake.preserve_ids = False
        self.fake.refuse_sets = True
        project = self.seed_existing_board()
        self.assertEqual(1, self.run_setup())
        self.assertNotIn("Status", self.fake.value_names(project)["one"])
        snapshot = next((self.repo / ".git" / "backlog-backups").glob("backlog-snapshot-*.json"))
        self.fake.refuse_sets = False
        self.assertEqual(0, self.run_setup(restore=snapshot))
        self.assertEqual({"Status": "Backlog", "Priority": "P0", "Size": "XL", "Work Type": "Epic"}, self.fake.value_names(project)["one"])

    def test_an_option_outside_the_baseline_is_kept_and_reported(self):
        project = self.seed_existing_board()
        self.fake.field(project, "Status")["options"].append({"id": "optX", "name": "In Review", "color": "GRAY", "description": ""})
        self.fake.add_item(project, "five", Status="In Review")
        self.assertEqual(1, self.run_setup())
        self.assertIn("In Review", self.text)
        self.assertEqual("In Review", self.fake.value_names(project)["five"]["Status"])

    def test_an_inherited_config_is_never_read_and_a_dry_run_says_apply_replaces_it(self):
        self.write_inherited_config(errorEpic=7)
        self.run_setup(apply=False)
        self.assertIn("other-owner/other-repo's config, inherited", self.text)
        self.assertIn("--apply replaces it", self.text)
        self.assertNotIn("PVT_x", json.dumps(self.fake.sent))
        self.assertIn("other-repo", (self.repo / "docs" / "backlog-config.json").read_text())
        self.run_setup(apply=True)
        self.assertNotEqual("other-owner", self.config()["repoOwner"])
        self.assertNotEqual("PVT_x", self.config()["projectId"])
        self.assertNotEqual(7, self.config()["errorEpic"])
        self.assertEqual(1, len(self.fake.issues))

    def test_apply_creates_the_owner_action_program_and_security_labels_once(self):
        self.write_inherited_config()
        self.run_setup(apply=False)
        self.assertIn("create the labels owner-action, program, security, design", self.text)
        self.assertEqual({}, self.fake.labels)
        self.run_setup(apply=True)
        self.assertEqual({"owner-action", "program", "security", "design"}, set(self.fake.labels))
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


class TestBranchRule(SetupCase):
    def answer(self, yes, apply=True):
        with mock.patch.object(backlog_setup, "_yes", return_value=yes) as asked:
            code = self.run_setup(apply=apply)
        return code, asked.call_count

    def test_the_rule_is_shown_and_added_only_on_a_yes_and_asks_for_no_pull_request(self):
        self.fake.rulesets = []
        self.assertEqual((0, 0), self.answer(True, apply=False))
        self.assertIn("non_fast_forward", self.text)
        self.assertEqual([], self.fake.rulesets)
        self.assertEqual((0, 1), self.answer(False))
        self.assertEqual([], self.fake.rulesets)
        self.assertIn("backlog-setup", self.text.split("was not added")[1])
        self.assertEqual((0, 1), self.answer(True))
        (rule,) = self.fake.rulesets
        self.assertEqual({"deletion", "non_fast_forward"}, {r["type"] for r in rule["rules"]})
        self.assertEqual(["~DEFAULT_BRANCH"], rule["conditions"]["ref_name"]["include"])

    def test_a_repo_with_its_own_stricter_rule_is_left_and_not_asked(self):
        self.assertEqual((0, 0), self.answer(True))
        self.assertEqual(1, len(self.fake.rulesets))

    def test_a_plan_that_cannot_set_rules_is_said_once_and_the_rest_of_setup_succeeds(self):
        self.fake.rules_refused = True
        self.assertEqual((0, 0), self.answer(True))
        self.assertEqual(1, self.text.count("may not allow rules"))
        self.assertTrue(self.fake.deletes_merged)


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
    def test_the_runner_sends_stdin_through_the_door_and_returns_code_out_err(self):
        done = subprocess.CompletedProcess(["api"], 3, "o", "e")
        with mock.patch.object(board_api.gh_budget, "run", return_value=done) as run:
            self.assertEqual((3, "o", "e"), board_api.default_runner(["api", "x"], "body"))
        run.assert_called_once_with(["api", "x"], input="body")


class TestNextSteps(SetupCase):
    def test_apply_names_each_written_file_that_is_not_committed_and_not_one_that_is(self):
        self.run_setup()
        self.assertIn("not committed yet", self.text)
        self.assertIn("docs/backlog-config.json", self.text)
        self.assertIn(".githooks/commit-msg", self.text)
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "--no-verify", "-m", "setup")
        self.run_setup()
        self.assertNotIn("not committed yet", self.text)

    def test_issues_with_no_size_get_the_ready_and_size_step(self):
        project = self.seed_existing_board()
        self.fake.add_item(project, "six", Status="Done")["state"] = "CLOSED"  # a closed issue with no Size is not counted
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

    def queued_card(self, number):
        return self.fake.value_names(next(iter(self.fake.projects.values()))).get(f"issue {number}")

    def test_no_epic_creates_one_whose_body_passes_the_epic_check_and_queues_its_card(self):
        self.assertEqual(0, self.run_setup())
        number = self.config()["errorEpic"]
        (issue,) = self.fake.issues
        self.assertEqual((number, self.TITLE, "open"), (issue["number"], issue["title"], issue["state"]))
        self.assertEqual([], check_story_format.check_body(issue["body"], kind="epic"))
        self.assertEqual({"Status": "Backlog", "Work type": "Epic"}, self.queued_card(number))
        self.assertIn(f"created the error epic #{number}", self.text)

    def test_an_existing_key_in_the_tracked_or_local_config_is_kept_and_no_epic_is_looked_up(self):
        self.seed_existing_board()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(self.config() | {"errorEpic": 42}))
        self.assertEqual(0, self.run_setup())
        self.assertEqual(42, self.config()["errorEpic"])
        self.assertEqual([], self.fake.issues)

        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({k: v for k, v in self.config().items() if k != "errorEpic"}))
        (self.repo / "docs" / "backlog-config.local.json").write_text(json.dumps({"errorEpic": 43}))
        self.assertEqual(0, self.run_setup())
        self.assertEqual([], self.fake.issues)
        self.assertNotIn("errorEpic", self.config())

    def test_the_lowest_own_issue_with_the_exact_title_is_reused_open_or_closed(self):
        self.fake.add_issue(self.TITLE, state="closed")
        later = self.fake.add_issue(self.TITLE, state="open")
        self.assertEqual(0, self.run_setup())
        self.assertEqual(self.fake.issues[0]["number"], self.config()["errorEpic"])
        self.assertEqual(["closed", "open"], [i["state"] for i in self.fake.issues])
        self.assertNotEqual(later, self.config()["errorEpic"])
        self.assertEqual(2, len(self.fake.issues))
        self.assertIsNone(self.queued_card(self.fake.issues[0]["number"]))

    def test_an_epic_with_the_old_title_is_reused_and_maintain_writes_the_key(self):
        old = self.fake.add_issue(backlog_setup.OLD_ERROR_EPIC_TITLE)
        self.assertEqual(0, self.run_setup())
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({k: v for k, v in self.config().items() if k != "errorEpic"}))
        self.assertEqual(("acme/widgets", old), backlog_setup.ensure_error_epic(self.repo, backlog_setup.Api(self.fake.runner), self.lines.append))
        self.assertEqual(old, self.config()["errorEpic"])
        self.assertEqual(1, len(self.fake.issues))

    def test_an_outsiders_issue_or_a_pull_request_with_the_title_is_not_reused(self):
        for name, extra in (("outsider", {"association": "NONE"}), ("pull request", {"pull_request": {}})):
            with self.subTest(name):
                self.setUp()
                other = self.fake.add_issue(self.TITLE, **extra)
                self.assertEqual(0, self.run_setup())
                self.assertNotEqual(other, self.config()["errorEpic"])
                self.assertEqual(2, len(self.fake.issues))
                self.assertEqual("open", self.fake.issues[0]["state"])

    def test_a_hand_made_open_epic_is_named_and_no_second_one_is_created(self):
        epic = self.fake.add_issue("Epic: Bugs to fix", body=self.HAND_BODY)
        self.assertEqual(0, self.run_setup())
        self.assertNotIn("errorEpic", self.config())
        self.assertEqual(1, len(self.fake.issues))
        self.assertEqual(1, self.text.count(f"#{epic}"))
        self.assertIn("docs/backlog-config.json", self.text)

    def test_an_outsiders_or_closed_hand_made_epic_is_not_named(self):
        self.fake.add_issue("Epic: Defects", association="NONE", body=self.HAND_BODY)
        self.fake.add_issue("Epic: Errors", state="closed", body=self.HAND_BODY)
        self.assertEqual(0, self.run_setup())
        self.assertEqual(3, len(self.fake.issues))
        self.assertIn("errorEpic", self.config())

    def test_a_github_that_refuses_writes_no_key_creates_nothing_and_says_why(self):
        rows = (("push", False, ("cannot push to acme/widgets",)),
                ("rest_fails", True, ("did not set up the error epic", "Run backlog-setup again")),
                ("create_fails", True, ("did not set up the error epic",)))
        for flag, value, said in rows:
            with self.subTest(flag):
                self.setUp()
                setattr(self.fake, flag, value)
                self.assertEqual(0, self.run_setup())
                self.assertEqual([], self.fake.issues)
                self.assertNotIn("errorEpic", self.config())
                for line in said:
                    self.assertIn(line, self.text)

    def test_a_dry_run_with_an_existing_epic_names_its_number(self):
        number = self.fake.add_issue(self.TITLE)
        self.assertEqual(0, self.run_setup(apply=False))
        self.assertIn(f"errorEpic #{number}", self.text)
        self.assertEqual(1, len(self.fake.issues))

    def test_a_held_card_send_stays_queued_and_setup_succeeds(self):
        with mock.patch.object(batch_project.gh_budget, "refusal", side_effect=lambda resource="": "" if resource else "GitHub's rate limit was hit"):
            self.assertEqual(0, self.run_setup())
        number = self.config()["errorEpic"]
        queued = json.loads((batch_project.gh_budget.home() / "gh-project-queue.json").read_text())
        self.assertEqual([number], [i["number"] for job in queued for i in job["issues"]])
        self.assertIn("is queued", self.text)

