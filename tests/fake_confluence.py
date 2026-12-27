"""Tiny in-memory stand-in for the Confluence REST API, only the calls the handover app uses.

/wiki/... behaves like Confluence Cloud: pages and properties are on v2, search and labels on v1,
and the removed v1 page endpoints answer 410. /rest/api/... behaves like Data Center (v1 only).
"""
import itertools
import json
import re

from fastapi import FastAPI, Request, Response

app = FastAPI()
PAGES, PROPS, LABELS = {}, {}, {}
_ids = itertools.count(1000)
SPACE_KEY, SPACE_ID, PARENT_ID = "T", "900", "1"
DC = "/rest/api"
CLOUD_V1 = "/wiki/rest/api"
V2 = "/wiki/api/v2"


def J(obj, code=200):
    return Response(json.dumps(obj), code, media_type="application/json")


def view(p, body=True):
    return {"id": p["id"], "title": p["title"], "type": "page", "version": {"number": p["v"]},
            "spaceId": SPACE_ID, "parentId": PARENT_ID,
            "body": {"storage": {"value": p["body"]}} if body else {},
            "_links": {"webui": f"/spaces/T/pages/{p['id']}"}}


def new_page(title, body):
    if any(p["title"] == title for p in PAGES.values()):
        return J({"message": "A page with this title already exists"}, 400)
    pid = str(next(_ids))
    PAGES[pid] = {"id": pid, "title": title, "v": 1, "body": body}
    LABELS[pid] = set()
    return J(view(PAGES[pid]))


def change_page(pid, title, version, body):
    p = PAGES[pid]
    if version != p["v"] + 1:
        return J({"message": "version conflict"}, 409)
    p.update(title=title, v=version, body=body)
    return J(view(p))


def change_prop(pid, key, version, value):
    current = PROPS[(pid, key)][1]
    if version != current + 1:
        return J({"message": "version conflict"}, 409)
    PROPS[(pid, key)] = (value, version)
    return J({"key": key})


# ---------- search and labels: v1 on both ----------
def search(cql: str, limit: int = 25):
    labels = re.findall(r'label = "([^"]+)"', cql)
    words = [w.lower() for w in re.findall(r'text ~ "([^"*]+)\*?"', cql)]
    out = []
    for p in PAGES.values():
        if not all(l in LABELS[p["id"]] for l in labels):
            continue
        if all(w in (p["title"] + " " + p["body"]).lower() for w in words):
            out.append(view(p))
    return J({"results": out[:limit]})


async def add_labels(pid: str, req: Request):
    for l in await req.json():
        LABELS[pid].add(l["name"])
    return J({})


for prefix in (DC, CLOUD_V1):      # before the /content/{pid} routes, or "search" would be read as an id
    app.get(prefix + "/content/search")(search)
    app.post(prefix + "/content/{pid}/label")(add_labels)


# ---------- Cloud: the old v1 page endpoints are gone ----------
def gone():
    return J({"message": "This deprecated endpoint has been removed"}, 410)


for path in ("/content", "/content/{pid}", "/content/{pid}/property", "/content/{pid}/property/{key}"):
    app.api_route(CLOUD_V1 + path, methods=["GET", "POST", "PUT"])(gone)


# ---------- Cloud v2 ----------
@app.get(V2 + "/spaces")
def spaces(keys: str = ""):
    return J({"results": [{"id": SPACE_ID, "key": SPACE_KEY}] if keys == SPACE_KEY else []})


@app.get(V2 + "/pages")
def v2_find(request: Request, title: str = ""):
    in_space = request.query_params.get("space-id") == SPACE_ID
    return J({"results": [view(p, body=False) for p in PAGES.values() if in_space and p["title"] == title]})


@app.get(V2 + "/pages/{pid}")
def v2_page(pid: str, request: Request):
    if pid not in PAGES:
        return J({}, 404)
    return J(view(PAGES[pid], body=request.query_params.get("body-format") == "storage"))


@app.post(V2 + "/pages")
async def v2_create(req: Request):
    j = await req.json()
    if j.get("spaceId") != SPACE_ID or j.get("parentId") != PARENT_ID or j["body"]["representation"] != "storage":
        return J({"message": "bad request"}, 400)
    return new_page(j["title"], j["body"]["value"])


@app.put(V2 + "/pages/{pid}")
async def v2_update(pid: str, req: Request):
    j = await req.json()
    if j.get("id") != pid or j.get("status") != "current" or j["body"]["representation"] != "storage":
        return J({"message": "bad request"}, 400)
    return change_page(pid, j["title"], j["version"]["number"], j["body"]["value"])


@app.get(V2 + "/pages/{pid}/properties")
def v2_props(pid: str, key: str = ""):
    if pid not in PAGES:
        return J({}, 404)
    v = PROPS.get((pid, key))
    return J({"results": [{"id": f"prop-{pid}", "key": key, "value": v[0], "version": {"number": v[1]}}] if v else []})


@app.post(V2 + "/pages/{pid}/properties")
async def v2_add_prop(pid: str, req: Request):
    j = await req.json()
    if (pid, j["key"]) in PROPS:
        return J({"message": "property exists"}, 409)
    PROPS[(pid, j["key"])] = (j["value"], 1)
    return J({"id": f"prop-{pid}", "key": j["key"]})


@app.put(V2 + "/pages/{pid}/properties/{prop_id}")
async def v2_change_prop(pid: str, prop_id: str, req: Request):
    j = await req.json()
    if prop_id != f"prop-{pid}":
        return J({}, 404)
    return change_prop(pid, j["key"], j["version"]["number"], j["value"])


# ---------- Data Center v1 ----------
@app.get(DC + "/content")
def find(title: str = "", spaceKey: str = ""):
    return J({"results": [view(p) for p in PAGES.values() if p["title"] == title and spaceKey == SPACE_KEY]})


@app.post(DC + "/content")
async def create(req: Request):
    j = await req.json()
    return new_page(j["title"], j["body"]["storage"]["value"])


@app.get(DC + "/content/{pid}")
def get_page(pid: str):
    return J(view(PAGES[pid])) if pid in PAGES else J({}, 404)


@app.put(DC + "/content/{pid}")
async def put_page(pid: str, req: Request):
    j = await req.json()
    return change_page(pid, j["title"], j["version"]["number"], j["body"]["storage"]["value"])


@app.get(DC + "/content/{pid}/property/{key}")
def get_prop(pid: str, key: str):
    v = PROPS.get((pid, key))
    return J({"key": key, "value": v[0], "version": {"number": v[1]}}) if v else J({}, 404)


@app.post(DC + "/content/{pid}/property")
async def post_prop(pid: str, req: Request):
    j = await req.json()
    PROPS[(pid, j["key"])] = (j["value"], 1)
    return J({"key": j["key"]})


@app.put(DC + "/content/{pid}/property/{key}")
async def put_prop(pid: str, key: str, req: Request):
    j = await req.json()
    return change_prop(pid, key, j["version"]["number"], j["value"])
