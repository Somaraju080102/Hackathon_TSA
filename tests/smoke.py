"""End-to-end check of the ServiceNow -> Confluence sync against fake servers (no real accounts needed).
Run from the repo root:  python -m tests.smoke
Data Center mode:        CONF_AUTH_MODE=datacenter python -m tests.smoke
"""
import logging
import os
import tempfile
import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import uvicorn

MODE = os.environ.get("CONF_AUTH_MODE", "cloud")
CONF_URL = "http://127.0.0.1:8099" + ("" if MODE == "datacenter" else "/wiki")

os.environ.update(
    CONF_AUTH_MODE=MODE, CONF_URL=CONF_URL, CONF_EMAIL="a@b.c", CONF_TOKEN="x",
    CONF_SPACE="T", CONF_PARENT_ID="1",
    SN_URL="http://127.0.0.1:8098", SN_USER="sync.user", SN_PASS="test-pass", SERVICENOW_ASSIGNMENT_GROUP="App Support",
    SYNC_API_KEY="test-key", SHIFT_TZ="Asia/Kolkata",
    SHIFT_HOURS="Morning=06-14,Afternoon=14-22,Night=22-06",    # the hours these checks were written for
    PYTHON_DOTENV_DISABLED="1",     # keep your real .env out of the tests
    DRAFT_DIR=tempfile.mkdtemp(), AUTO_DRAFT="0", SN_WRITEBACK="0",
    ROSTER_FILE=os.path.join(tempfile.mkdtemp(), "roster.json"),
)
for name in ("SN_MOCK", "SN_GROUP", "APP_PASSWORD", "SN_TZ", "SN_RCA_FIELD", "SN_FIX_FIELD", "ROSTER_URL",
             "TEAMS_FILE", "TEAMS_CHANNEL_LINK", "TEAMS_TENANT_ID", "TEAMS_CLIENT_ID", "TEAMS_CLIENT_SECRET",
             "TEAMS_TEAM_ID", "TEAMS_CHANNEL_ID", "HISTORY_SAMPLE"):
    os.environ.pop(name, None)


class Grab(logging.Handler):
    """Keeps the app's log lines so tests can check counts are logged and secrets are not."""
    lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


logging.getLogger("handover").addHandler(Grab())
logging.getLogger("handover").setLevel(logging.INFO)

from tests import fake_confluence as fc            # noqa: E402
from tests import fake_servicenow as fsn           # noqa: E402

for appl, port in ((fc.app, 8099), (fsn.app, 8098)):
    threading.Thread(target=lambda a=appl, p=port: uvicorn.run(a, port=p, log_level="error"), daemon=True).start()
time.sleep(1.5)

from fastapi.testclient import TestClient          # noqa: E402
from app import confluence as cf, servicenow as sn, sync  # noqa: E402
from app.main import app                           # noqa: E402

c = TestClient(app, client=("127.0.0.1", 50000))      # a browser on this computer
KEY = {"X-API-Key": "test-key"}
DAY = "2026-12-16"


def ok(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        raise SystemExit(1)


def inc(num, pri, desc, ci, who, state="In Progress", rca="", fix="", active=True, group="App Support"):
    return {"number": num, "priority": pri, "state": state, "short_description": desc, "cmdb_ci": ci,
            "assigned_to": who, "close_code": rca, "close_notes": fix, "active": active, "group": group}


def sections(body, shift):
    """{section title: html} for one shift of a rendered page."""
    part = body.split(f"<h2>{shift}</h2>")[1].split("<h2>")[0]
    out = {}
    for chunk in part.split("<h3>")[1:]:
        title, _, rest = chunk.partition("</h3>")
        out[title.split(" (")[0]] = rest
    return out


def saved(shift, day=DAY):
    data = cf.load_day(date.fromisoformat(day))
    return {r["incident"]: r for r in (data["shifts"][shift] or [])}


def put(day, shift, rows, version=None):
    """Save like the browser does: with the version it got when it loaded the shift."""
    if version is None:
        version = c.get(f"/shift/{day}/{shift}").json()["version"]
    return c.put(f"/shift/{day}/{shift}", json={"rows": rows, "version": version})


# ---- shift windows
s, e = sync.shift_window(date(2026, 12, 16), "Night")
ok("night shift ends next morning", (s.day, s.hour, e.day, e.hour) == (16, 22, 17, 6))
s, e = sync.shift_window(date(2026, 12, 16), "Morning")
ok("morning shift 06-14 IST", (s.hour, e.hour, str(s.utcoffset())) == (6, 14, "5:30:00"))

# ---- ServiceNow data for the Morning shift
fsn.INCIDENTS[:] = [
    inc("INC0010101", "1 - Critical", "Portal login timeouts", "Member Portal", "Soma"),
    inc("INC0010102", "2 - High", "Claims API slow", "Claims API", "Ravi Kumar"),
    inc("INC0010103", "3 - Moderate", "Disk 88 percent", "", None),   # ServiceNow sent null assigned_to
    inc("INC0010104", "3 - Moderate", "Batch late", "Batch Scheduler", "Soma", state="Resolved",
        rca="Upstream file late", fix="Re-ran batch", active=False),
    inc("INC0010105", "4 - Low", "Grafana panel empty", "Grafana", "Anita Rao", state="Resolved", active=False),
]

ok("index page served", c.get("/").status_code == 200)
ok("sync without API key -> 401", c.post(f"/sync/{DAY}/Morning").status_code == 401)
ok("bad shift name -> 422", c.post(f"/sync/{DAY}/Evening", headers=KEY).status_code == 422)

r = c.post(f"/sync/{DAY}/Morning", headers=KEY)
ok("first sync succeeds", r.status_code == 200)
j = r.json()
ok("5 incidents pulled and added", j["pulled"] == 5 and len(j["added"]) == 5)
ok("page url returned", j["page_url"].startswith(CONF_URL + "/spaces/"))
rows = saved("Morning")
ok("resolved with notes -> resolved row", rows["INC0010104"]["state"] == "resolved"
   and rows["INC0010104"]["root_cause"] == "Upstream file late")
ok("resolved without notes -> open + flagged", rows["INC0010105"]["state"] == "open"
   and sync.FLAG in rows["INC0010105"]["status"] and "INC0010105" in j["flagged"])
ok("blank CI / assignee filled", rows["INC0010103"]["ci"] == sync.NO_CI
   and rows["INC0010103"]["assignee"] == sync.NO_ASSIGNEE)
ok("ServiceNow state stored", rows["INC0010101"]["sn_state"] == fsn.INCIDENTS[0]["state"]
   and rows["INC0010105"]["sn_state"] == "Resolved")
ok("no internal fields stored", all("snow_resolved" not in r for r in rows.values()))
pid = next(iter(fc.PAGES))
ok("page body has the table", "INC0010101" in fc.PAGES[pid]["body"] and "RESOLVED" in fc.PAGES[pid]["body"])
ok("page shows State column", "<th>State</th>" in fc.PAGES[pid]["body"]
   and f"<td>{fsn.INCIDENTS[0]['state']}</td>" in fc.PAGES[pid]["body"])
sec = sections(fc.PAGES[pid]["body"], "Morning")
ok("page has Open, Unassigned, Closed sections", list(sec) == ["Open", "Unassigned", "Closed"])
ok("unassigned ticket only under Unassigned", "INC0010103" in sec["Unassigned"]
   and "INC0010103" not in sec["Open"] + sec["Closed"])
ok("resolved tickets under Closed, not Open", "INC0010104" in sec["Closed"] and "INC0010105" in sec["Closed"]
   and "INC0010104" not in sec["Open"])
ok("sync returns section counts", j["sections"] == {"Open": 2, "Unassigned": 1, "Closed": 2})
ok("incident labels set", {"handover-day", "inc0010101"} <= fc.LABELS[pid])
q = [x[0] for x in fsn.CALLS]
ok("group filter and resolved-window query sent", any("assignment_group.name=App Support" in x for x in q)
   and any("resolved_atBETWEENjavascript:gs.dateGenerate(" in x for x in q))

# ---- people edit the shift in the app (rows must pass the app's validation)
edited = []
for r in rows.values():
    r = dict(r)
    if r["incident"] == "INC0010101":
        r["next_action"] = "Check IdP logs with vendor"
    edited.append(r)
edited.append({"priority": "P3", "incident": "CHG0040001", "ci": "Firewall", "status": "Rule change tonight",
               "next_action": "Watch alerts", "assignee": "Soma", "state": "open", "root_cause": "", "fix": ""})
ok("app save of synced rows passes validation", put(DAY, "Morning", edited).status_code == 200)
ok("app save keeps ServiceNow state", saved("Morning")["INC0010102"]["sn_state"] == fsn.INCIDENTS[1]["state"])

# ---- ServiceNow changes, second sync
fsn.INCIDENTS[0]["priority"] = "2 - High"
fsn.INCIDENTS[0]["short_description"] = "Portal login timeouts, vendor engaged"
fsn.INCIDENTS[1]["state"] = "On Hold"
fsn.INCIDENTS[4].update(close_code="Plugin incompatible", close_notes="Rolled back plugin")
fsn.INCIDENTS.append(inc("INC0010106", "2 - High", "VPN drops", "VPN", "Ravi Kumar"))

v_before = fc.PAGES[pid]["v"]
r = c.post(f"/sync/{DAY}/Morning/preview", json={"rows": edited})
ok("preview returns merged rows", r.status_code == 200 and r.json()["dry_run"] and len(r.json()["rows"]) == 7)
ok("preview saves nothing", fc.PAGES[pid]["v"] == v_before)

r = c.post(f"/sync/{DAY}/Morning", headers=KEY)
j = r.json()
rows = saved("Morning")
ok("second sync succeeds", r.status_code == 200)
ok("new incident added", j["added"] == ["INC0010106"] and "INC0010106" in rows)
ok("priority and status refreshed", rows["INC0010101"]["priority"] == "P2"
   and rows["INC0010101"]["status"] == "Portal login timeouts, vendor engaged")
ok("ServiceNow state refreshed", rows["INC0010102"]["sn_state"] == "On Hold")
ok("next action typed by a person kept", rows["INC0010101"]["next_action"] == "Check IdP logs with vendor")
ok("flagged row resolved once notes arrive", rows["INC0010105"]["state"] == "resolved"
   and sync.FLAG not in rows["INC0010105"]["status"] and j["resolved"] == ["INC0010105"])
ok("hand-typed row left alone", rows["CHG0040001"]["next_action"] == "Watch alerts")
ok("rows sorted by priority", [r["priority"] for r in cf.get_shift(date.fromisoformat(DAY), "Morning")["rows"]]
   == sorted(r["priority"] for r in rows.values()))

# ---- carry-over into the next shift
r = c.post(f"/sync/{DAY}/Afternoon", headers=KEY)
aft = saved("Afternoon")
ok("afternoon gets carried-over hand-typed row", "CHG0040001" in aft and aft["CHG0040001"]["next_action"] == "Watch alerts")
ok("morning untouched by afternoon sync", "CHG0040001" in saved("Morning"))

# ---- conflict: someone saves between our read and write -> re-read and retry
real_write, hits = cf._write, []


def racing_write(page_id, *a):
    if not hits:
        hits.append(1)
        val, ver = fc.PROPS[(page_id, "handover")]
        fc.PROPS[(page_id, "handover")] = (val, ver + 1)
    return real_write(page_id, *a)


cf._write = racing_write
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
cf._write = real_write
ok("conflict retried and saved", r.status_code == 200 and hits and saved("Night"))

# ---- paging
sn.PAGE_SIZE = 2
fsn.CALLS.clear()
r = c.post(f"/sync/{DAY}/Night/preview")
ok("paging follows offsets", r.status_code == 200 and {o for _, o in fsn.CALLS} >= {0, 2, 4}
   and r.json()["pulled"] == 6)
sn.PAGE_SIZE = 200

# ---- errors
os.environ["SN_PASS"] = "wrong"
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("bad ServiceNow password -> clear 502", r.status_code == 502 and "ServiceNow rejected" in r.json()["detail"])
os.environ["SN_PASS"] = "test-pass"
os.environ["SN_URL"] = "http://127.0.0.1:1"
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("ServiceNow down -> clear 502", r.status_code == 502 and "ServiceNow" in r.json()["detail"])
os.environ["SN_URL"] = "http://127.0.0.1:8098"
del os.environ["SN_USER"]
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("missing ServiceNow settings -> 503", r.status_code == 503 and "SN_USER" in r.json()["detail"])
os.environ["SN_USER"] = "sync.user"

# ---- mock mode
os.environ["SN_MOCK"] = "1"
r = c.post("/sync/2026-12-17/Morning/preview", json={"rows": []})
ok("SN_MOCK=1 works without ServiceNow", r.status_code == 200 and r.json()["pulled"] == len(sn.MOCK_TICKETS))
del os.environ["SN_MOCK"]

# ---- open / unassigned / closed queries for the group
fsn.INCIDENTS[:] = [
    inc("INC0020001", "2 - High", "Opened weeks ago, still open", "App", "Soma", state="On Hold"),
    inc("INC0020002", "3 - Moderate", "Nobody has picked it up", "App", {"display_value": ""}, state="New"),
    inc("INC0020003", "3 - Moderate", "Resolved, not closed yet", "App", "Ravi Kumar", state="Resolved",
        rca="Cert expired", fix="Renewed cert", active=True),
    inc("INC0020004", "1 - Critical", "Another team's ticket", "App", "Soma", group="Other Team"),
]
fsn.CALLS.clear()
Grab.lines.clear()
r = c.post("/sync/2026-12-18/Morning/preview", json={"rows": []})
j = r.json()
by = {x["incident"]: x for x in j["rows"]}
q = [x[0] for x in fsn.CALLS]
ok("open query sent", "assignment_group.name=App Support^active=true^stateNOT IN6,7,8^ORDERBYpriority" in q)
ok("unassigned query sent",
   "assignment_group.name=App Support^active=true^assigned_toISEMPTY^stateNOT IN6,7,8^ORDERBYpriority" in q)
ok("closed query keeps the shift window", any(x.startswith("stateIN6,7^assignment_group.name=App Support^"
                                                           "resolved_atBETWEEN") for x in q))
ok("no time filter on open queries", all("resolved_at" not in x for x in q if "active=true" in x))
ok("other group's ticket left out", r.status_code == 200 and "INC0020004" not in by)
ok("old open ticket listed", "INC0020001" in by)
ok("resolved-but-active ticket counted as Closed", j["sections"] == {"Open": 1, "Unassigned": 1, "Closed": 1})
ok("python drops resolved/closed states from open", [t["number"] for t in sn._still_open(
    [{"number": "A", "state": "Resolved"}, {"number": "B", "state": "Closed"}, {"number": "C", "state": "New"}])] == ["C"])
body = cf._render({"shifts": {"Morning": j["rows"], "Afternoon": [], "Night": None}})
sec = sections(body, "Morning")
ok("open / unassigned / closed placed right", "INC0020001" in sec["Open"] and "INC0020002" in sec["Unassigned"]
   and "INC0020003" in sec["Closed"] and "INC0020002" not in sec["Open"] and "INC0020003" not in sec["Open"])
ok("empty section shows None", sections(body, "Afternoon") == {k: "<p>None</p>" for k in cf.SECTIONS})
msgs = [m for _, m in Grab.lines]
ok("section counts logged", any("sections: Open 1 | Unassigned 1 | Closed 1" in m for m in msgs))
ok("no credentials in logs", not any("test-pass" in m or "sync.user" in m for m in msgs))
ok("no zero-open warning when tickets exist", not any(lvl == "WARNING" for lvl, _ in Grab.lines))

fsn.INCIDENTS[:] = [fsn.INCIDENTS[2] | {"active": False}]
Grab.lines.clear()
r = c.post("/sync/2026-12-18/Morning/preview", json={"rows": []})
ok("zero open tickets -> permissions warning logged", r.status_code == 200 and any(
    lvl == "WARNING" and "roles" in m for lvl, m in Grab.lines))

del os.environ["SERVICENOW_ASSIGNMENT_GROUP"]
r = c.post("/sync/2026-12-18/Morning/preview", json={"rows": []})
ok("missing group -> clear 503", r.status_code == 503 and "SERVICENOW_ASSIGNMENT_GROUP" in r.json()["detail"])
os.environ["SERVICENOW_ASSIGNMENT_GROUP"] = "App Support"


# ======== one check for each problem found in the code review ========
def row(num, **kw):
    return {"priority": "P3", "incident": num, "ci": "App", "status": "s", "next_action": "",
            "assignee": "Soma", "state": "open", "root_cause": "", "fix": ""} | kw


# ---- after midnight the Night shift still belongs to the day before
ist = ZoneInfo("Asia/Kolkata")
at = lambda hour: datetime(2026, 12, 25, hour, 0, tzinfo=ist)
ok("02:00 is the Night shift of the day before", sync.current_shift(at(2)) == (date(2026, 12, 24), "Night"))
ok("06:00 is today's Morning shift", sync.current_shift(at(6)) == (date(2026, 12, 25), "Morning"))
ok("23:00 is today's Night shift", sync.current_shift(at(23)) == (date(2026, 12, 25), "Night"))
ok("/now gives day and shift", set(c.get("/now").json()) == {"day", "shift"})

# ---- tickets that changed in ServiceNow and are no longer returned by the group queries
D = "2026-11-02"
fsn.INCIDENTS[:] = [inc(f"INC003000{i}", "3 - Moderate", f"Ticket {i}", "App", "Soma") for i in range(1, 6)]
c.post(f"/sync/{D}/Morning", headers=KEY)
rows = c.get(f"/shift/{D}/Morning").json()["rows"]
next(x for x in rows if x["incident"] == "INC0030001")["update"] = "Called the vendor"
put(D, "Morning", rows)

one, two, three, four, five = fsn.INCIDENTS
one.update(assigned_to=None, short_description="Ticket 1, new title")
two.update(group="Other Team")
three.update(state="Resolved", active=False, close_code="Bad config", close_notes="Fixed the config",
             resolved_at="2020-01-01 00:00:00")        # long before this shift
four.update(state="Canceled", active=False)
fsn.INCIDENTS.remove(five)

j = c.post(f"/sync/{D}/Morning", headers=KEY).json()
after = saved("Morning", D)
ok("unassigned in ServiceNow -> old owner removed", after["INC0030001"]["assignee"] == sync.NO_ASSIGNEE)
ok("typed shift update survives a pull", after["INC0030001"]["update"] == "Called the vendor"
   and after["INC0030001"]["status"] == "Ticket 1, new title")
ok("moved to another group -> flagged", "Now with group Other Team" in after["INC0030002"]["status"])
ok("resolved outside the shift -> still closed here", after["INC0030003"]["state"] == "resolved"
   and after["INC0030003"]["root_cause"] == "Bad config")
ok("canceled -> flagged", sync.CANCELED in after["INC0030004"]["status"])
ok("deleted -> flagged", sync.MISSING in after["INC0030005"]["status"])
ok("pull reports them", sorted(j["left"]) == ["INC0030002", "INC0030004", "INC0030005"]
   and j["resolved"] == ["INC0030003"])
j = c.post(f"/sync/{D}/Morning", headers=KEY).json()
ok("flags are not added twice", saved("Morning", D)["INC0030002"]["status"].count("Now with group") == 1
   and j["updated"] == [])
next_shift = {x["incident"] for x in c.get(f"/shift/{D}/Afternoon").json()["rows"]}
ok("canceled and resolved tickets are not carried over", not next_shift & {"INC0030003", "INC0030004"}
   and {"INC0030001", "INC0030002"} <= next_shift)
ok("shift update is on the Confluence page", any("Called the vendor" in p["body"] for p in fc.PAGES.values()))
ok("search finds the shift update", "INC0030001" in [x["incident"] for x in c.get("/search?q=vendor").json()])

# ---- two people save the same shift
D = "2026-11-05"
version = c.get(f"/shift/{D}/Morning").json()["version"]
first = put(D, "Morning", [row("INC0040001", next_action="first person")], version)
second = put(D, "Morning", [row("INC0040001", next_action="second person")], version)
ok("first save works", first.status_code == 200)
ok("older save is refused", second.status_code == 409 and "Someone else saved" in second.json()["detail"])
ok("first person's text is still there", saved("Morning", D)["INC0040001"]["next_action"] == "first person")
ok("saving on top of the newest version works",
   put(D, "Morning", [row("INC0040001", next_action="later")], first.json()["version"]).status_code == 200)
ok("save without a version is refused", c.put(f"/shift/{D}/Morning", json={"rows": []}).status_code == 422)

# ---- a page with the same title that the app did not make
D = "2026-11-09"
title = cf._title(date.fromisoformat(D))
fc.PAGES["555"] = {"id": "555", "title": title, "v": 1, "body": "<p>Team lunch notes</p>"}
fc.LABELS["555"] = set()
r = put(D, "Morning", [row("INC0040002")])
ok("unrelated page with the same title is not overwritten", r.status_code == 422
   and "already exists" in r.json()["detail"] and fc.PAGES["555"]["body"] == "<p>Team lunch notes</p>")
ok("sync does not overwrite it either",
   c.post(f"/sync/{D}/Morning", headers=KEY).status_code == 422 and fc.PAGES["555"]["v"] == 1)
ok("that page cannot be read through the app", c.get("/handover/555").status_code == 404)
ok("a handover page can be read", c.get(f"/handover/{pid}").status_code == 200)
ok("unknown page -> 404", c.get("/handover/424242").status_code == 404)

# ---- who may use the app
far = TestClient(app, client=("192.168.1.20", 50000))
ok("other computers refused when no password is set",
   [far.get(u).status_code for u in ("/", "/shift/2026-11-05/Morning", "/search?q=a", f"/handover/{pid}")] == [403] * 4)
ok("health check stays open", far.get("/health").status_code == 200)
os.environ["APP_PASSWORD"] = "test-password"
ok("with a password set, none -> 401", far.get("/").status_code == 401 and c.get("/").status_code == 401)
ok("wrong password -> 401", far.get("/", auth=("me", "nope")).status_code == 401)
ok("right password -> 200", far.get("/", auth=("me", "test-password")).status_code == 200)
ok("automated sync still needs only its API key",
   far.post("/sync/2026-11-02/Morning", headers=KEY).status_code == 200)
ok("preview needs the password", far.post("/sync/2026-11-02/Morning/preview").status_code == 401)
del os.environ["APP_PASSWORD"]

# ---- times come from ServiceNow's stored UTC values, whatever the profile's time zone
D = "2026-11-12"        # Morning 06-14 IST is 00:30-08:30 UTC
fsn.INCIDENTS[:] = [
    inc("INC0050001", "3 - Moderate", "Resolved in this shift", "App", "Soma", state="Resolved", active=False)
    | {"opened_at": "2026-11-10 09:00:00", "resolved_at": "2026-11-12 01:00:00"},
    inc("INC0050002", "3 - Moderate", "Resolved before it", "App", "Soma", state="Resolved", active=False)
    | {"resolved_at": "2026-11-11 23:00:00"},
]
j = c.post(f"/sync/{D}/Morning/preview", json={"rows": []}).json()
ok("only tickets resolved during the shift are pulled", [x["incident"] for x in j["rows"]] == ["INC0050001"])
ok("opened time is exact", j["rows"][0]["opened_at"] == "2026-11-10T09:00:00+00:00")
ok("pull says when it ran", j["pulled_at"].endswith("+05:30"))
ok("/config gives only the ServiceNow address", c.get("/config").json() == {"sn_url": "http://127.0.0.1:8098"})


# ======== handover draft: pull, assign, complete ========
from app import draft  # noqa: E402


def pull_draft(day, shift, **body):
    return c.post(f"/draft/{day}/{shift}/pull", json=body)


def complete(day, shift, j, rows=None):
    """"Handover complete" from a screen that shows the draft j."""
    return c.post(f"/draft/{day}/{shift}/complete",
                  json={"rows": j["rows"] if rows is None else rows, "version": j["version"]})


def by_number(j):
    return {x["incident"]: x for x in j["rows"]}


D = "2027-01-20"
day = date.fromisoformat(D)
fsn.INCIDENTS[:] = [inc("INC0060001", "1 - Critical", "Server down", "App", "Soma"),
                    inc("INC0060002", "3 - Moderate", "Slow report", "Reports", "Ravi Kumar")]
r = pull_draft(D, "Afternoon")
j = r.json()
by = by_number(j)
ok("draft pulled for the incoming shift", r.status_code == 200 and j["from_shift"] == "Morning")
ok("open tickets start unassigned, previous owner kept", by["INC0060001"]["assignee"] == cf.UNASSIGNED
   and by["INC0060001"]["previous_assignee"] == "Soma")
ok("a draft writes nothing to Confluence", cf.load_day(day) is None)
ok("draft is listed as pending", c.get("/drafts").json()[0] == {"day": D, "shift": "Afternoon"})
r = complete(D, "Afternoon", j)
ok("cannot complete with unassigned tickets", r.status_code == 422 and "INC0060001" in r.json()["detail"]
   and cf.load_day(day) is None)

by["INC0060001"]["assignee"] = "Anita"
by["INC0060002"]["assignee"] = "Kiran"
screen = {"rows": list(by.values()), "team": ["Anita", "Kiran"], "version": j["version"]}
ok("draft saved", c.put(f"/draft/{D}/Afternoon", json=screen).status_code == 200)
ok("an older screen cannot overwrite the draft", c.put(f"/draft/{D}/Afternoon", json=screen).status_code == 409
   and pull_draft(D, "Afternoon", **screen).status_code == 409)
fsn.INCIDENTS.append(inc("INC0060003", "2 - High", "VPN drops", "VPN", "Soma"))
j = pull_draft(D, "Afternoon").json()
by = by_number(j)
ok("pulling again keeps assignments and team", by["INC0060001"]["assignee"] == "Anita"
   and by["INC0060002"]["assignee"] == "Kiran" and j["team"] == ["Anita", "Kiran"])
ok("new ticket is assigned to the team", by["INC0060003"]["assignee"] in ("Anita", "Kiran"))

by["INC0060003"]["assignee"] = "Anita"
by["INC0060002"].update(state="resolved", root_cause="Bad query", fix="Added index")
r = complete(D, "Afternoon", j, list(by.values()))
ok("handover completes", r.status_code == 200 and r.json()["open"] == 2 and r.json()["resolved"] == 1)
data = cf.load_day(day)
ok("open tickets saved to the incoming shift",
   {x["incident"] for x in data["shifts"]["Afternoon"]} == {"INC0060001", "INC0060003"})
ok("resolved ticket saved to the shift that ended",
   [x["incident"] for x in data["shifts"]["Morning"] if x["state"] == "resolved"] == ["INC0060002"])
ok("draft removed after completion", c.get(f"/draft/{D}/Afternoon").json() == {"draft": None})
ok("completing twice is refused", complete(D, "Afternoon", j, list(by.values())).status_code == 409)
ok("a saved shift cannot be drafted again", pull_draft(D, "Afternoon").status_code == 422)

# ---- the owner chosen at handover stays, although ServiceNow still shows the old one
c.post(f"/sync/{D}/Afternoon", headers=KEY)
ok("owner chosen at handover survives a pull", saved("Afternoon", D)["INC0060001"]["assignee"] == "Anita")
fsn.INCIDENTS[0]["assigned_to"] = "Ravi Kumar"
c.post(f"/sync/{D}/Afternoon", headers=KEY)
ok("a reassignment made in ServiceNow wins", saved("Afternoon", D)["INC0060001"]["assignee"] == "Ravi Kumar")

j = pull_draft(D, "Night").json()
ok("next handover starts unassigned again", by_number(j)["INC0060001"]["assignee"] == cf.UNASSIGNED)
ok("shift order wraps across days", draft.previous_shift(day, "Morning")[1] == "Night"
   and draft.next_shift(day, "Night") == (date(2027, 1, 21), "Morning"))
ok("14:00 ends the morning shift",
   draft.last_ended(datetime.fromisoformat(f"{D}T14:00:00+05:30")) == (day, "Morning"))

# ---- the outgoing shift saves a note after the draft was made
D = "2027-02-03"
fsn.INCIDENTS[:] = [inc("INC0070001", "2 - High", "Queue stuck", "Queue", "Soma")]
c.post(f"/sync/{D}/Morning", headers=KEY)
j = pull_draft(D, "Afternoon", team=["Anita"]).json()
morning = c.get(f"/shift/{D}/Morning").json()
morning["rows"][0]["update"] = "Restarted the queue at 13:55"
put(D, "Morning", morning["rows"], morning["version"])
r = complete(D, "Afternoon", j)
ok("late note: complete asks for a pull first", r.status_code == 409 and "INC0070001" in r.json()["detail"]
   and cf.load_day(date.fromisoformat(D))["shifts"]["Afternoon"] is None)
j = pull_draft(D, "Afternoon").json()
ok("late note: pull brings it into the draft", j["rows"][0]["update"] == "Restarted the queue at 13:55"
   and j["rows"][0]["assignee"] == "Anita")
ok("late note: handover then completes", complete(D, "Afternoon", j).status_code == 200
   and saved("Afternoon", D)["INC0070001"]["update"] == "Restarted the queue at 13:55")

# ---- root cause and fix typed by the outgoing shift are not replaced by ServiceNow's text
D = "2027-02-10"
fsn.INCIDENTS[:] = [inc("INC0080001", "2 - High", "Cert expired", "Web", "Soma", state="Resolved",
                        rca="close code", fix="close notes", active=False)]
put(D, "Morning", [row("INC0080001", state="resolved", root_cause="Typed cause", fix="Typed fix")])
j = pull_draft(D, "Afternoon").json()
ok("typed resolution survives the handover", complete(D, "Afternoon", j).status_code == 200
   and saved("Morning", D)["INC0080001"]["root_cause"] == "Typed cause")

# ---- someone saved the incoming shift while its draft was open
D = "2027-02-17"
fsn.INCIDENTS[:] = [inc("INC0090001", "2 - High", "Disk full", "DB", "Soma")]
j = pull_draft(D, "Afternoon", team=["Anita"]).json()
put(D, "Afternoon", [row("CHG0090002", next_action="typed by someone else")])
ok("a shift saved meanwhile is not overwritten", complete(D, "Afternoon", j).status_code == 409
   and list(saved("Afternoon", D)) == ["CHG0090002"] and cf.load_day(date.fromisoformat(D))["shifts"]["Morning"] is None)

# ---- automatic draft at a shift end
real_now = draft.now
draft.now = lambda: datetime(2027, 3, 3, 14, 1, tzinfo=ist)
made = draft.auto_draft()
ok("shift end makes a draft for the next shift", (made["day"], made["shift"]) == ("2027-03-03", "Afternoon"))
ok("an existing draft is left alone", draft.auto_draft() is None)
draft.discard(date(2027, 3, 3), "Afternoon")
put("2027-03-03", "Afternoon", [row("INC0099999")])
ok("no draft for a shift that is already saved", draft.auto_draft() is None)
draft.now = real_now

# ---- roster, and writing owners back to ServiceNow
with open(os.environ["ROSTER_FILE"], "w", encoding="utf-8") as f:
    f.write('{"Afternoon": ["Anita", "Kiran"]}')
D = "2027-03-10"
fsn.INCIDENTS[:] = [inc("INC0040001", "1 - Critical", "Server down", "App", "Soma"),
                    inc("INC0040002", "2 - High", "VPN drops", "VPN", "Kiran"),
                    inc("INC0040003", "3 - Moderate", "Slow report", "Reports", "Soma")]
j = pull_draft(D, "Afternoon").json()
by = by_number(j)
ok("roster fills the team", j["team"] == ["Anita", "Kiran"])
ok("tickets auto-assigned, previous owner keeps theirs", by["INC0040002"]["assignee"] == "Kiran"
   and {x["assignee"] for x in by.values()} == {"Anita", "Kiran"})
ok("write-back off by default", j["writeback"] is False and j["servicenow"] is None and not fsn.PATCHES)

os.environ["SN_WRITEBACK"] = "1"
fsn.MEMBERS.update({"Anita ": "uid-anita"})     # trailing space, as real ServiceNow names can have
res = complete(D, "Afternoon", j).json()["servicenow"]
mine = sorted(n for n, x in by.items() if x["assignee"] == "Anita")
ok("owners written to ServiceNow", sorted(res["updated"]) == mine
   and sorted(s for s, _ in fsn.PATCHES) == ["id-" + n for n in mine])
ok("write-back sets owner and work note", all(b["assigned_to"] == "uid-anita" and "handover" in b["work_notes"]
                                              for _, b in fsn.PATCHES))
ok("non-member is skipped with a reason, handover still saved", res["skipped"]
   and all("not a member" in why for why in res["skipped"].values())
   and cf.load_day(date.fromisoformat(D)) is not None)
fsn.PATCHES.clear()
j = pull_draft(D, "Night", team=["Anita"]).json()
ok("auto-assign on pull writes to ServiceNow at once", j["servicenow"]["updated"] and fsn.PATCHES
   and cf.load_day(date.fromisoformat(D))["shifts"]["Night"] is None)
fsn.PATCHES.clear()
other = j["rows"] + [row("CHG0040009", assignee="Anita")]
r = c.post(f"/draft/{D}/Night/assign", json={"rows": other, "team": ["Anita"], "version": j["version"]})
ok("changing owners in the draft updates ServiceNow", r.status_code == 200
   and len(r.json()["servicenow"]["updated"]) == len(fsn.PATCHES) > 0)
ok("only incident numbers are sent to ServiceNow",
   r.json()["servicenow"]["skipped"]["CHG0040009"] == "not an incident number")
fsn.PATCHES.clear()
for x in other:
    x["assignee"] = cf.UNASSIGNED
c.post(f"/draft/{D}/Night/assign", json={"rows": other, "team": [], "version": r.json()["version"]})
ok("unassigned tickets are never written", not fsn.PATCHES)
os.environ["SN_WRITEBACK"] = "0"
ok("drafts are closed to other computers without a password", far.get("/drafts").status_code == 403)

os.environ["SN_URL"] = "http://127.0.0.1:8098/now/workspace/incident?x=1"
ok("a full page link in SN_URL still works", pull_draft(D, "Night").status_code == 200)
os.environ["SN_URL"] = "http://127.0.0.1:8098"
ok("SHIFT_HOURS accepts minutes", os.environ.update(SHIFT_HOURS="Morning=06:30-14:30,Afternoon=14:30-22:30,Night=22:30-06:30")
   or (sync.shift_window(day, "Night")[0].minute, sync.shift_window(day, "Night")[1].hour) == (30, 6))
os.environ["SHIFT_HOURS"] = "Morning=06-14,Afternoon=14-22,Night=22-06"

# ======== next shift's people from the Excel roster ========
import io  # noqa: E402
import openpyxl  # noqa: E402
from fastapi import Response  # noqa: E402
from app import roster  # noqa: E402


def roster_file():
    """April 2027, teams change on the 29th: days 29-30 sit under a second set of name columns."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CC April 27 "                       # the real tabs can end with a space
    ws.append(["Name", "Role", 27, 28, 29, "Name", "Role", 29, 30])
    ws.append([None, None, "Tue", "Wed", "Thu", None, None, "Thu", "Fri"])

    def heading(text):
        ws.append([text, None, None, None, None, text])

    heading("  Team A1 - Night (A) (IST 10:30 PM - 7:30 AM)")
    ws.append(["Nina Night", "Analyst", "WD", "WD", None, "Kim Lee", "Analyst", None, "WD"])
    heading("  Team A2 - Morning (B)")
    ws.append(["Mo Ray", "Analyst", "WD", "H", None, "Nina Night", "Analyst", None, "WD"])
    heading("  Team A3 - Afternoon (C)")
    ws.append(["Anita Rao", "Analyst", "WD", "WD", "WD", "Mo Ray", "Analyst", "H", "WD"])
    ws.append(["Kiran Das", "Analyst", "H", "WD", None, "Anita Rao", "Analyst", None, "H"])
    ws.append(["Stray Name"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


BOOK = roster_file()


@fsn.app.get("/roster.xlsx")
def serve_roster(download: str = ""):
    if download != "1":
        return Response("<html>viewer page</html>", media_type="text/html")
    return Response(BOOK)


@fsn.app.get("/signin")
def sign_in():
    return Response("<html>Sign in to your account</html>", media_type="text/html")


def people(day_of_month, shift):
    return roster.from_workbook(BOOK, date(2027, 4, day_of_month), shift)


ok("sheet: only people marked WD in that team", people(27, "Afternoon") == ["Anita Rao"]
   and people(28, "Afternoon") == ["Anita Rao", "Kiran Das"] and people(28, "Morning") == [])
ok("sheet: each team read under its own heading", people(27, "Night") == ["Nina Night"]
   and people(27, "Morning") == ["Mo Ray"])
ok("sheet: team change uses the second name column", people(30, "Night") == ["Kim Lee"]
   and people(30, "Morning") == ["Nina Night"] and people(30, "Afternoon") == ["Mo Ray"])
ok("sheet: the day in both halves is not lost", people(29, "Afternoon") == ["Anita Rao"])

os.environ["ROSTER_URL"] = "http://127.0.0.1:8098/roster.xlsx?e=abc"
names, note = roster.team_for(date(2027, 4, 28), "Afternoon")
ok("sheet is downloaded from the link", names == ["Anita Rao", "Kiran Das"] and "Wed 28 Apr" in note)
names, note = roster.team_for(date(2027, 5, 4), "Afternoon")
ok("missing month is explained", names == [] and "no tab for May 2027" in note)
ok("nobody working is explained", "nobody working" in roster.team_for(date(2027, 4, 28), "Morning")[1])

fsn.INCIDENTS[:] = [inc("INC0055001", "2 - High", "Queue stuck", "Queue", "Kiran Das"),
                    inc("INC0055002", "3 - Moderate", "Slow report", "Reports", "Soma")]
os.environ["ROSTER_URL"] = "http://127.0.0.1:8098/signin"
j = pull_draft("2027-04-28", "Afternoon").json()
ok("sheet unreadable: draft still made, nobody filled in", j["team"] == [] and "sign-in" in j["team_note"]
   and {x["assignee"] for x in j["rows"]} == {cf.UNASSIGNED})
os.environ["ROSTER_URL"] = "http://127.0.0.1:1/secret-link"
ok("connection error does not show the private link",
   "secret-link" not in roster.team_for(date(2027, 4, 28), "Afternoon")[1])
os.environ["ROSTER_URL"] = "http://127.0.0.1:8098/roster.xlsx"
j = pull_draft("2027-04-28", "Afternoon").json()
by = by_number(j)
ok("next pull fills the team from the sheet and assigns", j["team"] == ["Anita Rao", "Kiran Das"]
   and by["INC0055001"]["assignee"] == "Kiran Das" and by["INC0055002"]["assignee"] == "Anita Rao")
r = c.put("/draft/2027-04-28/Afternoon", json={"rows": j["rows"], "team": ["Anita Rao"], "version": j["version"]})
kept = c.get("/draft/2027-04-28/Afternoon").json()["draft"]
ok("saving keeps the roster note", r.status_code == 200 and kept["team_note"] == j["team_note"])
j = pull_draft("2027-04-28", "Afternoon").json()
ok("someone removed stays removed on the next pull", j["team"] == ["Anita Rao"])
del os.environ["ROSTER_URL"]

# ---------- past fixes from the Teams channel ----------
from fastapi import Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from app import teams  # noqa: E402

TICKETS = [{"incident": "INC0010101", "ci": "Member Portal", "status": "Members cannot log in to the portal"},
           {"incident": "inc0010102", "ci": "Claims API", "status": "Claims API is slow [Open 3 days]"},
           {"incident": "INC0099999", "ci": "Payroll", "status": "Payslips missing"},
           {"incident": "", "ci": "Claims API", "status": "row typed by hand"}]


def past_fix():
    return c.post("/pastfix", json={"tickets": TICKETS})


j = past_fix().json()
ok("Teams not set up: said plainly, no error", j["configured"] is False and j["results"] == {}
   and "not connected" in j["note"])

os.environ["TEAMS_FILE"] = "samples/teams_channel.json"
j = past_fix().json()
login, claims = j["results"]["INC0010101"], j["results"]["INC0010102"]
ok("this ticket's own thread comes first", login[0]["why"] == "This ticket" and login[0]["answer"] is None)
ok("an older thread about the same service shows what was done", login[1]["why"] == "Same service"
   and login[1]["answer"]["who"] == "Ben Carter" and login[1]["answer"]["text"].startswith("Fixed: restarted"))
ok("'not fixed' is not taken as the fix", claims[0]["answer"]["text"].startswith("Root cause: a missing index")
   and len(claims[0]["posts"]) == 3)
ok("Teams HTML is shown as plain text", "<" not in claims[0]["answer"]["text"] and "\n" in claims[0]["answer"]["text"])
ok("unrelated ticket and hand-typed row get nothing", set(j["results"]) == {"INC0010101", "INC0010102"}
   and "from a file" in j["note"])
thread = teams._threads([{"subject": "Payslip run", "body": {"content": "payslips missing for march payroll"}}])[0]
ok("similar words match when no number or service is given",
   teams.match({"incident": "INC1", "status": "March payslips missing from payroll"}, thread)[1] == "Similar words")
ok("a number must match completely",
   teams.match({"incident": "INC001010"}, teams._threads([{"body": {"content": "INC0010101"}}])[0])[0] == 0)
ok("too many tickets is refused", c.post("/pastfix", json={"tickets": [{}] * 301}).status_code == 422)

os.environ["TEAMS_FILE"] = "no_such_file.json"
r = past_fix()
ok("a missing export file is explained", r.status_code == 502 and "not found" in r.json()["detail"])
os.environ["TEAMS_FILE"] = "requirements.txt"
ok("a file that is not an export is explained", "not a channel export" in past_fix().json()["detail"])
del os.environ["TEAMS_FILE"]

# the real channel, against a stand-in for Microsoft
GRAPH_CALLS = []


def message(mid, text, who="Asha Menon", **extra):
    return {"id": mid, "messageType": "message", "createdDateTime": f"2026-11-{int(mid):02d}T05:00:00Z",
            "from": {"user": {"displayName": who}}, "body": {"contentType": "html", "content": f"<p>{text}</p>"},
            **extra}


@fsn.app.post("/ms/{tenant}/oauth2/v2.0/token")
async def ms_token(tenant: str, request: Request):
    form = (await request.body()).decode()
    if "client_secret=top-secret" not in form:
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    return {"access_token": "graph-token"}


@fsn.app.get("/graph/teams/{team}/channels/{channel}/messages")
def graph_messages(team: str, channel: str, request: Request):
    GRAPH_CALLS.append((team, channel, request.headers.get("authorization"), dict(request.query_params)))
    if team == "team-elsewhere":
        return {"value": [], "@odata.nextLink": "http://127.0.0.1:1/steal"}
    if team == "team-closed":
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    if request.query_params.get("page") == "2":
        return {"value": [message("20", "Reports export INC0055002 fixed by clearing the queue")]}
    return {"value": [
        message("10", "INC0010101 members cannot log in", subject="Portal down",
                webUrl="https://teams.microsoft.com/l/message/x",
                replies=[message("11", "looking", "Ben Carter"),
                         message("12", "removed", deletedDateTime="2026-11-12T06:00:00Z"),
                         {**message("13", "x joined"), "messageType": "systemEventMessage"}],
                **{"replies@odata.nextLink": f"{teams.GRAPH}/more-replies"})],
        "@odata.nextLink": f"{teams.GRAPH}/teams/{team}/channels/{channel}/messages?page=2"}


@fsn.app.get("/graph/more-replies")
def graph_more_replies():
    return {"value": [message("14", "Resolved: restarted the identity service", "Ben Carter")]}


real_login, real_graph = teams.LOGIN, teams.GRAPH
teams.LOGIN, teams.GRAPH = "http://127.0.0.1:8098/ms", "http://127.0.0.1:8098/graph"
os.environ.update(TEAMS_CLIENT_ID="app-id", TEAMS_CLIENT_SECRET="top-secret",
                  TEAMS_CHANNEL_LINK="https://teams.microsoft.com/l/channel/19%3Aabc%40thread.tacv2/Ops"
                                     "?groupId=team-1&tenantId=tenant-1")
j = past_fix().json()
ok("channel is read with the ids from its link", GRAPH_CALLS[0][:3] == ("team-1", "19:abc@thread.tacv2",
   "Bearer graph-token") and GRAPH_CALLS[0][3] == {"$top": "50", "$expand": "replies"})
thread = j["results"]["INC0010101"][0]
ok("further replies are read, removed and system messages are not",
   [p["text"] for p in thread["posts"]] == ["INC0010101 members cannot log in", "looking",
                                            "Resolved: restarted the identity service"])
ok("what was done and the link to Teams are returned", thread["answer"]["who"] == "Ben Carter"
   and thread["url"].startswith("https://teams.") and thread["subject"] == "Portal down")
ok("further pages of the channel are read", "2 Teams threads" in j["note"])
before = len(GRAPH_CALLS)
past_fix()
ok("the channel is not read again for each screen", len(GRAPH_CALLS) == before)

os.environ["TEAMS_CLIENT_SECRET"] = "wrong-secret"
r = past_fix()
ok("a wrong secret is explained and not repeated", r.status_code == 502 and "TEAMS_CLIENT_SECRET" in r.json()["detail"]
   and "wrong-secret" not in r.text)
os.environ["TEAMS_CLIENT_SECRET"] = "top-secret"
os.environ["TEAMS_TEAM_ID"] = "team-closed"
r = past_fix()
ok("missing permission is explained", r.status_code == 502 and "ChannelMessage.Read.Group" in r.json()["detail"]
   and "403" in r.json()["detail"])
os.environ["TEAMS_TEAM_ID"] = "team-elsewhere"
ok("the token is never sent to another address", "unexpected next page" in past_fix().json()["detail"])
del os.environ["TEAMS_TEAM_ID"]
os.environ["TEAMS_CHANNEL_LINK"] = "https://teams.microsoft.com/l/channel/19%3Aabc/Ops"
r = past_fix()
ok("an incomplete link says what is missing", r.status_code == 502 and "TEAMS_TEAM_ID" in r.json()["detail"])
ok("no secret in the logs", not any("top-secret" in m or "graph-token" in m for _, m in Grab.lines))
teams.LOGIN, teams.GRAPH = real_login, real_graph
for name in ("TEAMS_CLIENT_ID", "TEAMS_CLIENT_SECRET", "TEAMS_CHANNEL_LINK"):
    del os.environ[name]
teams.clear_cache()

if MODE == "cloud":     # a wrong or revoked token: Cloud answers 404 to the first lookup
    real_v2, cf.V2 = cf.V2, cf.V2 + "-gone"
    cf._space_ids.clear()
    r = c.get("/shift/2027-05-05/Morning")
    ok("a rejected Confluence login gives a clear message", r.status_code == 502 and "CONF_TOKEN" in r.json()["detail"])
    cf.V2 = real_v2

# ---- history insights
from datetime import datetime, timedelta  # noqa: E402
from app import insights  # noqa: E402


def past(num, desc, ci, who, ago, mins, fix, state="Closed"):
    start = datetime.now() - timedelta(days=ago)
    return {**inc(num, "2 - High", desc, ci, who, state=state, rca="None", fix=fix, active=False),
            "opened_at": f"{start:%Y-%m-%d %H:%M:%S}",
            "resolved_at": f"{start + timedelta(minutes=mins):%Y-%m-%d %H:%M:%S}" if state == "Closed" else ""}


fsn.INCIDENTS[:] = [
    past("INC0050001", "Payroll services crashed", "Payroll", "Asha", 3, 30, "Restarted the payroll service"),
    past("INC0050002", "Payroll login timeouts", "Payroll", "Asha", 10, 50, "Rebooted the server"),
    past("INC0050003", "Payroll page blank", "Payroll", "Ben", 40, 90, "Restarted and increased the heap size"),
    past("INC0050004", "Payroll report wrong", "Payroll", "Ben", 41, 20, ""),
    past("INC0050005", "Payroll services slow", "Payroll", "Ben", 1, 0, "", state="In Progress"),
    past("INC0050006", "Tomcat port already used", "", "Asha", 5, 15, "Killed the old process"),
    past("INC0050007", "Payroll very old", "Payroll", "Ben", 80, 15, "Rolled back the release"),
]
insights.clear_cache()
j = c.get("/insights", params={"incident": "INC0050005", "ci": "payroll", "text": "Payroll slow"}).json()
ok("history: same CI, window applied, own ticket left out", j["scope"] == "ci" and j["total"] == 4 and j["solved"] == 4)
ok("history: most common fix first", j["fixes"][0]["action"].startswith("Restarted") and j["fixes"][0]["count"] == 3)
ok("history: typical time is the median", j["minutes"] == 40 and j["fixes"][0]["minutes"] == 50)
ok("history: missing fix counted, repeat flagged, helper named", j["no_fix"] == 1 and j["repeat"]["count"] == 3
   and j["people"][0] == {"name": "Asha", "count": 2})
ok("history: recent and earlier halves", (j["recent"], j["earlier"]) == (2, 2))
ok("history: ServiceNow 'None' is not a root cause", j["incidents"][0]["root_cause"] == "")
j = c.get("/insights", params={"ci": "(no CI in ServiceNow)", "text": "Unable to restart tomcat"}).json()
ok("history: ticket without CI matches on the description", j["scope"] == "similar"
   and "INC0050006" in [i["incident"] for i in j["incidents"]])
ok("history: no match is an empty answer", c.get("/insights", params={"text": "zebra"}).json()["total"] == 0)
ok("history: 90 days reaches further back", c.get("/insights", params={"ci": "Payroll", "days": 90}).json()["total"] == 6)
ok("history: bad period -> 422", c.get("/insights?days=9999").status_code == 422)
b = c.post("/briefing", json={"tickets": [
    {"incident": "INC0050005", "ci": "payroll", "status": "Payroll slow"},
    {"incident": "INC0059999", "status": "zebra"}]}).json()
ok("briefing: known problem gets a likely fix", b["INC0050005"]["total"] >= 1 and b["INC0050005"]["action"])
ok("briefing: ticket without history is left out", "INC0059999" not in b)
spots = c.get("/trends").json()["spots"]
ok("trends: repeating problems, biggest first",
   all(s["count"] >= 3 for s in spots) and [s["count"] for s in spots] == sorted((s["count"] for s in spots), reverse=True))
ok("history: no sample data unless asked", j["sample"] == 0)
insights.clear_cache()
os.environ["SN_PASS"] = "wrong"
r = c.get("/insights", params={"text": "x"})
ok("history: ServiceNow down -> warning, pages still used", r.status_code == 200 and "ServiceNow" in r.json()["warnings"][0])
os.environ["SN_PASS"] = "test-pass"
os.environ["HISTORY_SAMPLE"] = "1"
insights.clear_cache()
ok("history: sample data is counted as sample", c.get("/insights", params={"ci": "Barclay"}).json()["sample"] == 5)
os.environ.pop("HISTORY_SAMPLE")
insights.clear_cache()

# ---- live: ServiceNow decides when a ticket is resolved
D = "2027-05-05"
NOTES = ("2027-05-04 10:00:00 - System (Work notes)\nShift handover: assigned for the Night shift.\n\n"
         "2027-05-04 09:00:00 - Asha R (Work notes)\nVendor called,\nwaiting for logs\n\n"
         "2027-05-03 09:00:00 - Ben (Work notes)\nOlder note\n\n")
fsn.INCIDENTS[:] = [
    {**inc("INC0060001", "1 - Critical", "Server down", "App", "Asha"), "work_notes": NOTES, "opened_at": "2027-05-03 08:00:00"},
    inc("INC0060002", "2 - High", "VPN drops", "VPN", "Ben"),
    inc("INC0060003", "3 - Moderate", "New one", "App", ""),
]
j = c.get("/live", params={"incidents": "INC0060001,inc0060002,bad^number,CHG0099999"}).json()
t = j["tickets"]["INC0060001"]
ok("live: known tickets only, hand-typed ignored", set(j["tickets"]) == {"INC0060001", "INC0060002"})
ok("live: ^ never reaches a query", not any("bad" in q for q, _ in fsn.CALLS))
ok("live: newest human note, own notes skipped", t["note"] == {"at": "2027-05-04T09:00:00+00:00", "by": "Asha R",
   "text": "Vendor called,\nwaiting for logs"} and t["opened_at"] == "2027-05-03T08:00:00+00:00")
ok("live: new open ticket reported", [n["incident"] for n in j["new"]] == ["INC0060003"])
ok("live: open ticket is not resolved", not t["resolved"])
c.post(f"/draft/{D}/Morning/pull", json={"team": ["Kiran"]})

real_query = sn._query      # the fake ignores dates, so hide tickets resolved outside the shift window here
sn._query = lambda url, auth, q, *a, **k: [] if "resolved_atBETWEEN" in q else real_query(url, auth, q, *a, **k)
fsn.INCIDENTS[0].update(state="Resolved", active=False, close_code="Disk full", close_notes="Cleared logs")
fsn.INCIDENTS[1].update(state="Resolved", active=False, close_code="None", close_notes="Reset tunnel")
j = c.get("/live", params={"incidents": "INC0060001,INC0060002"}).json()["tickets"]
ok("live: resolved with cause and fix", j["INC0060001"]["resolved"] and j["INC0060001"]["fix"] == "Cleared logs")
ok("live: close code None is empty", j["INC0060002"]["resolved"] and j["INC0060002"]["root_cause"] == "")
j = c.post(f"/draft/{D}/Morning/pull", json={}).json()
by = {x["incident"]: x for x in j["rows"]}
ok("resolved outside the shift window is still noticed", by["INC0060001"]["state"] == "resolved"
   and by["INC0060001"]["root_cause"] == "Disk full" and by["INC0060001"]["assignee"] == "Asha")
ok("resolved without a cause: closed in the draft, asked for before completing", by["INC0060002"]["state"] == "resolved"
   and sync.FLAG not in by["INC0060002"]["status"]
   and "Root cause and fix are required" in complete(D, "Morning", j).text)
r = c.post(f"/sync/{D}/Night/preview", json={"rows": [{**by["INC0060001"], "state": "open", "root_cause": "", "fix": ""}]})
ok("sync notices late resolutions too", r.json()["resolved"] == ["INC0060001"])
sn._query = real_query

print(f"ALL GOOD ({MODE} mode)")
