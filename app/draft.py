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
    mains = {r.get("incident"): r for r in open_rows if not r.get("parent")}
    related = [r for r in open_rows if r.get("parent") in mains]
    open_rows = [r for r in open_rows if r not in related]     # one problem counts once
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
    for r in related:                                          # same person as the main ticket
        r["assignee"] = mains[r["parent"]].get("assignee", UNASSIGNED)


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
    if not team:                       # nobody chosen yet: the people who usually work this shift
        team = (existing or {}).get("team") or roster(shift)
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
    add_progress([r for r in merged if r.get("state") != "resolved"])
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
    add_progress(open_rows)
    done = {r["incident"]: r for r in rows if r["state"] == "resolved"}

    if done:
        def add_resolved(current, _carried):
            return [r for r in current if r["incident"] not in done] + list(done.values())
        cf.update_shift(*previous_shift(day, shift), add_resolved)
    _, url = cf.update_shift(day, shift, lambda current, _carried: cf.keep_resolved(current, open_rows))
    servicenow = write_back(day, shift, open_rows)
    discard(day, shift)
    return {"ok": True, "page_url": url, "open": len(open_rows), "resolved": len(done), "servicenow": servicenow}


def add_progress(rows):
    """Fill Next action from the latest work note. When a person typed their own next action it is kept,
    and the note is shown under the status instead."""
    try:
        tickets = sn.live([r["incident"] for r in rows])["tickets"]
    except Exception as e:                    # the handover must not fail because of this
        log.warning("Could not read the work notes: %s", type(e).__name__)
        return
    for r in rows:
        note = (tickets.get(r["incident"]) or {}).get("note")
        if not note:
            continue
        text = " ".join(note["text"].split())
        r.pop("progress", None)
        if (r.get("next_action") or "").strip() in ("", r.get("noted")):
            r["next_action"] = r["noted"] = text
        else:
            at = datetime.fromisoformat(note["at"]).astimezone(now().tzinfo) if note["at"] else None
            when = f" {at:%d %b %H:%M}" if at else ""
            r["progress"] = f"Latest update{when} by {note['by']}: {text}"


# ---------- resolved in ServiceNow goes straight to Confluence ----------
def shift_of(at):
    """(day, shift) running at this moment. After midnight the night shift belongs to the day before."""
    for back in (0, 1):
        day = (at.astimezone(now().tzinfo) - timedelta(days=back)).date()
        for shift in cf.SHIFTS:
            start, end = sync.shift_window(day, shift)
            if start <= at < end:
                return day, shift
    return None


def _closed_row(old, pulled):
    row = dict(old or sync._clean(pulled))
    row.update(state="resolved", sn_state=pulled["sn_state"], priority=pulled["priority"],
               assignee=pulled["assignee"] or row.get("assignee") or UNASSIGNED,
               root_cause=pulled["root_cause"] or row.get("root_cause", ""),
               fix=pulled["fix"] or row.get("fix", ""), status=row["status"].replace(" " + sync.FLAG, ""))
    row.pop("progress", None)
    return row


def publish_resolved(numbers=None):
    """Write tickets resolved in ServiceNow to the shift in which they were resolved.
    Without numbers: everything resolved in the current or the previous shift.
    Returns the incident numbers that are now on a page."""
    at = now()
    current = next_shift(*last_ended(at))
    if numbers is None:
        numbers = sn.resolved_between(sync.shift_window(*previous_shift(*current))[0], at)
    by_shift = {}
    for t in sn.fetch_by_number(numbers):
        pulled = sn.to_row(t)
        when = sn.resolved_time(t)
        where = when and shift_of(datetime.fromisoformat(when))
        if where and pulled["snow_resolved"] and sn.in_group(t):
            by_shift.setdefault(where, {})[pulled["incident"]] = pulled

    done = []
    with _lock:
        for (day, shift), tickets in by_shift.items():
            data = cf.load_day(day)
            saved = (data["shifts"].get(shift) if data else None) or []
            new = {n: p for n, p in tickets.items()
                   if not any(r["incident"] == n and r["state"] == "resolved" for r in saved)}
            if new:
                def add(rows, _carried, new=new):
                    old = {r["incident"]: r for r in rows}
                    return [r for r in rows if r["incident"] not in new] + \
                           [_closed_row(old.get(n), p) for n, p in new.items()]
                cf.update_shift(day, shift, add)
                log.info("Resolved in ServiceNow, saved under %s %s: %s", day, shift, ", ".join(new))
                if (day, shift) != current:          # it must not stay open on the running shift's page
                    live_page = cf.load_day(current[0])
                    rows = (live_page["shifts"].get(current[1]) if live_page else None) or []
                    if any(r["incident"] in new and r["state"] != "resolved" for r in rows):
                        cf.update_shift(*current, lambda rs, _c, new=new: [r for r in rs if r["incident"] not in new])
            done += list(tickets)
    return done


# ---------- new tickets get an owner straight away ----------
def assign_new():
    """Give every unassigned open ticket in ServiceNow to someone on the running shift. Tickets that
    already have an owner are left alone. A related or same-CI ticket goes to the same person.
    Returns {incident number: name} for those ServiceNow accepted."""
    if not sn.writeback_enabled():
        return {}
    day, shift = next_shift(*last_ended(now()))
    with _lock:
        draft = load(day, shift)
        team = (draft or {}).get("team") or roster(shift)
        if not team:
            return {}
        tickets = sn.open_tickets()
        names = {n.lower(): n for n in team}
        load_of = {n: 0 for n in team}
        owner_of, owner_of_ci = {}, {}

        def remember(t, name):
            owner_of[t["incident"]] = name
            if t["ci"]:
                owner_of_ci.setdefault(t["ci"].lower(), name)

        for t in tickets:
            name = names.get(t["assignee"].strip().lower())
            if name:
                load_of[name] += WEIGHT.get(t["priority"], 1)
                remember(t, name)
        owners = {}
        for t in sorted((t for t in tickets if not t["assignee"]), key=lambda t: t["priority"]):
            who = owner_of.get(t["parent"]) or owner_of_ci.get(t["ci"].lower()) or min(team, key=load_of.get)
            owners[t["incident"]] = who
            load_of[who] += WEIGHT.get(t["priority"], 1)
            remember(t, who)
        if not owners:
            return {}
        updated, skipped = sn.assign(owners, f"{sn.HANDOVER_NOTE} new ticket assigned to the {shift} shift.")
        for number, why in skipped.items():
            log.warning("Could not assign %s: %s", number, why)
        done = {n: owners[n] for n in updated}
        if done:
            log.info("New tickets assigned: %s", ", ".join(f"{n} -> {w}" for n, w in done.items()))
            _add_to_page(day, shift, [{**t, "assignee": done[t["incident"]]} for t in tickets
                                      if t["incident"] in done])
    return done


def _add_to_page(day, shift, tickets):
    """If this shift's handover is already on its page, new tickets join it."""
    data = cf.load_day(day)
    if not data or data["shifts"].get(shift) is None:
        return
    def add(rows, _carried):
        have = {r["incident"] for r in rows}
        return rows + [sync._clean(t) for t in tickets if t["incident"] not in have]
    cf.update_shift(day, shift, add)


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
    seen, tick = None, 0
    while True:
        if os.environ.get("AUTO_ASSIGN", "1") != "0":
            try:
                assign_new()
            except Exception as e:
                log.warning("Could not assign new tickets, will retry: %s: %s", type(e).__name__, e)
        if tick % 3 == 0 and os.environ.get("AUTO_CLOSE", "1") != "0":     # about once a minute
            try:
                publish_resolved()
            except Exception as e:
                log.warning("Could not save resolved tickets, will retry: %s: %s", type(e).__name__, e)
        tick += 1
        try:
            current = last_ended(now())
            if seen is not None and current != seen:
                auto_draft()
            seen = current      # only advanced on success, so a failed pull is tried again
        except Exception as e:
            log.warning("Automatic draft failed, will retry: %s: %s", type(e).__name__, e)
        if stop.wait(every):
            return
