"""ServiceNow client for the handover app. Reads only, unless SN_WRITEBACK=1 (owner and work note).

Pulls three sets of incidents for the assignment group:
  1. open: active and not Resolved/Closed/Canceled, of any age (no shift time filter)
  2. unassigned: the same, with assigned_to empty
  3. closed: resolved or closed during the shift window
and maps them to handover rows.

Settings (Codespaces secrets / environment variables):
  SN_URL       https://devXXXXX.service-now.com   (no trailing slash needed)
  SN_USER      integration user (read-only roles are enough)
  SN_PASS      its password
  SERVICENOW_ASSIGNMENT_GROUP  assignment group name (required; SN_GROUP is still read as a fallback)
  SN_TZ        time zone of the SN_USER profile in ServiceNow (default UTC). Only used to narrow
               the resolved-ticket query; times are checked against ServiceNow's stored UTC values,
               so it does not have to be exact.
  SN_RCA_FIELD field used as root cause (default close_code, e.g. u_root_cause on many instances)
  SN_FIX_FIELD field used as fix        (default close_notes)
  SN_MOCK=1    use the sample tickets below, no ServiceNow call
  SN_WRITEBACK=1  set assigned_to and a work note when an owner is chosen in a handover draft
"""
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

PAGE_SIZE = 200
MAX_ROWS = 1000
TIMEOUT = 20
TZ_SLACK = timedelta(hours=14)     # widest gap between SN_TZ and the real profile time zone
RESOLVED_STATES = {"resolved", "closed"}
# Resolved (6) incidents stay active=true until they close, so "open" also excludes these states.
NOT_OPEN_STATES = RESOLVED_STATES | {"canceled", "cancelled"}
OPEN_FILTER = "^stateNOT IN6,7,8"      # 6 Resolved, 7 Closed, 8 Canceled

log = logging.getLogger("handover.servicenow")

# Sample tickets in the same shape ServiceNow's Table API returns (display values on)
MOCK_TICKETS = [
    {"number": "INC0010101", "priority": "1 - Critical", "state": "In Progress",
     "short_description": "Members unable to log in to the portal, authentication timeouts",
     "cmdb_ci": "Member Portal", "assigned_to": "Soma", "close_code": "", "close_notes": ""},
    {"number": "INC0010102", "priority": "2 - High", "state": "In Progress",
     "short_description": "Claims API response time above 5 seconds",
     "cmdb_ci": "Claims API", "assigned_to": "Ravi Kumar", "close_code": "", "close_notes": ""},
    {"number": "INC0010103", "priority": "3 - Moderate", "state": "On Hold",
     "short_description": "Disk usage at 88 percent on reporting server",
     "cmdb_ci": "Reporting DB", "assigned_to": "Anita Rao", "close_code": "", "close_notes": ""},
    {"number": "INC0010104", "priority": "3 - Moderate", "state": "Resolved",
     "short_description": "Nightly batch job finished late, downstream feeds delayed",
     "cmdb_ci": "Batch Scheduler", "assigned_to": "Soma",
     "close_code": "Upstream file arrived 2 hours late",
     "close_notes": "Re-ran the batch manually and notified downstream teams"},
    {"number": "INC0010105", "priority": "4 - Low", "state": "Resolved",
     "short_description": "Grafana dashboard panel showing no data after upgrade",
     "cmdb_ci": "Grafana", "assigned_to": "", "close_code": "", "close_notes": ""},
]


class ServiceNowError(RuntimeError):
    """Configuration or response problem, shown to the user as a 503."""


def _zone(var, default):
    name = os.environ.get(var, default).strip() or default
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ServiceNowError(f"Unknown time zone in {var}: {name} (on Windows, install the tzdata package)")


def _cfg():
    missing = [k for k in ("SN_URL", "SN_USER", "SN_PASS") if not os.environ.get(k, "").strip()]
    if missing:
        raise ServiceNowError("ServiceNow settings are not set: " + ", ".join(missing))
    url = os.environ["SN_URL"].strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:      # a full page link pasted from the browser: keep only the site
        url = f"{parts.scheme}://{parts.netloc}"
    return url, (os.environ["SN_USER"].strip(), os.environ["SN_PASS"].strip())


def _group():
    group = (os.environ.get("SERVICENOW_ASSIGNMENT_GROUP", "").strip()
             or os.environ.get("SN_GROUP", "").strip())
    if not group:
        raise ServiceNowError("SERVICENOW_ASSIGNMENT_GROUP is not set")
    return group


def _still_open(tickets):
    """Belt and braces for OPEN_FILTER: drop tickets whose state reads Resolved/Closed/Canceled."""
    return [t for t in tickets if _s(t.get("state")).lower() not in NOT_OPEN_STATES]


def _rca_field():
    return os.environ.get("SN_RCA_FIELD", "close_code").strip() or "close_code"


def _fix_field():
    return os.environ.get("SN_FIX_FIELD", "close_notes").strip() or "close_notes"


def _sn_time(dt):
    """Aware datetime -> gs.dateGenerate() call in the integration user's time zone."""
    local = dt.astimezone(_zone("SN_TZ", "UTC"))
    return f"javascript:gs.dateGenerate('{local:%Y-%m-%d}','{local:%H:%M:%S}')"


def _get(url, auth, params):
    """GET with one retry on network errors and 5xx (a waking dev instance often 502s once)."""
    for attempt in (1, 2):
        try:
            r = requests.get(url, params=params, auth=auth, timeout=TIMEOUT,
                             headers={"Accept": "application/json"})
            if r.status_code >= 500 and attempt == 1:
                time.sleep(2)
                continue
            r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(2)


def _query(table_url, auth, query, fields, display="all"):
    """All records for an encoded query, following pages until fewer than PAGE_SIZE come back."""
    out, offset = [], 0
    while offset < MAX_ROWS:
        r = _get(table_url, auth, {
            "sysparm_query": query,
            "sysparm_fields": fields,
            "sysparm_display_value": display,   # "all" = shown text plus the stored (UTC) value
            "sysparm_exclude_reference_link": "true",
            "sysparm_limit": PAGE_SIZE,
            "sysparm_offset": offset,
        })
        try:
            batch = r.json()["result"]
        except (ValueError, KeyError):
            raise ServiceNowError("ServiceNow did not return JSON. The instance may be hibernating, "
                                  "open it in a browser to wake it up")
        out.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return out


def _fields():
    return ["number", "priority", "state", "short_description", "cmdb_ci", "assigned_to",
            "opened_at", "resolved_at", _rca_field(), _fix_field()]


def public_url():
    """Instance address for links in the page (no credentials)."""
    return os.environ.get("SN_URL", "").strip().rstrip("/")


def fetch_incidents(start=None, end=None):
    """Raw incidents for the group: open and unassigned ones of any age, plus those
    resolved or closed between start and end (if given)."""
    if os.environ.get("SN_MOCK") == "1":
        return [dict(t) for t in MOCK_TICKETS]

    url, auth = _cfg()
    group = _group()
    table = f"{url}/api/now/table/incident"
    fields = ",".join(_fields())
    base = f"assignment_group.name={group}^active=true"

    open_ = _still_open(_query(table, auth, f"{base}{OPEN_FILTER}^ORDERBYpriority", fields))
    unassigned = _still_open(_query(table, auth, f"{base}^assigned_toISEMPTY{OPEN_FILTER}^ORDERBYpriority",
                                    fields))
    closed = []
    if start and end:
        q = (f"stateIN6,7^assignment_group.name={group}^resolved_atBETWEEN"
             f"{_sn_time(start - TZ_SLACK)}@{_sn_time(end + TZ_SLACK)}^ORDERBYpriority")
        closed = [t for t in _query(table, auth, q, fields) if _between(t.get("resolved_at"), start, end)]

    log.info("ServiceNow returned for group %r: open %d (unassigned %d), closed in shift %d",
             group, len(open_), len(unassigned), len(closed))
    if not open_ and not unassigned:
        log.warning("ServiceNow returned no open tickets for group %r. If the group does have open "
                    "tickets, check the roles and ACLs of the ServiceNow integration user "
                    "(it needs read access to active incidents, e.g. itil or snc_read_only).", group)

    found = {}
    for t in open_ + unassigned + closed:
        found[_s(t.get("number"))] = t
    return list(found.values())


def fetch_history(since):
    """The group's incidents opened or resolved on or after the date `since`, newest first (read only)."""
    if os.environ.get("SN_MOCK") == "1":
        return []
    url, auth = _cfg()
    start = f"javascript:gs.dateGenerate('{since:%Y-%m-%d}','00:00:00')"
    query = (f"assignment_group.name={_group()}^opened_at>={start}^ORresolved_at>={start}"
             "^ORDERBYDESCopened_at")
    fields = ["number", "priority", "state", "short_description", "cmdb_ci", "assigned_to",
              "opened_at", "resolved_at", _rca_field(), _fix_field()]
    return _query(f"{url}/api/now/table/incident", auth, query, ",".join(fields))


NUMBER = re.compile(r"[A-Z]{3,4}\d{5,10}")
NOTE_HEAD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) - (.+?) \([^)\n]*\)[ \t]*$", re.M)
HANDOVER_NOTE = "Shift handover:"       # how the notes written by this app start


def fetch_by_number(numbers):
    """These incidents whatever their state, age or group (read only). Hand-typed numbers are simply not found."""
    numbers = sorted({n.strip().upper() for n in numbers if NUMBER.fullmatch(n.strip().upper())})[:200]
    if not numbers or os.environ.get("SN_MOCK") == "1":
        return []
    url, auth = _cfg()
    fields = ["number", "priority", "state", "short_description", "cmdb_ci", "assigned_to", "assignment_group",
              "opened_at", "resolved_at", "resolved_by", "work_notes", _rca_field(), _fix_field()]
    found = _query(f"{url}/api/now/table/incident", auth, "numberIN" + ",".join(numbers), ",".join(dict.fromkeys(fields)))
    return [t for t in found if _s(t.get("number")).upper() in numbers]


def _iso(text):
    """ServiceNow display time (in SN_TZ) -> ISO text with time zone, or None."""
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_zone("SN_TZ", "UTC")).isoformat()
    except ValueError:
        return None


def last_note(journal):
    """Newest work note a person wrote: {"at", "by", "text"} or None. The app's own notes are skipped."""
    heads = list(NOTE_HEAD.finditer(journal))
    for i, h in enumerate(heads):           # newest first
        text = journal[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(journal)].strip()
        if text and not text.startswith(HANDOVER_NOTE):
            return {"at": _iso(h.group(1)), "by": h.group(2).strip(), "text": text[:300]}
    return None


def live(numbers):
    """What ServiceNow says right now: {"tickets": {number: ...}, "new": open tickets of the group not in numbers}."""
    tickets = {}
    for t in fetch_by_number(numbers):
        r, group = to_row(t), _s(t.get("assignment_group"))
        tickets[r["incident"]] = {
            "sn_state": r["sn_state"], "priority": r["priority"], "assignee": r["assignee"],
            "resolved": r["snow_resolved"], "root_cause": r["root_cause"], "fix": r["fix"],
            "resolved_by": _s(t.get("resolved_by")) or r["assignee"],
            "opened_at": opened.isoformat() if (opened := _utc(t.get("opened_at"))) else None, "note": last_note(_s(t.get("work_notes"))),
            "moved_to": group if group and group.lower() != _group().lower() else "",
            "url": f"{_cfg()[0]}/nav_to.do?uri=" + quote(f"incident.do?sysparm_query=number={r['incident']}", safe=""),
        }
    new = []
    if os.environ.get("SN_MOCK") != "1":
        url, auth = _cfg()
        known = {n.strip().upper() for n in numbers}
        found = _still_open(_query(f"{url}/api/now/table/incident", auth,
                                   f"assignment_group.name={_group()}^active=true{OPEN_FILTER}^ORDERBYpriority",
                                   "number,priority,state,short_description"))
        new = [{"incident": r["incident"], "priority": r["priority"], "status": r["status"]}
               for r in map(to_row, found) if r["incident"] not in known]
    return {"tickets": tickets, "new": new}


def _priority(p):
    return {"1": "P1", "2": "P2", "3": "P3"}.get((p or "3")[:1], "P4")


def _s(v):
    if isinstance(v, dict):        # reference fields if display_value comes back as an object
        v = v.get("display_value", "")
    return v.strip() if isinstance(v, str) else ""


def _utc(v):
    """A ServiceNow date-time as an aware datetime, or None. ServiceNow sends the stored value in UTC;
    a plain string is what the SN_TZ user would see."""
    if isinstance(v, dict):
        text, zone = v.get("value", ""), timezone.utc
    else:
        text, zone = v, _zone("SN_TZ", "UTC")
    try:
        return datetime.strptime(text or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone).astimezone(timezone.utc)
    except ValueError:
        return None


def _between(value, start, end):
    at = _utc(value)
    return at is None or start <= at <= end


def to_row(t):
    """One ServiceNow incident -> handover row (plus a 'snow_resolved' hint used by the merge)."""
    resolved = _s(t.get("state")).lower() in RESOLVED_STATES
    rca, fix = _s(t.get(_rca_field())), _s(t.get(_fix_field()))
    if rca.lower() == "none":      # how ServiceNow shows an empty choice field
        rca = ""
    opened = _utc(t.get("opened_at"))
    return {
        "priority": _priority(_s(t.get("priority"))),
        "incident": _s(t.get("number")).upper(),
        "ci": _s(t.get("cmdb_ci")),
        "status": _s(t.get("short_description")),
        "next_action": "",
        "assignee": _s(t.get("assigned_to")),
        "sn_state": _s(t.get("state")),      # New, In Progress, On Hold, Resolved...
        "opened_at": opened.isoformat() if opened else "",
        "state": "open",
        "root_cause": rca if resolved else "",
        "fix": fix if resolved else "",
        "snow_resolved": resolved,
    }


def pull_incidents(start=None, end=None):
    return [to_row(t) for t in fetch_incidents(start, end) if _s(t.get("number"))]


def lookup_incidents(numbers):
    """Current state of specific incidents, whatever their group or state, as {number: row}.
    Used for rows already in a handover that the group queries no longer return.
    None means nothing was checked (nothing to check, or sample-ticket mode)."""
    numbers = sorted({n for n in numbers if re.fullmatch(r"INC\d{5,10}", n)})
    if os.environ.get("SN_MOCK") == "1" or not numbers:
        return None
    url, auth = _cfg()
    fields = ",".join(_fields() + ["assignment_group"])
    found = {}
    for i in range(0, len(numbers), 100):
        query = "numberIN" + ",".join(numbers[i:i + 100])
        for t in _query(f"{url}/api/now/table/incident", auth, query, fields):
            row = to_row(t)
            row["group"] = _s(t.get("assignment_group"))
            found[row["incident"]] = row
    return found


def group_name():
    return _group()


# ---------- writing the new owner back ----------
def writeback_enabled():
    return os.environ.get("SN_WRITEBACK", "0") == "1" and os.environ.get("SN_MOCK") != "1"


def assign(owners, note):
    """Set assigned_to and add a work note for {incident number: person's name}.
    Only active incidents of the configured group are changed, and only to members of that group.
    Returns (updated numbers, {number: why it was skipped})."""
    url, auth = _cfg()
    group = _group()
    updated, skipped = [], {}

    # names are compared ignoring case and stray spaces ("Karthik " in ServiceNow is "Karthik" in the app)
    try:
        found = _query(f"{url}/api/now/table/sys_user_grmember", auth,
                       f"group.name={group}^user.active=true", "user,user.name", display="false")
        members = {m["user.name"].strip().lower(): m["user"] for m in found}
    except (requests.RequestException, KeyError, TypeError, AttributeError):
        log.warning("Could not read the members of group %r from ServiceNow", group)
        return [], {number: "could not read the group members" for number in owners}

    for number, name in owners.items():
        try:
            if not re.fullmatch(r"INC\d{5,10}", number):     # anything else could change the query
                skipped[number] = "not an incident number"
                continue
            member = members.get(name.strip().lower())
            if not member:
                skipped[number] = f"{name} is not a member of {group} in ServiceNow"
                continue
            tickets = _get(f"{url}/api/now/table/incident", auth, {
                "sysparm_query": f"number={number}^assignment_group.name={group}^active=true",
                "sysparm_fields": "sys_id,assigned_to",
                "sysparm_exclude_reference_link": "true", "sysparm_limit": 2}).json()["result"]
            if len(tickets) != 1:
                skipped[number] = f"not an active incident of {group}"
                continue
            if tickets[0].get("assigned_to") == member:
                continue                           # already theirs, no note needed
            r = requests.patch(f"{url}/api/now/table/incident/{tickets[0]['sys_id']}", auth=auth, timeout=TIMEOUT,
                               headers={"Accept": "application/json"},
                               json={"assigned_to": member, "work_notes": note})
            r.raise_for_status()
            updated.append(number)
        except (requests.RequestException, ValueError, KeyError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            skipped[number] = f"ServiceNow refused the change ({code})" if code else "ServiceNow request failed"
            log.warning("Could not assign %s in ServiceNow: %s", number, skipped[number])
    return updated, skipped
