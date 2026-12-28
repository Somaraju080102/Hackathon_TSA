"""ServiceNow -> Confluence shift sync.

run_sync(day, shift) pulls the shift's incidents from ServiceNow, merges them into the
shift's rows and saves the result to that day's Confluence page in one step.

Merge rules (one row per incident number):
  * New incident from ServiceNow             -> row added
  * Incident already in the shift            -> ServiceNow-owned fields refreshed
                                                (priority, CI, status, assignee);
                                                next action and notes typed by people are kept
  * Resolved in ServiceNow with root cause
    and fix filled                           -> row marked resolved
  * Resolved in ServiceNow but root cause or
    fix empty                                -> row stays open and is flagged so someone adds them
  * Rows typed by hand (not in ServiceNow)   -> left as they are
  * Rows already resolved in the app         -> never reopened

Settings:
  SHIFT_TZ     time zone the shifts are defined in (default Asia/Kolkata)
  SHIFT_HOURS  e.g. "Morning=06-14,Afternoon=14-22,Night=22-06" (default). A shift whose end hour
               is not after its start hour ends the next day.
"""
import logging
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import confluence as cf
from app import servicenow as sn

SN_OWNED = ("priority", "ci", "status", "assignee", "sn_state", "parent")
FLAG = "[Resolved in ServiceNow: add root cause and fix, then mark resolved]"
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


def _clean(pulled):
    """Fill fields the app requires, so the rows pass validation when someone edits them later."""
    r = {k: v for k, v in pulled.items() if k != "snow_resolved"}
    r["ci"] = r["ci"] or NO_CI
    r["assignee"] = r["assignee"] or NO_ASSIGNEE
    r["status"] = r["status"] or "(no description in ServiceNow)"
    return r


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
        if FLAG not in row["status"]:
            row["status"] = f"{row['status']} {FLAG}"
        stats["flagged"].append(row["incident"])


def merge(current, pulled):
    """Merge ServiceNow rows into the shift's current rows. Returns (rows, stats)."""
    stats = {"added": [], "updated": [], "resolved": [], "flagged": [], "unchanged": []}
    rows = [dict(r) for r in current]
    by_num = {str(r.get("incident", "")).strip().upper(): r for r in rows}

    for p in pulled:
        num = p["incident"]
        clean = _clean(p)
        row = by_num.get(num)
        if row is None:
            if p["snow_resolved"]:
                _apply_resolution(clean, p, stats)
            rows.append(clean)
            by_num[num] = clean
            stats["added"].append(num)
            continue

        before = dict(row)
        if row.get("state") != "resolved":
            for k in SN_OWNED:
                if p[k]:
                    row[k] = p[k]
            if p["snow_resolved"]:
                _apply_resolution(row, p, stats)
        if row != before and num not in stats["resolved"]:
            stats["updated"].append(num)
        elif row == before:
            stats["unchanged"].append(num)
    return rows, stats


def pull_for(rows, start, end):
    """The shift's incidents, plus any open row's ticket that was resolved outside the shift window.
    Without the second part such a ticket would stay open in the handover for ever."""
    pulled = sn.pull_incidents(start, end)
    have = {p["incident"] for p in pulled}
    missing = [str(r.get("incident", "")).strip().upper() for r in rows if r.get("state") != "resolved"]
    late = [sn.to_row(t) for t in sn.fetch_by_number([n for n in missing if n not in have])]
    return pulled + [p for p in late if p["snow_resolved"]]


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
    if base_rows is None:
        base_rows = cf.get_shift(day, shift)["rows"]
    pulled = pull_for(base_rows, start, end)
    result = {"shift": shift, "day": day.isoformat(),
              "window": {"start": start.isoformat(), "end": end.isoformat()},
              "pulled": len(pulled), "dry_run": dry_run}

    if dry_run:
        rows, stats = merge(base_rows, pulled)
        return {**result, **stats, "rows": cf._sorted(rows), "page_url": None,
                "sections": _log_sections(day, shift, rows)}

    holder = {}

    def change(current, _carried):
        rows, holder["stats"] = merge(current, pulled)
        return rows

    rows, url = cf.update_shift(day, shift, change)
    return {**result, **holder["stats"], "rows": rows, "page_url": url,
            "sections": _log_sections(day, shift, rows)}
