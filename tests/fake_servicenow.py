"""Tiny stand-in for the ServiceNow Table API (incident table only)."""
import base64
import json
import re

from fastapi import FastAPI, Request, Response

app = FastAPI()
USER, PASS = "sync.user", "test-pass"
INCIDENTS = []      # tests fill this; display-value fields plus "active" and "group" (not returned)
HIDDEN = ("active", "group")
DONE = {"Resolved", "Closed", "Canceled"}
CALLS = []          # (query, offset) of every call, for assertions


def J(obj, code=200):
    return Response(json.dumps(obj), code, media_type="application/json")


@app.get("/api/now/table/incident")
def incident(request: Request, sysparm_query: str = "", sysparm_limit: int = 10, sysparm_offset: int = 0):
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
    m = re.match(r"numberIN([^^]*)", q)
    if m:
        rows = [i for i in rows if i["number"] in m.group(1).split(",")]
    n = re.match(r"number=([^^]*)", q)
    if n:
        rows = [{**i, "sys_id": "id-" + i["number"]} for i in rows if i["number"] == n.group(1)]
    page = rows[sysparm_offset:sysparm_offset + sysparm_limit]
    return J({"result": [{k: v for k, v in i.items() if k not in HIDDEN} for i in page]})


MEMBERS = {}        # group member name -> user sys_id
PATCHES = []        # (sys_id, body) of every change


def _authorized(request):
    return request.headers.get("authorization", "") == "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()


@app.get("/api/now/table/sys_user_grmember")
def member(request: Request, sysparm_query: str = ""):
    if not _authorized(request):
        return J({}, 401)
    return J({"result": [{"user": uid, "user.name": name} for name, uid in MEMBERS.items()]})


@app.patch("/api/now/table/incident/{sys_id}")
async def change(sys_id: str, request: Request):
    if not _authorized(request):
        return J({}, 401)
    PATCHES.append((sys_id, await request.json()))
    return J({"result": {"sys_id": sys_id}})
