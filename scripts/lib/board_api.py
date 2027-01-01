"""The GitHub Project side of `olivercode backlog-setup`: GraphQL reads of a board, the field plan, the item snapshot, the value restore and count check, and the field writes.
Every call goes through an injectable `Api`, so the unit tests run with a fake runner and no network."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from lib import gh_budget, gitfiles, repo_state
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config
sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import check_kanban_baseline as kanban  # noqa: E402

COLORS = ["GRAY", "BLUE", "GREEN", "YELLOW", "ORANGE", "RED", "PINK", "PURPLE"]
LANE_COLORS = {"backlog": "GRAY", "ready": "BLUE", "in progress": "YELLOW", "qa": "ORANGE", "complete": "GREEN"}
# GitHub's default Status field ships Todo, In Progress and Done. These carry their items to the baseline lanes.
DEFAULT_STATUS_MAP = {"todo": "Backlog", "done": "Complete"}
FIELD_KEYS = {"status": "status", "priority": "priority", "size": "size", "work type": "workType"}
BATCH = 25


class SetupError(Exception):
    """A step that cannot continue. The message says what happened and what to do."""


def field_key(name: str) -> str:
    key = FIELD_KEYS.get(name.lower())
    if key:
        return key
    words = re.split(r"\W+", name.strip())
    return words[0].lower() + "".join(w.title() for w in words[1:])


def default_runner(args, stdin=None):
    done = gh_budget.run(args, input=stdin)
    return done.returncode, done.stdout, done.stderr


def project_url(owner_type: str, owner: str, number) -> str:
    """A Project's web address: an Organization's Projects sit under orgs/, a person's under users/ (#1884)."""
    return f"https://github.com/{'orgs' if owner_type == 'Organization' else 'users'}/{owner}/projects/{number}"


class Api:
    """GraphQL through `gh api graphql`. `runner(args, stdin) -> (returncode, stdout, stderr)`."""

    def __init__(self, runner=None):
        self.runner = runner or default_runner

    def graphql(self, query: str, **variables):
        args = ["api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            if value is None:
                continue
            args += ["-F" if isinstance(value, int) and not isinstance(value, bool) else "-f", f"{name}={value}"]
        if held := gh_budget.refusal("graphql"):
            raise SetupError(held)
        code, out, err = self.runner(args, None)
        if gh_budget.is_limit(err) or gh_budget.is_limit(out):
            gh_budget.note_limit(who="backlog-setup", resources=gh_budget.limit_resources("gh", f"{err}\n{out}"))
        try:
            data = json.loads(out) if out.strip() else {}
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, dict) and data.get("errors"):
            messages = "; ".join(e.get("message", str(e)) for e in data["errors"])
            raise SetupError(f"GitHub rejected a request: {messages}")
        if code != 0 or not isinstance(data, dict) or "data" not in data:
            raise SetupError(f"gh api graphql failed: {(err or out).strip() or 'no output'}")
        return data["data"]


# The labels the backlog skill, the audit's done check and the model route read: an issue only the owner can do, one a fleet program tracks
# elsewhere (#687), and a security fix (#1641).
LABELS = (("owner-action", "D93F0B", "Only the owner can do this: an account sign-in, a device, a purchase or a decision"),
          ("program", "5319E7", "Tracked by a fleet program on its own epic, outside this repo's audit"),
          ("security", "B60205", "Fixes a security fault, so it builds on at least Sonnet"),
          ("design", "1D76DB", "A design call, so it builds on the largest model"))


def missing_labels(api: Api, slug: str) -> list[tuple[str, str, str]]:
    """The LABELS this repo lacks. An unreadable list counts every label as missing, and creating one with --force is harmless."""
    code, out, _ = api.runner(["label", "list", "--repo", slug, "--limit", "200", "--json", "name"], None)
    try:
        have = {str(l.get("name", "")).lower() for l in json.loads(out)} if code == 0 else set()
    except (ValueError, AttributeError):
        have = set()
    return [l for l in LABELS if l[0] not in have]


def create_labels(api: Api, slug: str, labels) -> None:
    for name, color, description in labels:
        code, out, err = api.runner(["label", "create", name, "--repo", slug, "--color", color, "--description", description, "--force"], None)
        if code != 0:
            raise SetupError(f"gh could not create the label {name} in {slug}: {(err or out).strip() or 'no output'}")


def delete_on_merge(owner: str, name: str, apply: bool = False, runner=None, description: str = "") -> bool | None:
    """Whether GitHub already deletes a merged pull request's branch, turning that on first with `apply` (#2855). None when this account
    cannot see the setting. With `apply` and a `description`, an empty repository description is set to it first and a written one is left alone (#3584). Raises ValueError on a GitHub hold, a spent write budget or a failed call."""
    def call(*args) -> str:
        if why := gh_budget.refusal("rest") or ("-X" in args and gh_budget.reserve_write()):
            raise ValueError(why)
        code, out, err = (runner or default_runner)(["api", f"repos/{owner}/{name}", *args], None)
        if code:
            if gh_budget.is_limit(err):
                gh_budget.note_limit(who="delete-on-merge", resources=gh_budget.limit_resources("gh", err))
            raise ValueError(err.strip() or "gh api gave no setting")
        return out.strip()

    if apply and description and not call("--jq", ".description // empty"):
        call("-X", "PATCH", "-f", f"description={description[:350]}")
    state = call("--jq", ".delete_branch_on_merge")
    if state == "null":
        return None
    if state not in ("true", "false"):
        raise ValueError("gh api gave no setting")
    if state == "false" and apply:
        call("-X", "PATCH", "-F", "delete_branch_on_merge=true")
    return state == "true"


FIELDS_QUERY = """query($p:ID!){node(id:$p){... on ProjectV2{id title number
 owner{__typename ... on User{login} ... on Organization{login}}
 fields(first:100){nodes{__typename ... on ProjectV2FieldCommon{id name}
 ... on ProjectV2SingleSelectField{options{id name color description}}}}}}}"""

ITEMS_QUERY = """query($p:ID!,$c:String){node(id:$p){... on ProjectV2{items(first:100,after:$c){
 pageInfo{hasNextPage endCursor}
 nodes{id content{__typename ... on Issue{number title state} ... on PullRequest{number title} ... on DraftIssue{title}}
 fieldValues(first:30){nodes{... on ProjectV2ItemFieldSingleSelectValue{optionId name field{... on ProjectV2FieldCommon{id name}}}}}}}}}}"""


def read_fields(api: Api, project_id: str) -> dict:
    node = api.graphql(FIELDS_QUERY, p=project_id).get("node")
    if not node or not node.get("id"):
        raise SetupError(f"Project {project_id} cannot be read. The backlog config names a Project that does not exist "
                         "or that this account cannot open.")
    fields = []
    for f in node["fields"]["nodes"]:
        if not f or "id" not in f:
            continue
        fields.append({"id": f["id"], "name": f["name"], "type": f["__typename"], "options": f.get("options") or []})
    return {"id": node["id"], "title": node["title"], "number": node["number"],
            "owner": (node.get("owner") or {}).get("login", ""), "ownerType": (node.get("owner") or {}).get("__typename", ""),
            "fields": fields}


def read_items(api: Api, project_id: str) -> list[dict]:
    items, cursor = [], None
    while True:
        page = api.graphql(ITEMS_QUERY, p=project_id, c=cursor)["node"]["items"]
        for n in page["nodes"]:
            content = n.get("content") or {}
            values = {}
            for v in (n.get("fieldValues") or {}).get("nodes", []):
                if v and v.get("field"):
                    values[v["field"]["id"]] = {"optionId": v["optionId"], "name": v["name"]}
            items.append({"id": n["id"], "number": content.get("number"), "title": content.get("title", ""),
                          "state": content.get("state"), "values": values})
        if not page["pageInfo"]["hasNextPage"]:
            return items
        cursor = page["pageInfo"]["endCursor"]


def read_board(api: Api, project_id: str) -> dict:
    board = read_fields(api, project_id)
    board["items"] = read_items(api, project_id)
    return board


def gh_field_list(board: dict) -> dict:
    """The board's fields in the shape `gh project field-list --format json` returns, for the baseline checker."""
    return {"fields": [{"name": f["name"], "type": f["type"], "options": [{"name": o["name"]} for o in f["options"]]}
                       for f in board["fields"]]}


def plan_options(existing: list[dict], desired: list[str], mapping: dict[str, str]) -> dict:
    """Decide the final option list of one single-select field: {final, added, renamed, dropped, remap}, where `final` keeps the id of every option it carries over so item values stay attached.
    An existing option the baseline does not name is renamed or merged only for Status, and otherwise stays and is reported by the baseline check."""
    names = {d.lower(): d for d in desired}
    claimed = {o["name"].lower(): o for o in existing if o["name"].lower() in names}
    renamed, dropped, remap, extras = [], [], {}, []
    for o in existing:
        if o["name"].lower() in names:
            continue
        tl = (mapping.get(o["name"].lower()) or "").lower()
        if tl not in names:
            extras.append(o)
            continue
        remap[o["name"]] = names[tl]
        if tl in claimed:
            dropped.append(o["name"])
        else:
            claimed[tl] = o
            renamed.append((o["name"], names[tl]))
    final, added = [], []
    for i, d in enumerate(desired):
        o = claimed.get(d.lower())
        if o:
            final.append({"id": o["id"], "name": d, "color": o.get("color") or "GRAY", "description": o.get("description") or ""})
        else:
            added.append(d)
            final.append({"name": d, "color": LANE_COLORS.get(d.lower(), COLORS[i % len(COLORS)]), "description": ""})
    final += [{"id": o["id"], "name": o["name"], "color": o.get("color") or "GRAY", "description": o.get("description") or ""}
              for o in extras]
    return {"final": final, "added": added, "renamed": renamed, "dropped": dropped, "remap": remap}


def plan_board(board: dict | None, baseline: dict) -> list[dict]:
    """One entry per baseline field: {name, key, action: create|update|ok, plan, field}."""
    specs = [("Status", baseline["lanes"])]
    for name, wanted in baseline["fields"].items():
        specs.append((name, wanted))
    plans = []
    for name, desired in specs:
        field = next((f for f in board["fields"] if f["name"].lower() == name.lower()), None) if board else None
        key = field_key(name)
        if field is None or field["type"] != kanban.SINGLE_SELECT:
            plans.append({"name": name, "key": key, "action": "create", "field": None,
                          "plan": plan_options([], desired, {})})
            continue
        field_map = DEFAULT_STATUS_MAP if key == "status" else {}
        plan = plan_options(field["options"], desired, field_map)
        changed = plan["added"] or plan["renamed"] or plan["dropped"]
        plans.append({"name": field["name"], "key": key, "action": "update" if changed else "ok",
                      "field": field, "plan": plan})
    return plans


def describe_plans(plans: list[dict]) -> list[str]:
    lines = []
    for p in plans:
        pl = p["plan"]
        if p["action"] == "create":
            lines.append(f"create field {p['name']} with options {', '.join(o['name'] for o in pl['final'])}")
        elif p["action"] == "update":
            bits = ["add " + o for o in pl["added"]] + [f"rename {a} to {b}" for a, b in pl["renamed"]]
            bits += [f"merge {d} into {pl['remap'][d]}" for d in pl["dropped"]]
            lines.append(f"update field {p['name']}: " + "; ".join(bits))
    return lines


def snapshot_board(board: dict, project: dict, taken: str) -> dict:
    keys = {f["id"]: field_key(f["name"]) for f in board["fields"]
            if f["type"] == kanban.SINGLE_SELECT and field_key(f["name"]) in set(FIELD_KEYS.values())}
    items = [{"id": it["id"], "number": it["number"], "title": it["title"],
              "values": {keys[fid]: v for fid, v in it["values"].items() if fid in keys}} for it in board["items"]]
    counts: dict[str, dict[str, int]] = {}
    for it in items:
        for key, v in it["values"].items():
            by_name = counts.setdefault(key, {})
            by_name[v["name"]] = by_name.get(v["name"], 0) + 1
    return {"taken": taken, "project": project, "itemCount": len(items), "counts": counts, "items": items}


def current_values(board: dict) -> dict[str, dict[str, str]]:
    keys = {f["id"]: field_key(f["name"]) for f in board["fields"] if f["type"] == kanban.SINGLE_SELECT}
    return {it["id"]: {keys[fid]: v["name"] for fid, v in it["values"].items() if fid in keys} for it in board["items"]}


def restore_values(api: Api, board: dict, snapshot: dict, remap: dict[str, dict[str, str]]) -> int:
    """Set back every tracked value that differs from the snapshot (after the remap). Returns how many were set."""
    now = current_values(board)
    fields = {field_key(f["name"]): f for f in board["fields"] if f["type"] == kanban.SINGLE_SELECT}
    todo = []
    for it in snapshot["items"]:
        if it["id"] not in now:
            continue
        for key, v in it["values"].items():
            want = remap.get(key, {}).get(v["name"], v["name"])
            if (now[it["id"]].get(key) or "").lower() == want.lower() or key not in fields:
                continue
            option = next((o for o in fields[key]["options"] if o["name"].lower() == want.lower()), None)
            if option is None:
                raise SetupError(f"Cannot restore {key} {want} on {it['title'] or it['id']}: the option no longer exists. "
                                 "The snapshot file holds every original value.")
            todo.append((it["id"], fields[key]["id"], option["id"]))
    for start in range(0, len(todo), BATCH):
        chunk = todo[start:start + BATCH]
        body = " ".join(
            f'm{i}: updateProjectV2ItemFieldValue(input:{{projectId:{json.dumps(board["id"])},itemId:{json.dumps(item)},'
            f'fieldId:{json.dumps(field)},value:{{singleSelectOptionId:{json.dumps(opt)}}}}}){{projectV2Item{{id}}}}'
            for i, (item, field, opt) in enumerate(chunk))
        api.graphql("mutation{" + body + "}")
    return len(todo)


def count_problems(board: dict, snapshot: dict, remap: dict[str, dict[str, str]]) -> list[str]:
    """Per-option counts after the change against the snapshot's counts, carried through the remap."""
    expected: dict[str, dict[str, int]] = {}
    for key, counts in snapshot["counts"].items():
        for name, n in counts.items():
            target = remap.get(key, {}).get(name, name).lower()
            expected.setdefault(key, {})
            expected[key][target] = expected[key].get(target, 0) + n
    ids = {it["id"] for it in snapshot["items"]}
    now = current_values(board)
    actual: dict[str, dict[str, int]] = {}
    for item_id, values in now.items():
        if item_id not in ids:
            continue
        for key, name in values.items():
            if key in expected:
                actual.setdefault(key, {})
                actual[key][name.lower()] = actual[key].get(name.lower(), 0) + 1
    problems = []
    for key, counts in expected.items():
        for name in sorted(set(counts) | set(actual.get(key, {}))):
            if counts.get(name, 0) != actual.get(key, {}).get(name, 0):
                problems.append(f"{key} {name}: snapshot {counts.get(name, 0)}, board {actual.get(key, {}).get(name, 0)}")
    return problems


def _option_literal(o: dict) -> str:
    color = o.get("color") if o.get("color") in COLORS else "GRAY"
    parts = ([f"id:{json.dumps(o['id'])}"] if o.get("id") else [])
    parts += [f"name:{json.dumps(o['name'])}", f"color:{color}", f"description:{json.dumps(o.get('description') or '')}"]
    return "{" + ",".join(parts) + "}"


def update_field(api: Api, field_id: str, options: list[dict]) -> None:
    api.graphql("mutation{updateProjectV2Field(input:{fieldId:%s,singleSelectOptions:[%s]}){projectV2Field{"
                "... on ProjectV2SingleSelectField{id}}}}" % (json.dumps(field_id), ",".join(_option_literal(o) for o in options)))


def create_field(api: Api, project_id: str, name: str, options: list[dict]) -> None:
    api.graphql("mutation{createProjectV2Field(input:{projectId:%s,dataType:SINGLE_SELECT,name:%s,singleSelectOptions:[%s]}){"
                "projectV2Field{... on ProjectV2SingleSelectField{id}}}}"
                % (json.dumps(project_id), json.dumps(name), ",".join(_option_literal({**o, "id": None}) for o in options)))


def origin_owner_name(target: Path) -> tuple[str, str] | None:
    found = repo_state.origin(target, timeout=30, any_host=True)
    return tuple(found.split("/")) if found else None


def file_story(slug: str, root: Path, title: str, body: str, gh, status: str = "Ready", fields: dict | None = None) -> int | None:
    """Create the issue over REST and set its card's status (Ready unless told otherwise) and any other FIELDS. Returns its number, or None when it was not created.
    A body that fails check_body for a new story goes on Backlog with one stderr line naming each missing part, so the fault it reports is kept."""
    from check_story_format import check_body  # noqa: PLC0415 -- it loads modules that import this one
    if missing := check_body(body, new=True):
        status = "Backlog"
        print(f"Story \"{title}\" is filed on Backlog because its body lacks: {'; '.join(part for part, _ in missing)}.", file=sys.stderr)
    done = gh(["-X", "POST", f"repos/{slug}/issues", "-f", f"title={title}", "-f", f"body={body}"])
    try:
        n = int(json.loads(done.stdout)["number"]) if done.returncode == 0 else None
    except (ValueError, KeyError, TypeError):
        return None
    if n:
        import batch_project  # noqa: PLC0415 -- it loads check_story_format, which loads the modules that import this one
        cfg = backlog_config(root)
        batch_project.with_queue(lambda q: (None, q + [{"cfg": cfg, "issues": [{"number": n, "fields": {"status": status, **(fields or {})}}]}]))
    return n


def gh_api(args, lane: str = ""):
    """One `gh api` call through gh_budget.run. A write is recorded in `lane`, else the environment's, and never refused."""
    return gh_budget.run(["api", *args], lane)


def gh_text(*args: str) -> str | None:
    """The output of one `gh api` REST call, which spends no GraphQL points; None when it fails or cannot run. A write is recorded, never refused."""
    try:
        done = gh_api(list(args))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def epic_state(slug: str, epic: int, gh=gh_api) -> str:
    """'open' or 'closed' as GitHub reports the epic, 'deleted' on HTTP 404 or 410, else 'unreadable' (a hold or a failed read)."""
    done = gh([f"repos/{slug}/issues/{epic}"])
    if done.returncode:
        return "deleted" if any(code in str(done.stderr or "") for code in ("HTTP 404", "HTTP 410")) else "unreadable"
    try:
        state = json.loads(done.stdout).get("state")
    except (ValueError, AttributeError):
        return "unreadable"
    return state if state in ("open", "closed") else "unreadable"


def refused(slug: str, where: Path, gh, asked: dict) -> bool:
    """True when OliverCode sends no issue or comment to SLUG for checkout WHERE (log_action.write_refusal). ASKED keeps each answer, so
    one run reads a repo once and says why once, on stderr, which the daily job keeps."""
    from log_action import write_refusal  # noqa: PLC0415
    if (slug, where) not in asked:
        asked[slug, where] = why = write_refusal(slug, where, gh)
        if why:
            config = where / (LOCAL_BACKLOG_CONFIG if (where / LOCAL_BACKLOG_CONFIG).is_file() else BACKLOG_CONFIG)
            print(f"No issue or comment is sent to {slug} for {config}: {why}.", file=sys.stderr)
    return bool(asked[slug, where])


def epic_of(where: Path, root: Path, gh=gh_api, *, asked: dict) -> tuple[str, int, str] | None:
    """(repo slug, error epic, state) a story files under: ROOT's own repo, or the origin of the user's OliverCode checkout for a fault in
    OliverCode's code. The state is epic_state's, or 'refused' when nothing may be written there. None when no epic is named."""
    cfg = backlog_config(where)
    epic = cfg.get("errorEpic")
    slug = gitfiles.origin_of(where) if where != root else f"{cfg['repoOwner']}/{cfg['repoName']}"
    if not (slug and isinstance(epic, int)):
        return None
    state = "refused" if refused(slug, where, gh, asked) else epic_state(slug, int(epic), gh)
    return slug, int(epic), state
