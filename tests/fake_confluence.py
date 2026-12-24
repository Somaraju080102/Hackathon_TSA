"""Tiny in-memory stand-in for the Confluence REST API, only the calls the handover app uses."""
import itertools
import json
import re

from fastapi import FastAPI, Request, Response

app = FastAPI()
PAGES, PROPS, LABELS = {}, {}, {}
_ids = itertools.count(1000)
P = "/wiki/rest/api"      # v1: only search and labels are left on Cloud
V2 = "/wiki/api/v2"


def J(obj, code=200):
    return Response(json.dumps(obj), code, media_type="application/json")


def view(p):
    return {"id": p["id"], "title": p["title"], "type": "page", "version": {"number": p["v"]},
            "body": {"storage": {"value": p["body"]}},
            "_links": {"webui": f"/spaces/T/pages/{p['id']}"}}


@app.get(V2 + "/spaces")
def spaces(keys: str = ""):
    return J({"results": [{"id": "77", "key": "T"}] if keys == "T" else []})


@app.get(V2 + "/pages")
def find(req: Request, title: str = ""):
    if req.query_params.get("space-id") != "77":
        return J({"message": "bad space-id"}, 400)
    return J({"results": [view(p) for p in PAGES.values() if p["title"] == title]})


@app.post(V2 + "/pages")
async def create(req: Request):
    j = await req.json()
    if j["spaceId"] != "77" or j["parentId"] != "1":
        return J({"message": "bad space or parent"}, 400)
    if any(p["title"] == j["title"] for p in PAGES.values()):
        return J({"message": "A page with this title already exists"}, 400)
    pid = str(next(_ids))
    PAGES[pid] = {"id": pid, "title": j["title"], "v": 1, "body": j["body"]["value"]}
    LABELS[pid] = set()
    return J(view(PAGES[pid]))


@app.get(P + "/content/search")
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


@app.get(V2 + "/pages/{pid}")
def get_page(pid: str):
    return J(view(PAGES[pid])) if pid in PAGES else J({}, 404)


@app.put(V2 + "/pages/{pid}")
async def put_page(pid: str, req: Request):
    j = await req.json()
    p = PAGES[pid]
    if j["version"]["number"] != p["v"] + 1:
        return J({"message": "version conflict"}, 409)
    p.update(title=j["title"], v=p["v"] + 1, body=j["body"]["value"])
    return J(view(p))


@app.get(V2 + "/pages/{pid}/properties")
def get_prop(pid: str, key: str):
    v = PROPS.get((pid, key))
    return J({"results": [{"id": f"prop-{key}", "key": key, "value": v[0], "version": {"number": v[1]}}] if v else []})


@app.post(V2 + "/pages/{pid}/properties")
async def post_prop(pid: str, req: Request):
    j = await req.json()
    if (pid, j["key"]) in PROPS:
        return J({"message": "property exists"}, 409)
    PROPS[(pid, j["key"])] = (j["value"], 1)
    return J({"key": j["key"]})


@app.put(V2 + "/pages/{pid}/properties/{prop_id}")
async def put_prop(pid: str, prop_id: str, req: Request):
    j = await req.json()
    key = prop_id.removeprefix("prop-")
    cur = PROPS[(pid, key)][1]
    if j["version"]["number"] != cur + 1:
        return J({"message": "version conflict"}, 409)
    PROPS[(pid, key)] = (j["value"], cur + 1)
    return J({"key": key})


@app.post(P + "/content/{pid}/label")
async def add_labels(pid: str, req: Request):
    for l in await req.json():
        LABELS[pid].add(l["name"])
    return J({})


@app.api_route(P + "/content{rest:path}", methods=["GET", "POST", "PUT"])
def gone(rest: str):
    """Everything else under v1 /content answers 410, as Confluence Cloud does now."""
    return J({"message": "This deprecated endpoint has been removed."}, 410)
