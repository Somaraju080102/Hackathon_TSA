"""ServiceNow -> Confluence shift sync.

run_sync(day, shift) pulls the shift's incidents from ServiceNow, merges them into the
shift's rows and saves the result to that day's Confluence page in one step.

Merge rules (one row per incident number):
  * New incident from ServiceNow             -> row added
  * Incident already in the shift            -> ServiceNow-owned fields refreshed
                                                (priority, CI, status; the assignee only when
                                                it changed in ServiceNow, so an owner chosen at
                                                handover stays);
                                                shift update, next action and notes typed
                                                by people are kept
  * Resolved in ServiceNow with root cause
    and fix filled                           -> row marked resolved
  * Resolved in ServiceNow but root cause or
    fix empty                                -> row stays open and is flagged so someone adds them
  * Open row ServiceNow no longer returns    -> looked up by number: resolved (as above), or flagged
                                                as canceled, moved to another group or not found
  * Rows typed by hand (not in ServiceNow)   -> left as they are
  * Rows already resolved in the app         -> never reopened

Settings:
  SHIFT_TZ     time zone the shifts are defined in (default Asia/Kolkata)
  SHIFT_HOURS  e.g. "Morning=06:30-14:30,Afternoon=14:30-22:30,Night=22:30-06:30" (default). Minutes are allowed
               (06:30-14:30). A shift whose end is not after its start ends the next day.
"""
import logging
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import confluence as cf
from app import servicenow as sn

SN_OWNED = ("priority", "ci", "status", "assignee", "sn_state", "opened_at")
FLAG = "[Resolved in ServiceNow: add root cause and fix, then mark resolved]"
CANCELED = "[Canceled in ServiceNow]"
MOVED = "[Now with group {} in ServiceNow]"
MISSING = "[Not found in ServiceNow, or no access]"
NO_CI = "(no CI in ServiceNow)"
NO_ASSIGNEE = cf.UNASSIGNED
log = logging.getLogger("handover.sync")


def _zone(var, default):
    name = os.environ.get(var, default).strip() or default
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ValueError(f"Unknown time zone in {var}: {name} (on Windows, install the tzdata package)")


def _clock(text):
    """"14" or "14:30" -> time."""
    h, _, m = text.strip().partition(":")
    return time(int(h) % 24, int(m or 0))


def _hours():
    raw = os.environ.get("SHIFT_HOURS", "Morning=06:30-14:30,Afternoon=14:30-22:30,Night=22:30-06:30")
    out = {}
    for part in raw.split(","):
        name, _, span = part.partition("=")
        a, _, b = span.partition("-")
        out[name.strip()] = (_clock(a), _clock(b))
    missing = [s for s in cf.SHIFTS if s not in out]
    if missing:
        raise ValueError("SHIFT_HOURS is missing: " + ", ".join(missing))
    return out


def shift_window(day, shift):
    """(start, end) as aware datetimes. Night 22:30-06:30 on Dec 16 ends Dec 17 06:30."""
    tz = _zone("SHIFT_TZ", "Asia/Kolkata")
    a, b = _hours()[shift]
    start = datetime.combine(day, a, tz)
    end = datetime.combine(day, b, tz)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def current_shift(now=None):
    """(day, shift) running now. After midnight, the Night shift still belongs to the day before."""
    tz = _zone("SHIFT_TZ", "Asia/Kolkata")
    now = now.astimezone(tz) if now else datetime.now(tz)
    for day in (now.date(), now.date() - timedelta(days=1)):
        for shift in cf.SHIFTS:
            start, end = shift_window(day, shift)
            if start <= now < end:
                return day, shift
    return now.date(), cf.SHIFTS[0]


def _clean(pulled):
    """Fill fields the app requires, so the rows pass validation when someone edits them later."""
    r = {k: v for k, v in pulled.items() if k not in ("snow_resolved", "group")}
    r["ci"] = r["ci"] or NO_CI
    r["assignee"] = r["assignee"] or NO_ASSIGNEE
    r["sn_assignee"] = r["assignee"]
    r["status"] = r["status"] or "(no description in ServiceNow)"
    r["update"] = ""
    return r


def _refresh(row, pulled):
    """Copy the fields ServiceNow owns. The assignee is taken only when it changed in ServiceNow
    (including to nobody), so an owner chosen at handover is not put back to the old one."""
    theirs = pulled["assignee"] or NO_ASSIGNEE
    owner = theirs if row.get("sn_assignee") != theirs else row.get("assignee")
    values = dict(pulled, assignee=owner)
    for k in SN_OWNED:
        if values.get(k):
            row[k] = values[k]
    row["sn_assignee"] = theirs


def _note(row, text):
    if text not in row["status"]:
        row["status"] = f"{row['status']} {text}"


def _apply_resolution(row, pulled, stats):
    """Mark resolved when ServiceNow has both root cause and fix, otherwise flag it."""
    if row.get("state") == "resolved":
        return
    rca = row.get("root_cause", "").strip() or pulled["root_cause"]
    fix = row.get("fix", "").strip() or pulled["fix"]
    if rca and fix:
        row.update(state="resolved", root_cause=rca, fix=fix)
        row["status"] = row["status"].replace(" " + FLAG, "")
        stats["resolved"].append(row["incident"])
    else:
        row.update(root_cause=rca, fix=fix)
        _note(row, FLAG)
        stats["flagged"].append(row["incident"])


def _number(row):
    return str(row.get("incident", "")).strip().upper()


def needs_check(current, pulled):
    """Open rows that came from ServiceNow but that the group queries no longer return."""
    seen = {p["incident"] for p in pulled}
    return [_number(r) for r in current
            if r.get("state") != "resolved" and r.get("sn_state") and _number(r) not in seen]


def _count_change(row, before, stats):
    # these are bookkeeping, not something people need to be told about
    quiet = ("opened_at", "sn_assignee")
    if {k: v for k, v in row.items() if k not in quiet} == {k: v for k, v in before.items() if k not in quiet}:
        stats["unchanged"].append(row["incident"])
    elif row["incident"] not in stats["resolved"]:
        stats["updated"].append(row["incident"])


def merge(current, pulled, others=None, group=""):
    """Merge ServiceNow rows into the shift's current rows. Returns (rows, stats).
    others: {number: row} looked up for needs_check(current, pulled), or None if not looked up."""
    stats = {"added": [], "updated": [], "resolved": [], "flagged": [], "left": [], "unchanged": []}
    rows = [dict(r) for r in current]
    by_num = {_number(r): r for r in rows}

    for p in pulled:
        num = p["incident"]
        row = by_num.get(num)
        if row is None:
            clean = _clean(p)
            if p["snow_resolved"]:
                _apply_resolution(clean, p, stats)
            rows.append(clean)
            by_num[num] = clean
            stats["added"].append(num)
            continue

        before = dict(row)
        if row.get("state") != "resolved":
            _refresh(row, p)
            if p["snow_resolved"]:
                _apply_resolution(row, p, stats)
        _count_change(row, before, stats)

    if others is not None:
        for num in needs_check(current, pulled):
            row, other = by_num[num], others.get(num)
            before = dict(row)
            if other is None:
                _note(row, MISSING)
                stats["left"].append(num)
            else:
                _refresh(row, other)
                if other["snow_resolved"]:
                    _apply_resolution(row, other, stats)
                elif other["sn_state"].lower() in cf.CLOSED_SN_STATES:
                    _note(row, CANCELED)
                    stats["left"].append(num)
                elif other["group"].lower() != group.lower():
                    _note(row, MOVED.format(other["group"] or "none"))
                    stats["left"].append(num)
            _count_change(row, before, stats)
    return rows, stats


def merge_from_servicenow(current, pulled):
    """merge(), after asking ServiceNow about open rows the group queries did not return."""
    others = sn.lookup_incidents(needs_check(current, pulled))
    return merge(current, pulled, others, sn.group_name() if others is not None else "")


def section_counts(rows):
    """How many rows land in each Confluence section (Open / Unassigned / Closed)."""
    counts = {s: 0 for s in cf.SECTIONS}
    for r in rows:
        counts[cf._section(r)] += 1
    return counts


def _log_sections(day, shift, rows):
    counts = section_counts(rows)
    log.info("%s %s sections: %s", day.isoformat(), shift,
             " | ".join(f"{k} {v}" for k, v in counts.items()))
    return counts


def run_sync(day, shift, dry_run=False, base_rows=None):
    """Pull ServiceNow, merge and (unless dry_run) save to Confluence.

    dry_run with base_rows merges into the rows the browser is currently editing, so the
    "Pull from ServiceNow" button never throws away unsaved edits.
    """
    start, end = shift_window(day, shift)
    pulled = sn.pull_incidents(start, end)
    result = {"shift": shift, "day": day.isoformat(),
              "window": {"start": start.isoformat(), "end": end.isoformat()},
              "pulled": len(pulled), "dry_run": dry_run,
              "pulled_at": datetime.now(_zone("SHIFT_TZ", "Asia/Kolkata")).isoformat(timespec="seconds")}

    if dry_run:
        if base_rows is None:
            base_rows = cf.get_shift(day, shift)["rows"]
        rows, stats = merge_from_servicenow(base_rows, pulled)
        return {**result, **stats, "rows": cf._sorted(rows), "page_url": None,
                "sections": _log_sections(day, shift, rows)}

    holder = {}

    def change(current, _carried):
        rows, holder["stats"] = merge_from_servicenow(current, pulled)
        return rows

    rows, url = cf.update_shift(day, shift, change)
    return {**result, **holder["stats"], "rows": rows, "page_url": url,
            "sections": _log_sections(day, shift, rows)}
