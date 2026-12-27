"""History insights: how were incidents like this one solved before?

Reads the last days from ServiceNow and the Confluence handover pages, picks the incidents on the
same configuration item (or with a similar description), and sums up which fixes were used.
Plain word matching and counting: no AI, nothing is written anywhere.
"""
import logging
import math
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from statistics import median
from urllib.parse import quote

import requests

from app import confluence as cf
from app import sample_history
from app import servicenow as sn

log = logging.getLogger("handover.insights")

MAX_DAYS = 90
CACHE_SECONDS = 300
SIMILAR = 0.25            # 0..1, how alike two descriptions must be to count as the same kind of problem
REPEAT = 3                # same fix used this often -> suggest looking for the root cause
_cache = {}

# What was done, recognised from the wording of the fix. One fix can contain several actions.
ACTIONS = [(name, re.compile(rx, re.I)) for name, rx in (
    ("Restarted the service or server", r"\b(re-?start|re-?boot|bounc|recycl)"),
    ("Rolled back a change", r"\b(roll(ed|ing)?[ -]?back|revert)"),
    ("Freed up disk space", r"\b(clean|clear|archiv|purg|delet|remov)\w*\b.*\b(file|log|export|disk|space|temp|backup)"),
    ("Increased capacity", r"\b(rais|increas|extend|expand|add|doubl)\w*\s+(\S+\s+){0,4}?"
                           r"(size|limit|memory|heap|pool|cpu|maximum|capacity|storage|space|disk)\b|\bscaled\b"),
    ("Renewed a certificate or credentials", r"\b(renew|reset|rotat|replac|unlock)\w*\b.*\b(cert|password|credential|token|account|key)"),
    ("Re-ran the job", r"\bre-?(ran|run|process|submit|trigger)"),
    ("Failed over", r"\bfail(ed|ing)?[ -]?over|\bswitched (over )?to\b"),
    ("Tuned the database", r"\b(index|slow quer|statistics|killed .*(session|quer)|deadlock)"),
    ("Corrected the configuration", r"\b(config\w*|settings?|parameter|corrected|panel quer)"),
    ("Applied a patch or release", r"\b(patched|hotfix|upgraded|deployed)\b"),
    ("Reinstalled or rebuilt", r"\b(re-?install|uninstall|re-?buil[dt]|re-?imag)"),
)]
OTHER = "Other fix"

STOP = set("a an and are as at be been by for from has have in into is it its no not of on or our out that the "
           "their then this to was went were will with again after during unable cannot can issue problem "
           "incident please need getting down failed failing fail error errors".split())


# ---------- helpers ----------
def _text(v):
    v = (v or "").strip()
    return "" if v.lower() == "none" else v          # ServiceNow shows an empty choice as "None"


def _ci(v):
    v = _text(v)
    return "" if v.startswith("(no CI") else v


def _who(v):
    v = _text(v)
    return "" if v == cf.UNASSIGNED else v


def _words(text):
    out = set()
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if len(w) < 2 or w in STOP:
            continue
        for end in ("ing", "ed", "es", "s"):          # restarting / restarted / restarts -> restart
            if w.endswith(end) and len(w) - len(end) >= 4:
                w = w[:-len(end)]
                break
        out.add(w)
    return out


def _time(v):
    try:
        return datetime.strptime((v or "")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def actions(fix):
    return [name for name, rx in ACTIONS if rx.search(fix)] or [OTHER]


# ---------- loading ----------
def _from_confluence(since):
    """incident -> what the handover pages know about it."""
    out = {}
    for page, data in sorted(cf.recent_days(MAX_DAYS + 10), key=lambda x: x[1]["date"]):
        if data["date"] < since.isoformat():
            continue
        for shift in cf.SHIFTS:
            for r in data["shifts"].get(shift) or []:
                it = out.setdefault(r["incident"], {
                    "incident": r["incident"], "first_day": data["date"], "minutes": None,
                    "problem": _text(r.get("status")), "ci": "", "assignee": "", "root_cause": "", "fix": ""})
                it.update(day=data["date"], priority=r.get("priority", "P4"), url=cf.page_url(page),
                          resolved=r.get("state") == "resolved")
                for key, value in (("ci", _ci(r.get("ci"))), ("assignee", _who(r.get("assignee"))),
                                   ("root_cause", _text(r.get("root_cause"))), ("fix", _text(r.get("fix")))):
                    it[key] = value or it[key]
    return out


def _from_servicenow(since):
    out = {}
    for t in sn.fetch_history(since):
        r = sn.to_row(t)
        opened, resolved = _time(sn._s(t.get("opened_at"))), _time(sn._s(t.get("resolved_at")))
        if r["sn_state"].lower() in ("canceled", "cancelled") or not r["incident"]:
            continue
        last = resolved or opened
        if last is None:
            continue
        out[r["incident"]] = {
            "incident": r["incident"], "priority": r["priority"], "ci": _ci(r["ci"]), "problem": r["status"],
            "assignee": _who(r["assignee"]), "root_cause": _text(r["root_cause"]), "fix": _text(r["fix"]),
            "resolved": r["snow_resolved"], "day": last.date().isoformat(),
            "first_day": (opened or last).date().isoformat(),
            "minutes": int((resolved - opened).total_seconds() // 60)
            if r["snow_resolved"] and opened and resolved and resolved >= opened else None,
            "url": f"{sn._cfg()[0]}/nav_to.do?uri=" + quote(f"incident.do?sysparm_query=number={r['incident']}", safe=""),
        }
    return out


def _merge(pages, snow):
    """ServiceNow knows the times and the state, the handover page has what people wrote."""
    out = dict(pages)
    for number, s in snow.items():
        p = pages.get(number)
        out[number] = {**s, "ci": s["ci"] or p["ci"], "root_cause": p["root_cause"] or s["root_cause"],
                       "fix": p["fix"] or s["fix"], "assignee": s["assignee"] or p["assignee"], "url": p["url"],
                       "resolved": s["resolved"] or p["resolved"],
                       "day": s["day"] if s["resolved"] else p["day"]} if p else s
    return list(out.values())


def refresh_if_solved(numbers):
    """Forget the cache when it still shows one of these as open, so a fresh fix is found straight away."""
    hit = _cache.get("all")
    if hit and any(i["incident"] in numbers and not i["resolved"] for i in hit[1]):
        clear_cache()


def clear_cache():
    _cache.clear()


def _load():
    """(incidents, warnings). One source failing is a warning, both failing is an error."""
    hit = _cache.get("all")
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1], []
    since = date.today() - timedelta(days=MAX_DAYS)
    found, warnings, errors = {}, [], []
    with ThreadPoolExecutor(max_workers=2) as ex:
        jobs = {"Confluence": ex.submit(_from_confluence, since), "ServiceNow": ex.submit(_from_servicenow, since)}
        for name, job in jobs.items():
            try:
                found[name] = job.result()
            except (requests.RequestException, sn.ServiceNowError, ValueError) as e:
                log.warning("History: could not read %s (%s)", name, type(e).__name__)
                warnings.append(f"{name} could not be read, so its incidents are missing here.")
                errors.append(e)
    sample = os.environ.get("HISTORY_SAMPLE") == "1"
    if len(errors) == 2 and not sample:
        raise errors[0]
    items = _merge(found.get("Confluence", {}), found.get("ServiceNow", {}))
    if sample:
        items += sample_history.incidents(date.today())
    if not errors:
        _cache["all"] = (time.monotonic(), items)
    return items, warnings


# ---------- the answer ----------
def _similarity(text, items):
    """incident -> 0..1. Rare words count more than words that appear in many incidents."""
    docs = {i["incident"]: _words(i["problem"] + " " + i["ci"]) for i in items}
    seen = Counter(w for d in docs.values() for w in d)
    weight = lambda w: math.log(1 + (len(docs) + 1) / (seen[w] + 1))  # noqa: E731
    size = lambda d: math.sqrt(sum(weight(w) ** 2 for w in d))         # noqa: E731
    mine = _words(text)
    return {n: sum(weight(w) ** 2 for w in mine & d) / (size(mine) * size(d)) if mine & d else 0.0
            for n, d in docs.items()}


def build(incident="", ci="", text="", days=60, scope="auto"):
    items, warnings = _load()
    today = date.today()
    since, half = (today - timedelta(days=days)).isoformat(), (today - timedelta(days=days // 2)).isoformat()
    ci = _ci(ci)
    items = [i for i in items if i["incident"] != incident.strip().upper() and i["day"] >= since]
    score = _similarity(f"{text} {ci}", items)
    same = [i for i in items if ci and i["ci"].lower() == ci.lower()]
    similar = [i for i in items if score[i["incident"]] >= SIMILAR]
    if scope == "auto":
        scope = "ci" if any(i["resolved"] and i["fix"] for i in same) else "similar"
    picked = same if scope == "ci" else similar

    solved = [i for i in picked if i["resolved"]]
    with_fix = [i for i in solved if i["fix"]]
    # most alike first, newest first when equally alike
    with_fix.sort(key=lambda i: i["day"], reverse=True)
    with_fix.sort(key=lambda i: round(score[i["incident"]], 2), reverse=True)

    def typical(group):
        times = [i["minutes"] for i in group if i["minutes"] is not None]
        return int(median(times)) if times else None

    groups = {}
    for i in with_fix:
        for name in actions(i["fix"]):
            groups.setdefault(name, []).append(i)
    fixes = [{"action": name, "count": len(g), "minutes": typical(g), "last_day": max(i["day"] for i in g),
              "example": g[0], "incidents": [i["incident"] for i in g]} for name, g in groups.items()]
    # the catch-all goes last: it is not one fix
    fixes.sort(key=lambda f: (f["action"] == OTHER, -f["count"], -score[f["example"]["incident"]]))

    top = fixes[0] if fixes and fixes[0]["action"] != OTHER else None
    recent = sum(i["first_day"] >= half for i in picked)
    people = Counter(i["assignee"] for i in with_fix if i["assignee"])
    return {
        "days": days, "scope": scope, "ci": ci, "counts": {"ci": len(same), "similar": len(similar)},
        "total": len(picked), "solved": len(solved), "no_fix": len(solved) - len(with_fix), "with_fix": len(with_fix),
        "recent": recent, "earlier": len(picked) - recent,
        "minutes": typical(solved), "timed": sum(i["minutes"] is not None for i in solved),
        "fixes": fixes, "repeat": top if top and top["count"] >= REPEAT else None,
        "people": [{"name": n, "count": c} for n, c in people.most_common(3)],
        "incidents": with_fix[:20],
        "sample": sum(bool(i.get("sample")) for i in picked), "warnings": warnings,
    }


def briefing(tickets, days=MAX_DAYS):
    """For each open ticket: how often it was seen before and the fix most likely to work.
    Returns {incident: ...}, only for tickets that have a history."""
    out = {}
    for t in tickets:
        d = build(t["incident"], t.get("ci", ""), t.get("status", ""), days)
        if not d["total"]:
            continue
        best = d["fixes"][0] if d["fixes"] else None
        out[t["incident"]] = {
            "total": d["total"], "with_fix": d["with_fix"], "sample": d["sample"], "days": days,
            "action": best and best["action"], "count": best["count"] if best else 0,
            "minutes": best and best["minutes"], "fix": best["example"]["fix"] if best else "",
            "who": d["people"][0]["name"] if d["people"] else "",
        }
    return out


def trends(days=MAX_DAYS, at_least=3, top=5):
    """Problems that keep coming back: alike incidents grouped together, biggest group first."""
    items, warnings = _load()
    since = (date.today() - timedelta(days=days)).isoformat()
    last_month = (date.today() - timedelta(days=30)).isoformat()
    left = sorted((i for i in items if i["day"] >= since), key=lambda i: i["day"], reverse=True)
    spots = []
    while left:
        first = left[0]
        score = _similarity(f"{first['problem']} {first['ci']}", left)
        group = [i for i in left if i is first or score[i["incident"]] >= SIMILAR]
        left = [i for i in left if i not in group]
        if len(group) < at_least:
            continue
        fixes = Counter(a for i in group if i["resolved"] and i["fix"] for a in actions(i["fix"]) if a != OTHER)
        times = [i["minutes"] for i in group if i["minutes"] is not None]
        spots.append({
            "title": first["problem"], "ci": first["ci"], "count": len(group),
            "last_30": sum(i["first_day"] >= last_month for i in group),
            "action": fixes.most_common(1)[0][0] if fixes else "",
            "minutes": int(median(times)) if times else None, "hours": round(sum(times) / 60, 1),
            "open": sum(not i["resolved"] for i in group),
            "sample": sum(bool(i.get("sample")) for i in group),
        })
    spots.sort(key=lambda s: (-s["count"], -s["hours"]))
    return {"days": days, "spots": spots[:top], "warnings": warnings}
