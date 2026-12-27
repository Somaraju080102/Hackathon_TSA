"""Who is on a shift: from the shared Excel roster (ROSTER_URL), or else from roster.json.

The workbook has one tab per month, named like "CC December 26". Row 1 holds the day numbers. Under a
"Name" column each team has a heading ("Team A2 - Morning (B) ...") followed by its people, and a person
works a day when the cell says WD. A tab can repeat the "Name" column part way through the month, when
the teams change.
"""
import io
import json
import logging
import os
import re
from pathlib import Path

import openpyxl
import requests

log = logging.getLogger("handover.roster")
WORKING = "WD"


class RosterError(Exception):
    """The roster workbook could not be read."""


def team_for(day, shift):
    """(names, note) for the people on this shift. A problem with the workbook does not raise:
    the team is empty and the note says why."""
    url = os.environ.get("ROSTER_URL", "").strip()
    if not url:
        return _from_file(shift), ""
    when = f"the {shift} shift on {day:%a} {day.day} {day:%b}"
    try:
        names = from_workbook(_download(url), day, shift)
    except RosterError as e:
        log.warning("Roster sheet not read: %s", e)
        return [], f"Could not read the roster sheet: {e}. Add the people by hand."
    if not names:
        return [], f"The roster sheet has nobody working {when}. Add the people by hand."
    return names, f"People from the roster sheet for {when}."


def _download(url):
    try:
        r = requests.get(url, params={"download": "1"}, timeout=20)
    except requests.RequestException as e:      # its text holds the private link, so only the type is shown
        raise RosterError(f"no connection ({type(e).__name__})")
    if not r.ok or not r.content.startswith(b"PK"):
        raise RosterError(f"the link did not give an Excel file (HTTP {r.status_code}), it may need a sign-in now")
    return r.content


def _month_tab(wb, day):
    for ws in wb.worksheets:
        m = re.match(r"CC\s+([A-Za-z]{3})[A-Za-z]*\s+(\d\d)$", ws.title.strip())
        if m and m.group(1).title() == f"{day:%b}" and 2000 + int(m.group(2)) == day.year:
            return ws
    raise RosterError(f"there is no tab for {day:%B %Y}")


def from_workbook(content, day, shift):
    """Names marked as working in the shift's team on that day, in sheet order."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    except Exception:
        raise RosterError("the Excel file is damaged")
    ws = _month_tab(wb, day)
    heads = [(c.column, c.value) for c in ws[1]]
    name_cols = [col for col, v in heads if str(v or "").strip().lower() == "name"]
    day_cols = [col for col, v in heads if v == day.day]
    if not day_cols:
        raise RosterError(f"tab {ws.title.strip()!r} has no column for day {day.day}")
    names, found = [], False
    for col in day_cols:        # usually one; two on the day the teams change
        name_col = max((n for n in name_cols if n < col), default=1)
        team = None
        for r in range(2, ws.max_row + 1):
            name = str(ws.cell(r, name_col).value or "").strip()
            if name.startswith("Team"):
                m = re.search(r"\b(Morning|Afternoon|Night)\b", name, re.I)
                team = m.group(1).title() if m else None
                found = found or team == shift
            elif name and team == shift and str(ws.cell(r, col).value or "").strip().upper() == WORKING:
                names.append(name)
    if not found:
        raise RosterError(f"tab {ws.title.strip()!r} has no team heading for {shift}")
    return list(dict.fromkeys(names))


def _from_file(shift):
    """Who usually works this shift, from roster.json."""
    path = Path(os.environ.get("ROSTER_FILE") or Path(__file__).resolve().parent.parent / "roster.json")
    if not path.exists():
        return []
    try:
        return [n.strip() for n in json.loads(path.read_text(encoding="utf-8-sig")).get(shift, []) if n.strip()]
    except (ValueError, AttributeError, TypeError):
        raise ValueError("roster.json is not valid, expected {\"Morning\": [\"Name\"], ...}")
