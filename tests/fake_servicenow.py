"""Tiny stand-in for the ServiceNow Table API (incident table only)."""
import base64
import json
import re
from datetime import datetime, timedelta

from fastapi import FastAPI, Request, Response

app = FastAPI()
USER, PASS = "sync.user", "test-pass"
INCIDENTS = []      # tests fill this; display-value fields plus "active" and "group" (not returned)
                    # date-times are written in UTC, as ServiceNow stores them
HIDDEN = ("active", "group")
DONE = {"Resolved", "Closed", "Canceled"}
CALLS = []          # (query, offset) of every call, for assertions


def J(obj, code=200):
    return Response(json.dumps(obj), code, media_type="application/json")


def field(name, v):
    """One field the way sysparm_display_value=all sends it: shown text plus stored value."""
    if v is None or isinstance(v, dict):
        return v
    shown = v
    if name in ("opened_at", "resolved_at") and v:      # this user's profile is 8 hours behind UTC
        shown = str(datetime.strptime(v, "%Y-%m-%d %H:%M:%S") - timedelta(hours=8))
    return {"display_value": shown, "value": v}


@app.get("/api/now/table/incident")
def incident(request: Request, sysparm_query: str = "", sysparm_limit: int = 10, sysparm_offset: int = 0,
             sysparm_fields: str = "", sysparm_display_value: str = "false"):
    auth = request.headers.get("authorization", "")
    if auth != "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode():
        return J({"error": {"message": "User Not Authenticated"}}, 401)
    CALLS.append((sysparm_query, sysparm_offset))
    q = sysparm_query
    m = re.search(r"assignment_group\.name=([^^]*)", q)
    rows = [i for i in INCIDENTS if m is None or i.get("group") == m.group(1)]
    if "active=true" in q:
        rows = [i for i in rows if i["active"]]
    if "assigned_toISEMPTY" in q:
        rows = [i for i in rows if not i.get("assigned_to")]
    if "stateNOT IN6,7,8" in q:
        rows = [i for i in rows if i["state"] not in DONE]
    if "stateIN6,7" in q:      # resolved-in-window query; the fake ignores the dates
        rows = [i for i in rows if i["state"] in ("Resolved", "Closed")]
    if q.startswith("numberIN"):  # look up specific tickets, whatever their group or state
        wanted = q[len("numberIN"):].split(",")
        rows = [i for i in INCIDENTS if i["number"] in wanted]
    one = re.match(r"number=([^^]*)", q)    # one ticket, for the owner write-back
    if one:
        rows = [{**i, "sys_id": "id-" + i["number"]} for i in rows if i["number"] == one.group(1)]
    page = rows[sysparm_offset:sysparm_offset + sysparm_limit]
    out = []
    for i in page:
        record = {k: v for k, v in i.items() if k not in HIDDEN}
        if "assignment_group" in sysparm_fields.split(","):
            record["assignment_group"] = i.get("group", "")
        if sysparm_display_value == "all":
            record = {k: field(k, v) for k, v in record.items()}
        out.append(record)
    return J({"result": out})


MEMBERS = {}        # group member name -> user sys_id
PATCHES = []        # (sys_id, body) of every change


def authorized(request):
    return request.headers.get("authorization", "") == "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()


@app.get("/api/now/table/sys_user_grmember")
def members(request: Request):
    if not authorized(request):
        return J({}, 401)
    return J({"result": [{"user": uid, "user.name": name} for name, uid in MEMBERS.items()]})


@app.patch("/api/now/table/incident/{sys_id}")
async def change(sys_id: str, request: Request):
    if not authorized(request):
        return J({}, 401)
    PATCHES.append((sys_id, await request.json()))
    return J({"result": {"sys_id": sys_id}})
