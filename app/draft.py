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
from app import roster
from app import servicenow as sn
from app import sync

log = logging.getLogger("handover.draft")
_lock = threading.RLock()      # one draft operation at a time (the web requests and the timer)
UNASSIGNED = cf.UNASSIGNED
# What people record about a ticket. Used to notice notes the outgoing shift saved after the draft was made.
TYPED = ("update", "next_action", "root_cause", "fix", "state")
RETRY_SECONDS = 300
CHANGED = "This draft changed after you opened it. Copy anything you typed, then reload the page."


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
    with _lock:
        p = _path(day, shift)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def version(data):
    """Fingerprint of what people edit in a draft, used to spot a stale browser (None = no draft)."""
    return cf.shift_version([data["rows"], data["team"]]) if data else None


def public(data):
    """The draft as the browser gets it."""
    if data is None:
        return None
    out = {k: v for k, v in data.items() if k != "base"}
    return {**out, "version": version(data), "writeback": sn.writeback_enabled()}


def pending():
    """Drafts not yet completed, newest first."""
    out = []
    for p in _dir().glob("*.json"):
        day, _, shift = p.stem.partition("_")
        if shift in cf.SHIFTS:
            out.append({"day": day, "shift": shift})
    return sorted(out, key=lambda d: (d["day"], cf.SHIFTS.index(d["shift"])), reverse=True)


def _store(day, shift, rows, team, base, team_note=""):
    from_day, from_shift = previous_shift(day, shift)
    data = {"day": day.isoformat(), "shift": shift,
            "from_day": from_day.isoformat(), "from_shift": from_shift,
            "team": list(dict.fromkeys(n.strip() for n in team if n.strip())),
            "team_note": team_note,
            "rows": rows, "base": base, "saved_at": now().isoformat(timespec="seconds")}
    path = _path(day, shift)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)
    return data


def _current(day, shift, expected):
    """The draft, if it is still the one the browser loaded."""
    data = load(day, shift)
    if data is None or version(data) != expected:
        raise cf.Stale(CHANGED)
    return data


def save(day, shift, rows, team, expected):
    with _lock:
        data = _current(day, shift, expected)
        return _store(day, shift, rows, team, data["base"], data.get("team_note", ""))


def discard(day, shift):
    with _lock:
        _path(day, shift).unlink(missing_ok=True)


# ---------- auto-assign ----------
WEIGHT = {"P1": 4, "P2": 3, "P3": 2, "P4": 1}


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


# ---------- what the outgoing shift saved ----------
def _previous(day, shift):
    """Rows of the shift that is handing over (saved, or carried into it if it was never saved)."""
    rows = cf.get_shift(*previous_shift(day, shift))["rows"]
    return [r for r in rows if (r.get("sn_state") or "").lower() not in cf.CANCELED_SN_STATES]


def _value(row, field):
    return row.get(field) or ("open" if field == "state" else "")


def _typed(rows):
    return {r["incident"]: {f: _value(r, f) for f in TYPED} for r in rows}


def _late_changes(rows, base, latest):
    """What the outgoing shift saved after the draft copied its rows, and the draft does not have.
    Returns [(their row, draft row or None if it is new, changed fields)]."""
    mine = {r.get("incident", ""): r for r in rows}
    out = []
    for theirs in latest:
        num = theirs["incident"]
        before, row = base.get(num), mine.get(num)
        if row is None:
            if before is None:              # otherwise it was taken out of the draft on purpose
                out.append((theirs, None, []))
            continue
        fields = [f for f in TYPED
                  if _value(theirs, f) != _value(before or {}, f) and _value(theirs, f) != _value(row, f)]
        if fields:
            out.append((theirs, row, fields))
    return out


def _absorb(rows, base, latest):
    """Bring late notes into the draft, without replacing anything typed in the draft."""
    for theirs, row, fields in _late_changes(rows, base, latest):
        if row is None:
            rows.append(_hand_over(dict(theirs)))
            continue
        for f in fields:
            if _value(row, f) == _value(base.get(theirs["incident"], {}), f):
                row[f] = _value(theirs, f)
    return rows


# ---------- pull ----------
def _hand_over(row):
    """An open ticket loses its owner; remember who had it."""
    if row.get("state") != "resolved":
        who = (row.get("assignee") or "").strip()
        if who and who != UNASSIGNED:
            row["previous_assignee"] = who
        row["assignee"] = UNASSIGNED
    return row


def pull(day, shift, rows=None, team=None, expected=None):
    """Create or refresh the draft of (day, shift). Assignments already made in the draft are kept.
    rows and team are what is on screen, expected is the draft version the screen was loaded with.
    Returns the draft plus pull statistics."""
    with _lock:
        existing = load(day, shift)
        if rows is not None and version(existing) != expected:
            raise cf.Stale(CHANGED)
        if existing is None:
            if not cf.get_shift(day, shift)["carried"]:
                raise ValueError(f"The {shift} shift of {day.isoformat()} is already saved in Confluence, "
                                 "so there is nothing to hand over. Reload the page.")
            latest = _previous(day, shift)
            if rows is None:
                rows = [_hand_over(dict(r)) for r in latest]
            note = ""
        else:
            latest = _previous(day, shift)
            rows = _absorb([dict(r) for r in (existing["rows"] if rows is None else rows)], existing["base"], latest)
            if team is None:
                team = existing["team"]
            note = existing.get("team_note", "")
        if not team:        # a new draft, or one that still has nobody: ask the roster
            team, note = roster.team_for(day, shift)

        # An open ticket can only stay with someone on the incoming shift. Owners from the outgoing
        # shift (e.g. rows already saved on this shift's page before the handover) are handed over.
        on_shift = {n.strip().lower() for n in team}
        if on_shift:
            rows = [r if (r.get("assignee") or "").strip().lower() in on_shift else _hand_over(dict(r))
                    for r in rows]

        # tickets resolved during the outgoing shift (and up to now, for an early or late handover)
        start, end = sync.shift_window(*previous_shift(day, shift))
        end = max(end, min(now(), sync.shift_window(day, shift)[1]))
        pulled = sn.pull_incidents(start, end)

        merged, stats = sync.merge_from_servicenow(rows, pulled)
        keep = {r.get("incident", "").strip().upper(): r.get("assignee") for r in rows}
        solved = set(stats["resolved"]) | set(stats["flagged"])
        for r in merged:
            num = r.get("incident", "").strip().upper()
            if num in stats["flagged"]:          # resolved in ServiceNow is resolved here; the checklist asks for the
                r["state"] = "resolved"          # missing root cause or fix before the handover can be completed
                r["status"] = r["status"].replace(sync.FLAG, "").strip()
            if num in solved and r.get("sn_assignee") not in (None, "", sync.NO_ASSIGNEE):
                r["assignee"] = r["sn_assignee"]     # credit whoever solved it
            elif num in keep:                      # a person's choice beats ServiceNow's assignee
                if r.get("assignee") != keep[num] and r.get("assignee") != UNASSIGNED:
                    r["previous_assignee"] = r.get("previous_assignee") or r.get("assignee", "")
                r["assignee"] = keep[num]
            else:
                _hand_over(r)
        auto_assign(merged, team)
        data = _store(day, shift, cf._sorted(merged), team, _typed(latest), note)
        return {**public(data), **stats, "pulled": len(pulled), "pulled_at": data["saved_at"],
                "servicenow": write_back(day, shift, data["rows"])}


def assign(day, shift, rows, team, expected):
    """Save the draft after the owners changed and pass the new owners on to ServiceNow."""
    with _lock:
        data = save(day, shift, rows, team, expected)
        return {"version": version(data), "servicenow": write_back(day, shift, rows)}


# ---------- complete ----------
def unassigned(rows):
    return [r["incident"] for r in rows
            if r["state"] != "resolved" and r["assignee"].strip() in ("", UNASSIGNED)]


def complete(day, shift, rows, expected):
    """Publish: open tickets to the incoming shift, resolved ones to the shift that just ended.
    Both writes can safely be repeated, so a failure in between is fixed by clicking again."""
    with _lock:
        data = _current(day, shift, expected)
        missing = unassigned(rows)
        if missing:
            raise ValueError("Assign these before completing: " + ", ".join(missing))
        open_rows = cf._sorted([r for r in rows if r["state"] != "resolved"])
        done = {r["incident"]: r for r in rows if r["state"] == "resolved"}
        from_day, from_shift = previous_shift(day, shift)

        late = _late_changes(rows, data["base"], _previous(day, shift))
        if late:
            raise cf.Stale(f"The {from_shift} shift was saved after this draft was made "
                           f"({', '.join(theirs['incident'] for theirs, _, _ in late)}). "
                           "Click Pull from ServiceNow to bring it in, check it, then complete.")

        def publish(current, carried):
            if not carried and current != open_rows:
                raise cf.Stale(f"The {shift} shift is already saved in Confluence. "
                               "Copy anything you need, discard this draft and edit the saved shift.")
            return open_rows

        saved = cf.get_shift(day, shift)          # check before writing anything
        publish(saved["rows"], saved["carried"])
        if done:
            def add_resolved(current, _carried):
                return [r for r in current if r["incident"] not in done] + list(done.values())
            cf.update_shift(from_day, from_shift, add_resolved)
        _, url = cf.update_shift(day, shift, publish)
        servicenow = write_back(day, shift, open_rows)
        discard(day, shift)
        return {"ok": True, "page_url": url, "open": len(open_rows), "resolved": len(done),
                "servicenow": servicenow}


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
    """Draft for the shift that has just started, unless it has one already or is already saved."""
    day, shift = next_shift(*last_ended(now()))
    with _lock:
        if load(day, shift) or not cf.get_shift(day, shift)["carried"]:
            return None
        result = pull(day, shift)
    log.info("Draft ready for %s %s: %d tickets pulled", day, shift, result["pulled"])
    return result


def run_timer(stop, every=20):
    """Make a draft whenever a shift ends. Runs until `stop` (threading.Event) is set."""
    seen = None
    while True:
        wait = every
        try:
            current = last_ended(now())
            if seen is not None and current != seen:
                auto_draft()
            seen = current      # only advanced on success, so a failed pull is tried again
        except Exception as e:
            wait = RETRY_SECONDS   # not sooner: repeated failed logins can lock the ServiceNow account
            log.warning("Automatic draft failed, will retry: %s: %s", type(e).__name__, e)
        if stop.wait(wait):
            return
