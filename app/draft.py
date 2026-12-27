"""Handover drafts: pull ServiceNow, assign to the next shift, then publish to Confluence.

A draft belongs to the INCOMING shift and lives in a local JSON file. Nothing reaches
Confluence until complete() ("Handover complete" in the app).
"""
import json
import logging
import os
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from app import confluence as cf
from app import servicenow as sn
from app import sync

log = logging.getLogger("handover.draft")
_lock = threading.RLock()
UNASSIGNED = cf.UNASSIGNED


def previous_shift(day, shift):
    i = cf.SHIFTS.index(shift)
    return (day, cf.SHIFTS[i - 1]) if i else (day - timedelta(days=1), cf.SHIFTS[-1])


def next_shift(day, shift):
    i = cf.SHIFTS.index(shift) + 1
    return (day, cf.SHIFTS[i]) if i < len(cf.SHIFTS) else (day + timedelta(days=1), cf.SHIFTS[0])


def now():
    return datetime.now(sync._zone("SHIFT_TZ", "Asia/Kolkata"))


# ---------- storage ----------
def _dir():
    return Path(os.environ.get("DRAFT_DIR") or Path(__file__).resolve().parent.parent / "data" / "drafts")


def _path(day, shift):
    return _dir() / f"{day.isoformat()}_{shift}.json"


def load(day, shift):
    p = _path(day, shift)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def pending():
    """Drafts not yet completed, newest first."""
    out = []
    for p in _dir().glob("*.json"):
        day, _, shift = p.stem.partition("_")
        if shift in cf.SHIFTS:
            out.append({"day": day, "shift": shift})
    return sorted(out, key=lambda d: (d["day"], cf.SHIFTS.index(d["shift"])), reverse=True)


def save(day, shift, rows, team):
    from_day, from_shift = previous_shift(day, shift)
    data = {"day": day.isoformat(), "shift": shift,
            "from_day": from_day.isoformat(), "from_shift": from_shift,
            "team": list(dict.fromkeys(n.strip() for n in team if n.strip())),
            "rows": rows, "saved_at": now().isoformat(timespec="seconds")}
    with _lock:
        path = _path(day, shift)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(path)
    return data


def discard(day, shift):
    with _lock:
        _path(day, shift).unlink(missing_ok=True)


# ---------- roster and auto-assign ----------
WEIGHT = {"P1": 4, "P2": 3, "P3": 2, "P4": 1}


def roster(shift):
    """Who usually works this shift, from roster.json. Edited names in a draft do not change the file."""
    path = Path(os.environ.get("ROSTER_FILE") or Path(__file__).resolve().parent.parent / "roster.json")
    if not path.exists():
        return []
    try:
        return [n.strip() for n in json.loads(path.read_text(encoding="utf-8")).get(shift, []) if n.strip()]
    except (ValueError, AttributeError, TypeError):
        raise ValueError("roster.json is not valid, expected {\"Morning\": [\"Name\"], ...}")


def auto_assign(rows, team):
    """Give unassigned open tickets to the team (same rules as the Auto-assign button)."""
    if not team:
        return
    open_rows = [r for r in rows if r.get("state") != "resolved"]
    load_of = {n: 0 for n in team}
    for r in open_rows:
        if r.get("assignee") in load_of:
            load_of[r["assignee"]] += WEIGHT.get(r.get("priority"), 1)
    todo = [r for r in open_rows if (r.get("assignee") or "").strip() in ("", UNASSIGNED)]
    for r in sorted(todo, key=lambda r: r.get("priority", "P4")):
        before = (r.get("previous_assignee") or "").lower()
        who = next((n for n in team if n.lower() == before), None) or min(team, key=load_of.get)
        r["assignee"] = who
        load_of[who] += WEIGHT.get(r.get("priority"), 1)


# ---------- pull ----------
def _hand_over(row):
    """An open ticket loses its owner; remember who had it."""
    if row.get("state") != "resolved":
        who = (row.get("assignee") or "").strip()
        if who and who != UNASSIGNED:
            row["previous_assignee"] = who
        row["assignee"] = UNASSIGNED
    return row


def pull(day, shift, rows=None, team=None):
    """Create or refresh the draft of (day, shift). Assignments already made in the draft,
    or already saved for this shift, are kept. Returns the draft plus pull statistics."""
    existing = load(day, shift)
    if rows is None and existing:
        rows = existing["rows"]
    if team is None:
        team = existing["team"] if existing else roster(shift)
    if rows is None:
        current = cf.get_shift(day, shift)
        rows = current["rows"]
        if current["carried"]:
            rows = [_hand_over(dict(r)) for r in rows]

    # An open ticket can only stay with someone on the incoming shift. Owners from the outgoing
    # shift (e.g. rows already saved on this shift's page before the handover) are handed over.
    on_shift = {n.strip().lower() for n in team}
    if on_shift:
        rows = [r if (r.get("assignee") or "").strip().lower() in on_shift else _hand_over(dict(r))
                for r in rows]

    # tickets resolved during the outgoing shift (and up to now, for an early or late handover)
    start, end = sync.shift_window(*previous_shift(day, shift))
    end = max(end, min(now(), sync.shift_window(day, shift)[1]))
    pulled = sync.pull_for(rows, start, end)

    merged, stats = sync.merge(rows, pulled)
    keep = {r.get("incident", "").strip().upper(): r.get("assignee") for r in rows}
    solved_by = {p["incident"]: p["assignee"] for p in pulled if p["snow_resolved"]}
    for r in merged:
        num = r.get("incident", "").strip().upper()
        if num in stats["flagged"]:          # resolved in ServiceNow is resolved here; the checklist asks for the
            r["state"] = "resolved"          # missing root cause or fix before the handover can be completed
            r["status"] = r["status"].replace(sync.FLAG, "").strip()
        if r.get("state") == "resolved" and solved_by.get(num):
            r["assignee"] = solved_by[num]   # credit whoever solved it
        elif num in keep:                      # a person's choice beats ServiceNow's assignee
            if r.get("assignee") != keep[num] and r.get("assignee") != UNASSIGNED:
                r["previous_assignee"] = r.get("previous_assignee") or r.get("assignee", "")
            r["assignee"] = keep[num]
        else:
            _hand_over(r)
    auto_assign(merged, team)
    with _lock:
        data = save(day, shift, cf._sorted(merged), team)
    return {**data, **stats, "pulled": len(pulled), "writeback": sn.writeback_enabled(),
            "servicenow": write_back(day, shift, data["rows"])}


def assign(day, shift, rows, team):
    """Save the draft after the owners changed and pass the new owners on to ServiceNow."""
    save(day, shift, rows, team)
    return {"servicenow": write_back(day, shift, rows)}


# ---------- complete ----------
def unassigned(rows):
    return [r["incident"] for r in rows
            if r["state"] != "resolved" and r["assignee"].strip() in ("", UNASSIGNED)]


def complete(day, shift, rows):
    """Publish: open tickets to the incoming shift, resolved ones to the shift that just ended.
    Both writes can safely be repeated, so a failure in between is fixed by clicking again."""
    missing = unassigned(rows)
    if missing:
        raise ValueError("Assign these before completing: " + ", ".join(missing))
    open_rows = [r for r in rows if r["state"] != "resolved"]
    done = {r["incident"]: r for r in rows if r["state"] == "resolved"}

    if done:
        def add_resolved(current, _carried):
            return [r for r in current if r["incident"] not in done] + list(done.values())
        cf.update_shift(*previous_shift(day, shift), add_resolved)
    _, url = cf.update_shift(day, shift, lambda _current, _carried: open_rows)
    servicenow = write_back(day, shift, open_rows)
    discard(day, shift)
    return {"ok": True, "page_url": url, "open": len(open_rows), "resolved": len(done), "servicenow": servicenow}


def write_back(day, shift, rows):
    """Tell ServiceNow who owns each open ticket now. Never fails the caller, problems are reported back."""
    owners = {r["incident"]: r["assignee"] for r in rows
              if r.get("state") != "resolved" and r.get("incident")
              and (r.get("assignee") or "").strip() not in ("", UNASSIGNED)}
    if not sn.writeback_enabled() or not owners:
        return None
    note = f"{sn.HANDOVER_NOTE} assigned for the {shift} shift of {day.isoformat()}."
    try:
        updated, skipped = sn.assign(owners, note)
    except sn.ServiceNowError as e:
        updated, skipped = [], {n: str(e) for n in owners}
    return {"updated": updated, "skipped": skipped}


# ---------- automatic draft at each shift end ----------
def last_ended(at):
    """(day, shift) of the shift that ended most recently at or before `at`."""
    best = None
    for back in (0, 1, 2):
        day = (at - timedelta(days=back)).date()
        for shift in cf.SHIFTS:
            _, end = sync.shift_window(day, shift)
            if end <= at and (best is None or end > best[0]):
                best = (end, day, shift)
    return best[1], best[2]


def auto_draft():
    """Draft for the shift that has just started."""
    day, shift = next_shift(*last_ended(now()))
    result = pull(day, shift)
    log.info("Draft ready for %s %s: %d tickets pulled", day, shift, result["pulled"])
    return result


def run_timer(stop, every=20):
    """Make a draft whenever a shift ends. Runs until `stop` (threading.Event) is set."""
    seen = None
    while True:
        try:
            current = last_ended(now())
            if seen is not None and current != seen:
                auto_draft()
            seen = current      # only advanced on success, so a failed pull is tried again
        except Exception as e:
            log.warning("Automatic draft failed, will retry: %s: %s", type(e).__name__, e)
        if stop.wait(every):
            return
