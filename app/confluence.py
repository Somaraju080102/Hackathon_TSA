import os, re, html, json, hashlib, logging, requests
from datetime import date, timedelta

from concurrent.futures import ThreadPoolExecutor

# ---------- config (Codespaces secrets) ----------
MODE = os.environ.get("CONF_AUTH_MODE", "cloud").strip().lower()   # "cloud" or "datacenter"
_need = ["CONF_URL", "CONF_TOKEN", "CONF_SPACE", "CONF_PARENT_ID"] + (["CONF_EMAIL"] if MODE == "cloud" else [])
_missing = [k for k in _need if not os.environ.get(k, "").strip()]
if _missing:
    raise RuntimeError("Missing environment variables: " + ", ".join(_missing) +
                       ". Set them as Codespaces secrets and restart the Codespace.")

BASE = os.environ["CONF_URL"].strip().rstrip("/")   # Cloud: https://name.atlassian.net/wiki  Data Center: no /wiki
SPACE = os.environ["CONF_SPACE"].strip()
PARENT = os.environ["CONF_PARENT_ID"].strip()
TIMEOUT = 20


class _Session(requests.Session):
    def request(self, *a, **kw):
        kw.setdefault("timeout", TIMEOUT)
        return super().request(*a, **kw)


# ---------- auth ----------
S = _Session()
S.headers["Accept"] = "application/json"
if MODE == "datacenter":
    S.headers["Authorization"] = "Bearer " + os.environ["CONF_TOKEN"].strip()    # Personal Access Token
else:
    S.auth = (os.environ["CONF_EMAIL"].strip(), os.environ["CONF_TOKEN"].strip())  # email + API token

# Confluence Cloud removed the v1 page and property endpoints (410), so Cloud uses v2.
# Data Center has no v2, so it keeps v1. Search and labels are v1 on both.
CLOUD = MODE != "datacenter"
V1 = BASE + "/rest/api"
V2 = BASE + "/api/v2"

log = logging.getLogger("handover.confluence")

PROP = "handover"
SHIFTS = ["Morning", "Afternoon", "Night"]
TITLE_FMT = "%B %d %Y"   # "November 30 2026" -> change to match your page titles
SECTIONS = ("Open", "Unassigned", "Closed")
UNASSIGNED = "(unassigned)"          # what the sync puts in Assigned To when ServiceNow has nobody
CANCELED_SN_STATES = {"canceled", "cancelled"}                 # nothing to hand over
CLOSED_SN_STATES = {"resolved", "closed"} | CANCELED_SN_STATES
MARKER = "Managed by the handover app"   # written on every page the app makes


class Conflict(Exception):
    """Another write got in between our read and write."""


class Stale(Exception):
    """The shift changed after the browser loaded it."""


class NotFound(Exception):
    """No handover page with that id."""


class NoAccess(Exception):
    """Confluence does not accept the login, or the account cannot see the space."""


def _title(day):
    return day.strftime(TITLE_FMT)


def _label(s):
    return re.sub(r"[^a-z0-9_-]", "-", s.lower()).strip("-")


def _cell(s):
    return html.escape(s or "").replace("\n", "<br/>")


def _plain(storage_html, n=300):
    text = re.sub(r"<[^>]+>", " ", storage_html)
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:n]


def _empty(day):
    return {"date": day.isoformat(), "shifts": {s: None for s in SHIFTS}}


def _sorted(rows):
    return sorted(rows, key=lambda r: r["priority"])


def _state(r):
    """Resolved in the app wins, then the ServiceNow state, else Open (hand-typed rows)."""
    if r.get("state") == "resolved":
        return "Resolved"
    return r.get("sn_state") or "Open"


def _section(r):
    """Closed if resolved in the app or in ServiceNow, else Unassigned if nobody has it, else Open."""
    if r.get("state") == "resolved" or (r.get("sn_state") or "").strip().lower() in CLOSED_SN_STATES:
        return "Closed"
    if (r.get("assignee") or "").strip() in ("", UNASSIGNED):
        return "Unassigned"
    return "Open"


def _table(rows):
    out = ["<table><tbody><tr><th>Priority</th><th>Incident Number</th><th>State</th>"
           "<th>Configuration Item</th><th>Current Status</th><th>Shift Update</th>"
           "<th>Next Action</th><th>Assigned To</th></tr>"]
    for r in rows:
        status = _cell(r.get("status"))
        if r.get("state") == "resolved":
            status += (f"<br/><strong>RESOLVED.</strong> "
                       f"<strong>Root cause:</strong> {_cell(r.get('root_cause'))}<br/>"
                       f"<strong>Fix:</strong> {_cell(r.get('fix'))}")
        out.append(f"<tr><td>{_cell(r.get('priority'))}</td><td>{_cell(r.get('incident'))}</td>"
                   f"<td>{_cell(_state(r))}</td><td>{_cell(r.get('ci'))}</td><td>{status}</td>"
                   f"<td>{_cell(r.get('update'))}</td>"
                   f"<td>{_cell(r.get('next_action'))}</td><td>{_cell(r.get('assignee'))}</td></tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _render(data):
    parts = [f"<p><em>{MARKER}. Please edit through the app, "
             "manual changes here will be overwritten.</em></p>"]
    for s in SHIFTS:
        rows = data["shifts"].get(s)
        parts.append(f"<h2>{s}</h2>")
        if rows is None:
            parts.append("<p>No entries yet.</p>")
            continue
        for sec in SECTIONS:
            picked = [r for r in rows if _section(r) == sec]
            parts.append(f"<h3>{sec} ({len(picked)})</h3>")
            parts.append(_table(picked) if picked else "<p>None</p>")
    return "".join(parts)


# ---------- pages and page properties (the only part that differs between Cloud and Data Center) ----------
_space_ids = {}


def _space_id():
    """Cloud v2 wants the space's numeric id, not its key."""
    if SPACE not in _space_ids:
        r = S.get(f"{V2}/spaces", params={"keys": SPACE})
        if r.status_code in (401, 403, 404):   # Cloud answers 404 here when the token is wrong or revoked
            raise NoAccess(f"Confluence did not accept the login, or it cannot see space {SPACE}. "
                           "Check CONF_EMAIL and CONF_TOKEN in .env, then restart the app.")
        r.raise_for_status()
        found = r.json()["results"]
        if not found:
            raise ValueError(f"Confluence space {SPACE} was not found. Check CONF_SPACE and the permissions.")
        _space_ids[SPACE] = found[0]["id"]
    return _space_ids[SPACE]


def _find_page(day):
    if CLOUD:
        r = S.get(f"{V2}/pages", params={"space-id": _space_id(), "title": _title(day), "status": "current"})
    else:
        r = S.get(f"{V1}/content", params={"spaceKey": SPACE, "title": _title(day),
                                           "type": "page", "expand": "version"})
    r.raise_for_status()
    res = r.json()["results"]
    return res[0] if res else None


def _page_with_body(page_id):
    """{title, _links, body: {storage: {value}}} on both Cloud and Data Center."""
    if CLOUD:
        r = S.get(f"{V2}/pages/{page_id}", params={"body-format": "storage"})
    else:
        r = S.get(f"{V1}/content/{page_id}", params={"expand": "body.storage"})
    if r.status_code == 404:
        raise NotFound()
    r.raise_for_status()
    return r.json()


def _create_page(day):
    body = _render(_empty(day))
    if CLOUD:
        r = S.post(f"{V2}/pages", json={
            "spaceId": _space_id(), "status": "current", "title": _title(day), "parentId": PARENT,
            "body": {"representation": "storage", "value": body}})
    else:
        r = S.post(f"{V1}/content", json={
            "type": "page", "title": _title(day), "space": {"key": SPACE}, "ancestors": [{"id": PARENT}],
            "body": {"storage": {"value": body, "representation": "storage"}}})
    r.raise_for_status()
    return r.json()


def _get_data(page_id):
    """(data, property). (None, None) if the page has no handover data."""
    if CLOUD:
        r = S.get(f"{V2}/pages/{page_id}/properties", params={"key": PROP})
    else:
        r = S.get(f"{V1}/content/{page_id}/property/{PROP}")
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    j = r.json()
    if CLOUD:
        if not j["results"]:
            return None, None
        j = j["results"][0]
    return j["value"], {"id": j.get("id"), "version": j["version"]["number"]}


def _check_write(r):
    if r.status_code == 409:
        raise Conflict()
    r.raise_for_status()


def _write(page_id, title, page_version, data, prop):
    """Save the data property first (it guards against races), then the visible page."""
    value = {"key": PROP, "value": data}
    if prop is not None:
        value["version"] = {"number": prop["version"] + 1}
    if CLOUD:
        url = f"{V2}/pages/{page_id}/properties"
        r = S.post(url, json=value) if prop is None else S.put(f"{url}/{prop['id']}", json=value)
    else:
        url = f"{V1}/content/{page_id}/property"
        r = S.post(url, json=value) if prop is None else S.put(f"{url}/{PROP}", json=value)
    _check_write(r)

    version = {"number": page_version + 1}
    if CLOUD:
        r = S.put(f"{V2}/pages/{page_id}", json={
            "id": page_id, "status": "current", "title": title, "version": version,
            "body": {"representation": "storage", "value": _render(data)}})
    else:
        r = S.put(f"{V1}/content/{page_id}", json={
            "id": page_id, "type": "page", "title": title, "version": version,
            "body": {"storage": {"value": _render(data), "representation": "storage"}}})
    _check_write(r)


def _add_labels(page_id, rows):
    names = {"handover-day"} | {_label(r["incident"]) for r in rows}
    labels = [{"prefix": "global", "name": n} for n in names if n]
    r = S.post(f"{V1}/content/{page_id}/label", json=labels)
    if not r.ok:   # the shift itself is saved, but search will not find it
        log.warning("Could not add labels to Confluence page %s: %s", page_id, r.status_code)


# ---------- shifts ----------
def load_day(day):
    page = _find_page(day)
    if not page:
        return None
    data, _ = _get_data(page["id"])
    return data


def _carry_over(day, shift):
    """Open rows from the most recent saved shift before this one (looks back up to 7 days)."""
    d, i = day, SHIFTS.index(shift)
    cache = {}
    for _ in range(7 * len(SHIFTS)):
        i -= 1
        if i < 0:
            i = len(SHIFTS) - 1
            d -= timedelta(days=1)
        if d not in cache:
            cache[d] = load_day(d)
        data = cache[d]
        rows = data["shifts"].get(SHIFTS[i]) if data else None
        if rows is not None:
            return [r for r in rows if r["state"] != "resolved"
                    and (r.get("sn_state") or "").lower() not in CANCELED_SN_STATES]
    return []


def shift_version(rows):
    """Fingerprint of a saved shift (None = never saved), used to spot a stale save."""
    raw = json.dumps(rows, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def get_shift(day, shift):
    data = load_day(day)
    rows = data["shifts"].get(shift) if data else None
    if rows is not None:
        return {"rows": _sorted(rows), "carried": False, "version": shift_version(rows)}
    return {"rows": _sorted(_carry_over(day, shift)), "carried": True, "version": shift_version(None)}


def page_url(page):
    return BASE + page.get("_links", {}).get("webui", "")


def update_shift(day, shift, change):
    """Read the shift, apply change(current_rows, carried) -> new_rows, write it back.
    The read and write happen inside one retry loop, so a save from the app between
    our read and our write is never lost: we re-read and re-apply on a conflict.
    current_rows is the saved shift, or the carry-over from the previous shift if it
    was never saved. Returns (new_rows, page_url)."""
    for _ in range(3):   # retry on version conflicts
        page = _find_page(day)
        data, prop = None, None
        if page is None:
            page = _create_page(day)
        else:
            data, prop = _get_data(page["id"])
            if data is None:
                body = _page_with_body(page["id"])["body"]["storage"]["value"]
                if body.strip() and MARKER not in body:
                    raise ValueError(f'A Confluence page titled "{page["title"]}" already exists and was not made '
                                     "by this app. Rename or move it, then save again.")
        if data is None:
            data = _empty(day)
        current = data["shifts"].get(shift)
        carried = current is None
        if carried:
            current = _carry_over(day, shift)
        rows = _sorted(change([dict(r) for r in current], carried))
        data["shifts"][shift] = rows
        try:
            _write(page["id"], page["title"], page["version"]["number"], data, prop)
        except Conflict:
            continue
        _add_labels(page["id"], rows)
        return rows, page_url(page)
    raise Conflict()


def save_shift(day, shift, rows, version=None):
    """version is what get_shift returned to the browser; None (scripts) skips the check."""
    def change(current, carried):
        stored = None if carried else current
        # stored == rows: our own earlier attempt already landed, so this is not someone else's change
        if version is not None and shift_version(stored) != version and stored != _sorted(rows):
            raise Stale("Someone else saved this shift after you opened it. Copy anything you typed, "
                        "reload the page to see their changes, then save again.")
        return rows

    return update_shift(day, shift, change)


# ---------- search ----------
def search_handovers(q=None, label=None, limit=10):
    clauses = [f"ancestor = {PARENT}", "type = page"]
    if label:
        clauses.append(f'label = "{_label(label)}"')
    if q:
        safe = q.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'text ~ "{safe}"')
    cql = " and ".join(clauses) + " order by created desc"

    r = S.get(f"{V1}/content/search",
              params={"cql": cql, "limit": limit, "expand": "body.storage"})
    r.raise_for_status()
    return [
        {"id": p["id"], "title": p["title"],
         "url": page_url(p),
         "preview": _plain(p["body"]["storage"]["value"])}
        for p in r.json()["results"]
    ]


def get_handover(page_id):
    """One handover page. Other pages the token can see are not served."""
    data, _ = _get_data(page_id)
    if data is None:
        raise NotFound()
    page = _page_with_body(page_id)
    return {"id": page_id, "title": page["title"], "url": page_url(page), "body": page["body"], "data": data}


def recent_days(limit=100):
    """(page, data) of the newest handover day pages that have data."""
    r = S.get(f"{BASE}/rest/api/content/search", params={
        "cql": f'ancestor = {PARENT} and type = page and label = "handover-day" order by created desc',
        "limit": limit})
    r.raise_for_status()
    with ThreadPoolExecutor(max_workers=8) as ex:
        loaded = list(ex.map(lambda p: (p, _get_data(p["id"])[0]), r.json()["results"]))
    return [(p, data) for p, data in loaded if data]


def search_incidents(term, max_pages=60):
    """Search day pages, then return the matching incident rows, newest first."""
    term = term.strip()
    words = [w.lower() for w in term.split()]
    if not words:
        return []

    clauses = [f"ancestor = {PARENT}", "type = page", 'label = "handover-day"']
    if re.fullmatch(r"[A-Za-z]{3,4}\d{5,10}", term):
        clauses.append(f'label = "{_label(term)}"')
    else:
        longest = re.sub(r"[^\w-]", " ", max(words, key=len)).strip()
        if not longest:
            return []
        clauses.append(f'text ~ "{longest}*"')
    cql = " and ".join(clauses) + " order by created desc"

    r = S.get(f"{V1}/content/search",
              params={"cql": cql, "limit": max_pages})
    r.raise_for_status()
    pages = r.json()["results"]

    def fetch(p):
        data, _ = _get_data(p["id"])
        return p, data

    with ThreadPoolExecutor(max_workers=5) as ex:
        loaded = list(ex.map(fetch, pages))

    out = []
    for p, data in loaded:
        if not data:
            continue
        entries = {}   # incident -> its entries across shifts, in shift order
        for s in SHIFTS:
            for row in data["shifts"].get(s) or []:
                entries.setdefault(row["incident"], []).append((s, row))
        for history in entries.values():
            hay = " ".join(
                str(row.get(k, "")) for _, row in history for k in
                ("incident", "ci", "status", "update", "next_action", "assignee", "root_cause", "fix")
            ).lower()
            if not all(w in hay for w in words):
                continue
            s, row = history[-1]          # show the latest entry of that day
            row = dict(row)
            for k in ("ci", "assignee"):  # fill blanks from earlier entries
                if not row.get(k):
                    row[k] = next((r.get(k) for _, r in reversed(history) if r.get(k)), "")
            out.append({"day": data["date"], "shift": s,
                        "url": page_url(p), **row})

    out.sort(key=lambda x: (x["day"], SHIFTS.index(x["shift"])), reverse=True)
    return out
