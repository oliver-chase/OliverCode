import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))

import screens
from lib import model

FIXTURE = Path(__file__).parent / "fixtures" / "screens-app"
SERVE = ["python3", "-m", "http.server", "{port}", "--bind", "127.0.0.1", "--directory", str(FIXTURE)]

def _sealed_inside():
    """True when this run is already inside a sandbox-exec, which cannot run inside itself."""
    return os.environ.get(model.SEALED_ENV) == "1" or sys.platform == "darwin" and subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "true"], capture_output=True).returncode != 0


FORM = "<form id={0}><input name={0}> {1}</form>"
HEAD = ("<body><script>var d=(f,v)=>{f.value=v;delete localStorage[f.name]};onload=()=>{for(const i of document.querySelectorAll('input'))i.value=localStorage[i.name]||''};"
             "addEventListener('input',e=>{if(e.target.name!='leaving-loses')localStorage[e.target.name]=e.target.value})</script>")
PAGES = {  # each form is told apart by its id; every form but `leaving-loses` keeps a draft in localStorage and puts it back on load
    "forms": HEAD + "".join(
        FORM.format(n, b) for n, b in (
            ("cancel-loses", "<button type=button onclick=\"d(this.form[0],'')\">Cancel</button>"),
            ("escape-loses", "<script>addEventListener('keydown',e=>{if(e.key=='Escape')d(document.forms['escape-loses'][0],'')})</script>"),
            ("outside-loses", "<script>addEventListener('click',e=>{if(!document.forms['outside-loses'].contains(e.target))d(document.forms['outside-loses'][0],'')})</script>"),
            ("leaving-loses", ""),
            ("drafts", ""))) + "<input type=search name=leaving-loses>",  # a search field is emptied by a reload and is not a form that loses text
    "warns": HEAD + FORM.format("warns", "<button type=button onclick=\"confirm('Discard?')\">Cancel</button><script>addEventListener('keydown',e=>{if(e.key=='Escape')confirm('Discard?')});"
                      "addEventListener('click',e=>{if(!document.forms.warns.contains(e.target))confirm('Discard?')});addEventListener('beforeunload',e=>e.preventDefault())</script>"),  # on its own page, since it asks whatever is left
    "save": "<body><form id=notes><input name=note><button type=button onclick=\"fetch('/save',{method:'POST',body:this.form.note.value}).then(()=>list.textContent='Saved')\">Save</button></form><ul id=list></ul>"
            "<script>fetch('/notes').then(r=>r.text()).then(t=>list.textContent=t)</script>",
}
PAGES["says"] = PAGES["save"].replace("'Saved')", "'Saved',()=>list.textContent='Save failed')")
PAGES["fragile"] = PAGES["says"].replace("list.textContent=t)</script>", "{if(!/^[a-z0-9]*$/.test(t))throw Error('bad data');list.textContent=t})</script>")
SERVER = "PAGES = " + repr(PAGES) + """
import http.server, os, sys
mode, saved, KEEPS = sys.argv[2], [], ("keep", "says", "fragile")
path = os.path.join(os.environ["SCREENS_DATA"], "notes.txt")
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, body, kind):
        self.send_response(200); self.send_header("Content-Type", kind); self.end_headers(); self.wfile.write(body.encode())
    def do_GET(self):
        if self.path == "/notes": self.reply(open(path).read() if mode in KEEPS and os.path.exists(path) else "".join(saved), "text/plain")
        else: self.reply(PAGES[mode if mode in PAGES else "save"], "text/html")
    def do_POST(self):
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if mode in KEEPS: open(path, "a").write(text)
        else: saved.append(text)
        if mode == "memory": open(os.path.join(os.environ["SCREENS_DATA"], "log.txt"), "a").write("saved\\n")
        self.reply("ok", "text/plain")
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""

QUIRKS = """
import http.server, json, os, sys, threading, time
port, mode = int(sys.argv[1]), sys.argv[2]
data, born = os.environ["SCREENS_DATA"], time.time()
notes, flag = os.path.join(data, "notes.json"), os.path.join(data, "quit.flag")
if os.path.exists(flag): sys.exit(1)
if os.path.exists(notes):
    held = open(notes, "rb").read()
    try: json.loads(held)
    except ValueError:
        if mode != "loses": open(notes + ".bak", "wb").write(held)
        open(notes, "w").write("[]")
else: open(notes, "w").write("[]")
BODY = b"<body><button onclick=\\"fetch('/quit')\\">Quit</button><button>Other</button>" if mode == "quits" else b"<body><button onclick=\\"this.title='pressed'\\">Go</button>"
class H(http.server.BaseHTTPRequestHandler):
    pages = 0
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/quit":
            open(flag, "w").close(); threading.Timer(0.3, lambda: os._exit(0)).start()
        if mode == "stops" and self.path == "/" and "Chrome" in self.headers.get("User-Agent", ""):
            H.pages += 1  # the first page is the load, the second a reload
            if H.pages == 2: threading.Timer(3, lambda: os._exit(0)).start()
        code = 403 if mode == "slow" and time.time() - born < 2 else 404 if mode == "error" else 200
        self.send_response(code); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(BODY)
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def _quirk(mode):
    """The start command of the app that QUIRKS makes act as `mode`."""
    return ["python3", "-c", QUIRKS, "{port}", mode]


WHY_NOT = "skipped inside a sealed run" if _sealed_inside() else "" if any(shutil.which(c) for c in screens.CHROMES) else "no Chrome"


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _page_server(html):
    """The start command of a server that answers every request with `html`."""
    return ["python3", "-c", "import http.server as h,sys;S=" + repr(html) + "\nclass H(h.BaseHTTPRequestHandler):\n def do_GET(s):\n  s.send_response(200);s.send_header('Content-Type','text/html');s.end_headers();s.wfile.write(S.encode())\nh.HTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()", "{port}"]


class OpenTests(unittest.TestCase):
    def setUp(self):
        if WHY_NOT:
            print(f"test_screens: {WHY_NOT}", file=sys.stderr)
    def test_start_refuses_outside_and_stop_leaves_nothing(self):
        if WHY_NOT:
            return
        app = screens.start_app(".", SERVE)
        pids = [p.pid for p in app.procs]
        try:
            screens._ready(app)
            title = app.send("Runtime.evaluate", {"expression": "document.title"})["result"]["value"]
            self.assertEqual(title, "Sample app")
            self.assertTrue(app.send("Page.navigate", {"url": "http://192.0.2.1/"}).get("errorText"))
            self.assertTrue((app.base / "profile").is_dir())
        finally:
            screens.stop_app(app)
        self.assertFalse(app.base.exists())
        self.assertFalse(any(alive(p) for p in pids))
        app = screens.start_app(".", _quirk("slow"))  # 403 for 2 seconds after each start
        try:
            app.restart()
            self.assertEqual(app.status(), 200)
        finally:
            screens.stop_app(app)
        with mock.patch.object(screens, "WAIT", 3):
            app = screens.start_app(".", _quirk("error"))
            try:
                self.assertEqual((app.known, [n for n in app.notes if "404" in n] != []), ([404], True))
                app.restart()  # a later start takes that answer at once
                self.assertEqual(app.status(), 404)
            finally:
                screens.stop_app(app)

    def test_not_opened_says_why_and_leaves_no_folder(self):
        if WHY_NOT:
            return
        with self.assertRaisesRegex(screens.AppNotOpened, "App not opened: no `screenApp`"):
            screens.start_app(".", [])
        before = set(Path(os.environ.get("TMPDIR", "/tmp")).glob("screens-*"))
        with self.assertRaisesRegex(screens.AppNotOpened, "App not opened: .*exited 3"):
            screens.start_app(".", ["sh", "-c", "exit 3"])
        self.assertEqual(set(Path(os.environ.get("TMPDIR", "/tmp")).glob("screens-*")), before)

    def test_presses_name_dead_and_error_not_clean_and_count_unpressed(self):
        bodies = ["Controls: Export button downloads a file, Save button saves the name, Cancel button closes the screen\nScreens: mockups/a.png"]
        effects = [{"screen": "/", "control": c, "effect": e} for c, e in (("Export", "change"), ("Save", "change"), ("Cancel", ""), ("Help", "dialog"))]
        wrong, bare = screens._wrong_lines(effects, screens._clauses(bodies))  # a control that differs from its line is named, one with none is listed
        self.assertEqual([(w["control"], w["what"]) for w in wrong],
                         [("Export", "line `Export button downloads a file`, effect change"), ("Cancel", "line `Cancel button closes the screen`, effect none")])
        self.assertEqual(bare, ["Help"])
        rec = {"opened": True, "gap": "", "screens": ["/"], "pressed": 1, "left": ["Later"], "wrong": [], "no_line": ["Help"], "comparison": "`cmp` exited 1:\nbox moved"}
        for part in ("Nothing wrong found.", "Left unpressed: `Later`.", "No line: `Help`.", "Drawing comparison: did not pass: `cmp` exited 1"):
            self.assertIn(part, screens.table(rec))
        self.assertIn("App not opened", screens.table(screens.audit(os.devnull)))  # a repo with no app
        with tempfile.TemporaryDirectory() as tmp:
            rows = Path(tmp) / "rows.json"
            grown = screens._grown(rows, b'[{"a": 1}]')
            self.assertTrue(len(grown) > screens.LARGE and isinstance(json.loads(grown), list))
            grown = screens._grown(rows, b'{"a": 1}')
            self.assertTrue(len(grown) > screens.LARGE and isinstance(json.loads(grown), dict))
            self.assertTrue(len(screens._grown(Path(tmp) / "x.txt", b"abc")) > screens.LARGE)
        with mock.patch.object(screens, "CHROMES", []), mock.patch.object(screens, "app_command", return_value=["app"]):
            self.assertIn("install Chrome", screens.audit(os.devnull)["gap"])
        if WHY_NOT:
            return
        app = screens.start_app(".", SERVE)
        try:
            found = screens.press_controls(app)
            self.assertEqual([(d["screen"], d["control"]) for d in found["dead"]], [("/", "Does nothing")])
            self.assertEqual([(d["screen"], d["control"]) for d in found["errors"]], [("/", "Export")])
            self.assertEqual((found["pressed"], found["unpressed"]), (5, 0))
            left = screens.press_controls(app, limit=2)
            self.assertEqual((left["pressed"], left["unpressed"]), (2, 3))
            self.assertEqual(screens.press_controls(app, seconds=-1)["unpressed"], 5)
            self.assertEqual(screens._forms(app, seconds=-1), [])
            self.assertEqual(len(app.untried), 5)  # every control, none opened
        finally:
            screens.stop_app(app)
        late = "<body><script>setTimeout(()=>document.body.append(Object.assign(document.createElement('button'),{textContent:'Late'})),1000)</script>"
        app = screens.start_app(".", _page_server(late))
        try:
            self.assertEqual(screens.press_controls(app)["pressed"], 1)
        finally:
            screens.stop_app(app)
        pages = {"/": "<body><a href=/entry>Open entry</a> <button onclick=\"fetch('/delete',{method:'POST'})\">Delete</button>"}
        server = ("import http.server, os, sys\nPAGES = " + repr(pages) + "\npath = os.path.join(os.environ['SCREENS_DATA'], 'entry.txt')\n"
                  "if not os.path.exists(path): open(path, 'w').write('one')\n"
                  "class H(http.server.BaseHTTPRequestHandler):\n"
                  " def log_message(self, *a): pass\n"
                  " def do_POST(self):\n  os.path.exists(path) and os.remove(path)\n  self.send_response(200); self.send_header('Content-Length', '0'); self.end_headers()\n"
                  " def do_GET(self):\n  body = PAGES.get(self.path) or ('<body><button>Rename</button><button>Share</button>' if os.path.exists(path) else '<body><button>Create</button>')\n"
                  "  self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers(); self.wfile.write(body.encode())\n"
                  "http.server.ThreadingHTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n")
        app = screens.start_app(".", ["python3", "-c", server, "{port}"])  # Delete removes the entry that the second screen's controls need
        try:
            found = screens.press_controls(app)
            self.assertEqual([(e["screen"], e["control"]) for e in found["effects"]], [("/", "Open entry"), ("/", "Delete"), ("/entry", "Rename"), ("/entry", "Share")])  # never `Create`
            self.assertEqual((found["left"], found["later"], (app.data / "entry.txt").read_text()), ([], ["/entry"], "one"))  # the starting file is back
        finally:
            screens.stop_app(app)
        later = ("<body><button id=n onclick=\"location.hash='two'\">Next</button><div id=b hidden><button>Second</button></div>"
                 "<script>onhashchange=()=>{b.hidden=false;n.hidden=true}</script>")
        app = screens.start_app(".", _page_server(later))
        try:
            found = screens.press_controls(app)
            self.assertEqual([(e["screen"], e["control"]) for e in found["effects"]], [("/", "Next"), ("/#two", "Second")])
            self.assertEqual(screens.press_controls(app, limit=1)["left"], ["Second on /#two (limit)"])  # named with its screen
        finally:
            screens.stop_app(app)
        dialogs = ("<body><button onclick=a.showModal()>Open A</button><button onclick=b.showModal()>Open B</button>"
                   "<dialog id=a aria-label=Alpha><button>Save</button></dialog><dialog id=b aria-label=Beta><button>Save</button></dialog>")
        app = screens.start_app(".", _page_server(dialogs))
        try:
            found = screens.press_controls(app)
            self.assertEqual(sorted(e["screen"] for e in found["effects"] if e["control"] == "Save"), ["/ (dialog Alpha)", "/ (dialog Beta)"])
        finally:
            screens.stop_app(app)
        app = screens.start_app(".", _quirk("stops"))
        try:
            self.assertTrue(screens._reload_check(app))
            pid = app.procs[0].pid
            screens._load(app)
            self.assertNotEqual(app.procs[0].pid, pid)
            self.assertIsNone(app.procs[0].poll())
        finally:
            screens.stop_app(app)
        with mock.patch.object(screens, "app_command", return_value=_quirk("stops")), mock.patch.object(screens.agent_loop, "sandbox_check_command", return_value=""):
            rec = screens.audit(".")
        self.assertEqual([w["what"] for w in rec["wrong"]], ["the app stopped after a reload"])
        self.assertEqual(rec["unfinished"], [])
        with mock.patch.object(screens, "app_command", return_value=_quirk("quits")), mock.patch.object(screens.agent_loop, "sandbox_check_command", return_value=""):
            rec = screens.audit(".")
        self.assertEqual(rec["pressed"], 1)  # `Quit` was pressed, then the app would not start again for `Other`
        self.assertEqual(len(rec["unfinished"]), 4)
        self.assertRegex(rec["unfinished"][0], "^pressing controls: did not finish, App not opened: ")
        self.assertIn("layout and pop-ups: not run", rec["unfinished"][3])
        text = screens.table(rec)
        self.assertIn("Did not finish: pressing controls", text)
        self.assertNotIn("Nothing wrong found.", text)

    def test_a_probe_past_its_limit_is_counted_and_named_in_not_checked(self):
        found = {"screens": ["/"], "later": [], "skipped": 0, "notes": [], "pressed": 5, "left": [], "effects": [], "dead": [], "errors": []}
        kept, broke = {"left": 3, "lost": [], "not_checked": []}, {"left": 0, "lost": [], "not_checked": []}
        look = {"left": 2, "faults": [], "unreached": [], "sizes": {}, "parts": {}, "popups": {}, "not_checked": []}
        app = mock.MagicMock(untried=[], notes=["the address answered 404 for 30 seconds"])
        with mock.patch.object(screens, "_reload_check", return_value=False), mock.patch.object(screens, "app_command", return_value=["app"]), mock.patch.object(screens, "_chrome", return_value="chrome"), \
                mock.patch.object(screens, "start_app", return_value=app), mock.patch.object(screens, "stop_app"), \
                mock.patch.object(screens, "press_controls", return_value=found), mock.patch.object(screens, "probe_text_survival", return_value=kept), \
                mock.patch.object(screens, "probe_failure_states", return_value=broke), mock.patch.object(screens, "probe_layout", return_value=look), \
                mock.patch.object(screens.agent_loop, "sandbox_check_command", return_value=""):
            rec = screens.audit(os.devnull)
        self.assertIn("Not checked: 3 form exits and saves not run (limits); 2 pop-up controls not run (limits); the address answered 404 for 30 seconds.", screens.table(rec))
        if WHY_NOT:
            return
        app = screens.start_app(".", _page_server("<body><button>A</button><button>B</button><button>C</button>"))
        try:
            self.assertEqual(screens.probe_failure_states(app, limit=1)["left"], 2)  # the two controls past the limit
            with mock.patch.object(screens, "MAX_PRESSES", 1):
                self.assertEqual(screens.probe_layout(app)["left"], 2)
        finally:
            screens.stop_app(app)

    def test_a_control_that_opens_the_page_dialog_is_not_wrong(self):
        if WHY_NOT:
            return
        page = ("<body><button onclick=\"d.showModal()\">Ask</button><dialog id=d>Sure?</dialog>"
                "<button onclick=\"document.body.append(Object.assign(document.createElement('div'),{role:'dialog',textContent:'Sure?'}))\">Open</button>")
        app = screens.start_app(".", _page_server(page))
        try:
            done = screens.press_controls(app)
        finally:
            screens.stop_app(app)
        self.assertEqual({e["control"]: e["effect"] for e in done["effects"]}, {"Ask": "dialog", "Open": "dialog"})
        self.assertEqual(screens._wrong_lines(done["effects"], ["Ask button asks to confirm", "Open button asks to confirm"]), ([], []))

    def test_a_file_picker_and_a_link_to_the_place_shown_are_not_dead(self):
        if WHY_NOT:
            return
        page = ("<body><script>history.replaceState(null, '', '#main')</script><a href='#main'>Skip</a> <a href='#gone'>Missing</a> <button>Dead</button> <main id=main></main>"
                "<button onclick=\"const f = document.createElement('input'); f.type = 'file'; f.click()\">Import</button>")  # the address already holds the skip link's target
        app = screens.start_app(".", _page_server(page))
        try:
            found = screens.press_controls(app)
        finally:
            screens.stop_app(app)
        self.assertEqual(sorted((d["screen"], d["control"]) for d in found["dead"]), [("/#gone", "Dead"), ("/#gone", "Missing"), ("/#main", "Dead")])

    def test_a_control_gone_before_its_press_is_named_not_pressed(self):
        def page(app, expression):  # Export is read, then gone when it is pressed; Cancel is the one left after it
            if expression == screens.BLANK_JS:
                return False
            if expression.endswith("(0, false)"):
                return {"total": 2, "screen": "/", "control": "Export", "names": ["Export", "Cancel"]}
            if expression.endswith("(0, true)"):
                return {"total": 1}
            if expression.endswith("(1, true)"):
                return {"screen": "/", "control": "Cancel", "effect": "", "errors": []}
            return {"total": 1}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(screens, "_load"), mock.patch.object(screens, "_page", side_effect=page):
            app = mock.MagicMock(forms=[], data=Path(tmp))
            broke = screens.probe_failure_states(app)
        self.assertIn("`Export` with no connection: not pressed, no control was there", broke["not_checked"])
        self.assertEqual(broke["lost"], [])

    def test_a_control_is_matched_to_a_line_by_whole_word(self):
        wrong, bare = screens._wrong_lines([{"screen": "/", "control": "Add", "effect": ""}], ["Addresses panel shows the list"])
        self.assertEqual((wrong, bare), ([], ["Add"]))

    def test_lost_text_unkept_saves_failed_saves_and_hard_data_are_named_and_safe_forms_are_not(self):
        if WHY_NOT:
            return

        def probe(mode):
            app = screens.start_app(".", ["python3", "-c", SERVER, "{port}", mode])
            try:
                return screens.probe_text_survival(app)
            finally:
                screens.stop_app(app)

        forms = probe("forms")  # `drafts` keeps a draft, so it is not named
        self.assertEqual(sorted((d["form"], d["what"]) for d in forms["lost"]),
                         [("cancel-loses", "typed text lost on Cancel"), ("escape-loses", "typed text lost on Escape"), ("leaving-loses", "typed text lost on closing the window"),
                          ("leaving-loses", "typed text lost on the reload shortcut"), ("outside-loses", "typed text lost on a click outside")])
        warns = probe("warns")  # asks first each way, and its open dialog does not stop the next load
        self.assertEqual((warns["probed"], [d for d in warns["lost"] if d["what"].startswith("typed")]), (5, []))
        saved = lambda found: [(d["form"], d["what"]) for d in found["lost"] if d["what"].startswith("saved")]
        self.assertEqual((saved(probe("keep")), saved(probe("memory"))), ([], [("notes", "saved text lost after a restart")]))
        ignores = probe("ignore")  # an app that ignores SCREENS_DATA cannot have its restart judged
        self.assertEqual((saved(ignores), len(ignores["not_checked"])), ([], 1))
        self.assertIn("Not checked: `notes` after a restart", screens.table({"opened": True, "gap": "", "screens": [], "pressed": 0, "left": [], "wrong": [], "no_line": [],
                                                                             "not_checked": ignores["not_checked"], "comparison": ""}))

        def broken(mode):
            app = screens.start_app(".", ["python3", "-c", SERVER, "{port}", mode])
            try:
                screens.probe_text_survival(app)  # writes the app's data
                held = lambda: {p.name: p.read_bytes() for p in app.data.rglob("*") if p.is_file()}
                before = held()
                found = screens.probe_failure_states(app)
                self.assertEqual(held(), before)  # the app's own data is as it was
                return found
            finally:
                screens.stop_app(app)

        named = lambda found: sorted((d["form"], d["what"]) for d in found["lost"])
        self.assertEqual([f for f, _ in named(broken("keep"))], ["no connection", "notes"])  # a save that only fails: silent, and a page error with no connection
        self.assertEqual(named(broken("says")), [])  # a save that fails with a message is not named
        fragile = named(broken("fragile"))
        self.assertEqual([f for f, _ in fragile], ["damaged data"])
        self.assertIn("bad data", fragile[0][1])
        ignores = broken("ignore")  # an app that keeps no data cannot be put into the hard states
        self.assertEqual(len(ignores["not_checked"]), 1)
        for mode, lost in (("copies", []), ("loses", ["damaged data", "very large data"])):
            app = screens.start_app(".", _quirk(mode))
            wal = app.data / "notes.db-wal"
            try:
                wal.write_bytes(b"scratch")
                result = {"probed": 0, "left": 0, "lost": [], "not_checked": []}
                screens._hard_data(app, result)
                self.assertEqual([d["form"] for d in result["lost"] if "rewrote" in d["what"]], lost)
                self.assertEqual((wal.read_bytes(), (app.data / "notes.json").read_bytes(), sorted(p.name for p in app.data.iterdir())), (b"scratch", b"[]", ["notes.db-wal", "notes.json"]))
            finally:
                screens.stop_app(app)

    def test_layout_faults_are_named_once_and_a_scrolling_box_is_not(self):
        rows = {"over": 0, "who": [], "ids": [["twice", 2]], "sizes": {}, "parts": {}, "popups": []}
        self.assertEqual(screens._measured({**rows, "over": 240, "who": ["div#wide"]}, 360, True),
                         [("div#wide", "runs 240 px past the screen edge at 360 wide"), ("#twice", "id used 2 times, at 360 wide")])
        self.assertEqual(screens._measured(rows, 768, False), [])  # a table in its own scrolling box leaves the page as wide as the screen
        look = {"sizes": {"16px": 9, "12px": 2}, "parts": {"button": {"16px|red": 3, "16px|blue": 1}, "link": {"16px|red": 2}},
                "popups": {"16px|#fff|0px|4px": ["Edit"], "16px|#fff|0px|8px": ["Delete"]}}
        self.assertEqual(screens._design(look), ["font sizes in use: 12px x2, 16px x9", "buttons drawn 2 ways, used 3, 1 times, differing in color",
                                                 "pop-ups differ in corner radius, 2 looks: `Edit`; `Delete`"])
        if WHY_NOT:
            return
        app = screens.start_app(".", SERVE)
        try:
            found = screens.probe_layout(app)
        finally:
            screens.stop_app(app)
        self.assertEqual([f["control"] for f in found["faults"]], ["div#wide", "#twice"])  # at 360 wide only, in light and dark alike
        self.assertRegex(found["faults"][0]["what"], r"^runs \d+ px past the screen edge at 360 wide$")
        self.assertEqual(found["faults"][1]["what"], "id used 2 times, at 360 wide")
        self.assertEqual([u["control"] for u in found["unreached"]], ["Clear"])
        self.assertEqual(found["not_checked"], [])
        self.assertIn("16px", found["sizes"])


if __name__ == "__main__":
    unittest.main()
