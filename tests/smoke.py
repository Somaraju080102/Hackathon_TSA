"""End-to-end check of the ServiceNow -> Confluence sync against fake servers (no real accounts needed).
Run from the repo root:  python -m tests.smoke
"""
import logging
import os
import tempfile
import threading
import time
from datetime import date

import uvicorn

os.environ.update(
    CONF_URL="http://127.0.0.1:8099/wiki", CONF_EMAIL="a@b.c", CONF_TOKEN="x",
    CONF_SPACE="T", CONF_PARENT_ID="1",
    SN_URL="http://127.0.0.1:8098", SN_USER="sync.user", SN_PASS="test-pass", SERVICENOW_ASSIGNMENT_GROUP="App Support",
    SYNC_API_KEY="test-key", SHIFT_TZ="Asia/Kolkata",
    DRAFT_DIR=tempfile.mkdtemp(), AUTO_DRAFT="0",
    ROSTER_FILE=os.path.join(tempfile.mkdtemp(), "roster.json"), SN_WRITEBACK="0",
)
os.environ.pop("SN_MOCK", None)
os.environ.pop("SN_GROUP", None)
os.environ.pop("SHIFT_HOURS", None)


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

os.environ["SN_TZ"] = "UTC"                        # the expected times are in UTC, whatever .env says
os.environ["CONF_PRIORITIES"] = "P1,P2,P3,P4"      # the checks below look for every row on the page
from app.main import app                           # noqa: E402

c = TestClient(app)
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


def saved(shift):
    data = cf.load_day(date.fromisoformat(DAY))
    return {r["incident"]: r for r in (data["shifts"][shift] or [])}


# ---- shift windows
s, e = sync.shift_window(date(2026, 12, 16), "Night")
ok("night shift ends next morning", (s.day, s.hour, s.minute, e.day, e.hour, e.minute) == (16, 22, 30, 17, 6, 30))
s, e = sync.shift_window(date(2026, 12, 16), "Morning")
ok("morning shift 06:30-14:30 IST", (s.hour, s.minute, e.hour, e.minute, str(s.utcoffset())) == (6, 30, 14, 30, "5:30:00"))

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
ok("page url returned", j["page_url"].startswith("http://127.0.0.1:8099/wiki/spaces/"))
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
ok("app save of synced rows passes validation", c.put(f"/shift/{DAY}/Morning", json={"rows": edited}).status_code == 200)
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
os.environ["SN_URL"] = "http://127.0.0.1:8098/now/workspace/dashboards/params/edit/false?x=1"
r = c.post(f"/sync/{DAY}/Night/preview")
ok("full page link in SN_URL still works", r.status_code == 200 and r.json()["pulled"] == 6)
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

# ---- handover draft: pull, assign, complete
from app import draft  # noqa: E402

D = "2027-01-20"
day = date.fromisoformat(D)
fsn.INCIDENTS[:] = [
    inc("INC0030001", "1 - Critical", "Server down", "App", "Soma"),
    inc("INC0030002", "3 - Moderate", "Slow report", "Reports", "Ravi Kumar"),
]
r = c.post(f"/draft/{D}/Afternoon/pull", json={})
j = r.json()
by = {x["incident"]: x for x in j["rows"]}
ok("draft pulled for the incoming shift", r.status_code == 200 and j["from_shift"] == "Morning")
ok("open tickets start unassigned, previous owner kept", by["INC0030001"]["assignee"] == cf.UNASSIGNED
   and by["INC0030001"]["previous_assignee"] == "Soma")
ok("draft writes nothing to Confluence", cf.load_day(day) is None)
ok("draft is listed as pending", c.get("/drafts").json()[0] == {"day": D, "shift": "Afternoon"})
r = c.post(f"/draft/{D}/Afternoon/complete", json={"rows": j["rows"]})
ok("cannot complete with unassigned tickets", r.status_code == 422 and "INC0030001" in r.json()["detail"]
   and cf.load_day(day) is None)

by["INC0030001"]["assignee"] = "Anita"
by["INC0030002"]["assignee"] = "Kiran"
c.put(f"/draft/{D}/Afternoon", json={"rows": list(by.values()), "team": ["Anita", "Kiran"]})
fsn.INCIDENTS.append(inc("INC0030003", "2 - High", "VPN drops", "VPN", "Soma"))
j = c.post(f"/draft/{D}/Afternoon/pull", json={}).json()
by = {x["incident"]: x for x in j["rows"]}
ok("pulling again keeps assignments and team", by["INC0030001"]["assignee"] == "Anita"
   and by["INC0030002"]["assignee"] == "Kiran" and j["team"] == ["Anita", "Kiran"])
ok("new ticket is assigned to the team", by["INC0030003"]["assignee"] in ("Anita", "Kiran"))

by["INC0030003"]["assignee"] = "Anita"
by["INC0030002"].update(state="resolved", root_cause="Bad query", fix="Added index")
r = c.post(f"/draft/{D}/Afternoon/complete", json={"rows": list(by.values())})
ok("handover completes", r.status_code == 200 and r.json()["open"] == 2 and r.json()["resolved"] == 1)
data = cf.load_day(day)
ok("open tickets saved to the incoming shift",
   {x["incident"] for x in data["shifts"]["Afternoon"]} == {"INC0030001", "INC0030003"})
ok("resolved ticket saved to the shift that ended",
   [x["incident"] for x in data["shifts"]["Morning"] if x["state"] == "resolved"] == ["INC0030002"])
ok("draft removed after completion", c.get(f"/draft/{D}/Afternoon").json() == {"draft": None})

j = c.post(f"/draft/{D}/Night/pull", json={}).json()
ok("next handover starts unassigned again", all(x["assignee"] == cf.UNASSIGNED for x in j["rows"]
   if x["incident"] == "INC0030001"))
ok("shift order wraps across days", draft.previous_shift(day, "Morning")[1] == "Night"
   and draft.next_shift(day, "Night") == (date(2027, 1, 21), "Morning"))
from datetime import datetime  # noqa: E402
ok("14:30 ends the morning shift", draft.last_ended(datetime.fromisoformat(f"{D}T14:30:00+05:30")) == (day, "Morning"))

# ---- roster auto-assign and writing owners back to ServiceNow
with open(os.environ["ROSTER_FILE"], "w", encoding="utf-8") as f:
    f.write('{"Afternoon": ["Anita", "Kiran"]}')
D = "2027-03-10"
fsn.INCIDENTS[:] = [inc("INC0040001", "1 - Critical", "Server down", "App", "Soma"),
                    inc("INC0040002", "2 - High", "VPN drops", "VPN", "Kiran"),
                    inc("INC0040003", "3 - Moderate", "Slow report", "Reports", "Soma")]
j = c.post(f"/draft/{D}/Afternoon/pull", json={}).json()
by = {x["incident"]: x for x in j["rows"]}
ok("roster fills the team", j["team"] == ["Anita", "Kiran"])
ok("tickets auto-assigned, previous owner keeps theirs", by["INC0040002"]["assignee"] == "Kiran"
   and {x["assignee"] for x in by.values()} == {"Anita", "Kiran"})
ok("write-back off by default", j["writeback"] is False)

os.environ["SN_WRITEBACK"] = "1"
fsn.MEMBERS.clear()
fsn.MEMBERS.update({"Anita ": "uid-anita"})     # trailing space, as real ServiceNow names can have
fsn.PATCHES.clear()
r = c.post(f"/draft/{D}/Afternoon/complete", json={"rows": list(by.values())})
res = r.json()["servicenow"]
mine = sorted(n for n, x in by.items() if x["assignee"] == "Anita")
ok("owners written to ServiceNow", r.status_code == 200 and sorted(res["updated"]) == mine
   and sorted(s for s, _ in fsn.PATCHES) == ["id-" + n for n in mine])
ok("write-back sets owner and work note", all(b["assigned_to"] == "uid-anita" and "handover" in b["work_notes"]
   for _, b in fsn.PATCHES))
ok("non-member is skipped with a reason, handover still saved",
   all("not a member" in why for why in res["skipped"].values()) and res["skipped"]
   and cf.load_day(date.fromisoformat(D)) is not None)
fsn.PATCHES.clear()
j = c.post(f"/draft/{D}/Night/pull", json={"team": ["Anita"]}).json()
ok("auto-assign on pull writes to ServiceNow at once", j["servicenow"]["updated"] and fsn.PATCHES
   and cf.load_day(date.fromisoformat(D))["shifts"]["Night"] is None)
fsn.PATCHES.clear()
r = c.post(f"/draft/{D}/Night/assign", json={"rows": j["rows"], "team": ["Anita"]})
ok("changing owners in the draft updates ServiceNow", r.status_code == 200
   and len(r.json()["servicenow"]["updated"]) == len(fsn.PATCHES) > 0)
fsn.PATCHES.clear()
for x in j["rows"]:
    x["assignee"] = cf.UNASSIGNED
c.post(f"/draft/{D}/Night/assign", json={"rows": j["rows"], "team": []})
ok("unassigned tickets are never written", not fsn.PATCHES)
os.environ["SN_WRITEBACK"] = "0"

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
   and c.post(f"/draft/{D}/Morning/complete", json={"rows": j["rows"]}).status_code == 422)
r = c.post(f"/sync/{D}/Night/preview", json={"rows": [{**by["INC0060001"], "state": "open", "root_cause": "", "fix": ""}]})
ok("sync notices late resolutions too", r.json()["resolved"] == ["INC0060001"])
sn._query = real_query

from app import draft as drafts_mod  # noqa: E402

# ---- unassigned tickets get an owner without anyone clicking
os.environ["SN_WRITEBACK"] = "1"
fsn.INCIDENTS[:] = [inc("INC0096001", "2 - High", "Link down", "Router", "Surya"),
                    inc("INC0096002", "2 - High", "VPN down", "Router", ""),
                    inc("INC0096003", "4 - Low", "Mouse", "Laptop", "")]
fsn.MEMBERS.clear(); fsn.MEMBERS.update({"Surya": "u1", "Varsha": "u2"}); fsn.PATCHES.clear()
real_roster, drafts_mod.roster = drafts_mod.roster, lambda shift: ["Surya", "Varsha"]
done = drafts_mod.assign_new()
ok("new tickets assigned: same CI to the same person, the rest by load",
   done == {"INC0096002": "Surya", "INC0096003": "Varsha"})
ok("owned tickets are left alone", [p[0] for p in fsn.PATCHES] == ["id-INC0096002", "id-INC0096003"])
drafts_mod.roster = real_roster
os.environ["SN_WRITEBACK"] = "0"
fsn.INCIDENTS[:] = [inc("INC0097001", "1 - Critical", "Db down", "Db", "Surya")]
fsn.INCIDENTS[0]["work_notes"] = "2027-05-04 09:00:00 - Asha R (Work notes)\nRestarting the node\n\n"
noted = [{"incident": "INC0097001", "next_action": ""}, {"incident": "INC0097001", "next_action": "Call the vendor"}]
for r in noted:
    drafts_mod.add_progress([r])
ok("work note fills an empty next action", noted[0]["next_action"] == "Restarting the node")
ok("typed next action is kept, note goes under the status",
   noted[1]["next_action"] == "Call the vendor" and "Restarting the node" in noted[1]["progress"])

# ---- resolved in ServiceNow goes to the shift it was resolved in
os.environ["SHIFT_TZ"] = "Asia/Kolkata"
when = drafts_mod.datetime(2027, 8, 10, 5, 0, tzinfo=drafts_mod.sync._zone("SHIFT_TZ", "UTC"))
ok("after midnight belongs to the night before",
   drafts_mod.shift_of(when) == (drafts_mod.date(2027, 8, 9), "Night"))
fsn.INCIDENTS[:] = [inc("INC0095001", "1 - Critical", "Db down", "Db", "Asha")]
fsn.INCIDENTS[0].update(state="Resolved", resolved_at="2027-08-10 05:00:00", close_code="Disk full", close_notes="Cleared logs")
day = drafts_mod.date(2027, 8, 10)          # 05:00 UTC is 10:30 in India: the Morning shift
cf.save_shift(day, "Morning", [{"incident": "INC0095002", "priority": "P1", "ci": "Net", "status": "Still open",
                                "assignee": "Ben", "state": "open"}])
done = drafts_mod.publish_resolved(["INC0095001"])
got = {r["incident"]: r["state"] for r in cf.load_day(day)["shifts"]["Morning"]}
ok("resolved ticket is saved under its shift, open ones stay",
   done == ["INC0095001"] and got == {"INC0095001": "resolved", "INC0095002": "open"})
cf.save_shift(day, "Morning", [r for r in cf.load_day(day)["shifts"]["Morning"] if r["state"] == "open"])
ok("saving the screen keeps the closed ticket", len(cf.load_day(day)["shifts"]["Morning"]) == 2)

# ---- page shows P1/P2 only, related tickets fold into one line
os.environ["CONF_PRIORITIES"] = "P1,P2"
row = lambda n, p, **kw: {"incident": n, "priority": p, "ci": "Router", "status": "Link down", "assignee": "Asha",
                          "state": "open", **kw}
body = cf._render({"shifts": {"Morning": [row("INC0090001", "P1"), row("INC0090002", "P1", parent="INC0090001"),
                                          row("INC0090003", "P3")], "Afternoon": None, "Night": None}})
ok("page: low priority is counted, not listed", "INC0090003" not in body and "1 lower priority ticket(s)" in body)
ok("page: related ticket folds into the main one",
   body.count("<tr><td>P1</td>") == 1 and "1 related ticket(s)" in body and "INC0090002" in body)
body = cf._render({"shifts": {"Morning": [row("INC0090001", "P1", state="resolved"),
                                          row("INC0090002", "P1", parent="INC0090001")],
                              "Afternoon": None, "Night": None}})
ok("page: open ticket stays listed when its main one is resolved", body.count("<tr><td>P1</td>") == 2)
grouped = [row("INC0090001", "P1", assignee=""), row("INC0090002", "P1", assignee="", parent="INC0090001")]
drafts_mod.auto_assign(grouped, ["Ben", "Cara"])
ok("auto-assign: related tickets go to the same person", grouped[0]["assignee"] == grouped[1]["assignee"] != "")

print("ALL GOOD")
