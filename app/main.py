import base64
import binascii
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal

import requests
from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator, model_validator

# Before the app imports: app.confluence reads its settings on import.
# Variables already set (Codespaces secrets, the shell) win over .env.
load_dotenv(Path(__file__).resolve().parent.parent / ".env", encoding="utf-8-sig")

from app import draft as drafts  # noqa: E402
from app import insights  # noqa: E402
from app import teams  # noqa: E402
from app.confluence import (SHIFTS, Conflict, NoAccess, NotFound, Stale, get_shift, save_shift,  # noqa: E402
                            shift_version, search_handovers, search_incidents, get_handover)
from app.servicenow import ServiceNowError, live as live_tickets, public_url, pull_incidents, writeback_enabled  # noqa: E402
from app.sync import current_shift, run_sync  # noqa: E402


@asynccontextmanager
async def lifespan(_app):
    """Creates the handover draft at each shift end while the app is running (AUTO_DRAFT=0 turns it off)."""
    stop = threading.Event()
    if os.environ.get("AUTO_DRAFT", "1") != "0":
        threading.Thread(target=drafts.run_timer, args=(stop,), daemon=True).start()
    yield
    stop.set()


app = FastAPI(title="Handover App", lifespan=lifespan)
STATIC = Path(__file__).parent / "static"
LOCAL = ("127.0.0.1", "::1")


def _password_ok(header, password):
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        given = base64.b64decode(token, validate=True).decode().partition(":")[2]
    except (binascii.Error, UnicodeDecodeError):
        return False
    return secrets.compare_digest(given.encode(), password.encode())


@app.middleware("http")
async def guard(request: Request, call_next):
    """With APP_PASSWORD set, the browser asks for it (any user name). Without it, only this
    computer may use the app. POST /sync/{day}/{shift} has its own API key and is left to that."""
    path = request.url.path
    own_key = request.method == "POST" and re.fullmatch(r"/sync/[^/]+/[^/]+", path)
    if path != "/health" and not own_key:
        password = os.environ.get("APP_PASSWORD", "")
        if password:
            if not _password_ok(request.headers.get("authorization", ""), password):
                return PlainTextResponse("Password required", 401, {"WWW-Authenticate": 'Basic realm="Handover"'})
        elif request.client is None or request.client.host not in LOCAL:
            return PlainTextResponse("Set APP_PASSWORD to use the app from another computer", 403)
    return await call_next(request)


class Row(BaseModel):
    priority: Literal["P1", "P2", "P3", "P4"]
    incident: str
    ci: str = ""
    status: str
    next_action: str = ""
    assignee: str = ""
    previous_assignee: str = ""  # who had it before the handover
    sn_assignee: str = ""       # who ServiceNow said had it at the last pull, set by sync
    sn_state: str = ""          # state in ServiceNow (New, In Progress, On Hold...), set by sync
    opened_at: str = ""         # when ServiceNow opened it, set by sync
    update: str = ""            # what happened this shift, typed by people; sync never touches it
    state:Literal["open", "resolved"] = "open"
    root_cause: str = ""
    fix: str = ""

    @field_validator("incident")
    @classmethod
    def check_incident(cls, v):
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{3,4}\d{5,10}", v):
            raise ValueError("Incident number should look like INC0012345")
        return v

    @model_validator(mode="after")
    def check_rest(self):
        if not self.ci.strip():
            raise ValueError("Configuration item (service name) is required")
        if not self.assignee.strip():
            raise ValueError("Assigned To is required")
        if self.state == "resolved" and not (self.root_cause.strip() and self.fix.strip()):
            raise ValueError("Root cause and fix are required when resolving")
        return self

class ShiftIn(BaseModel):
    rows: list[Row]
    version: str                # from GET /shift, so a save cannot silently replace someone else's

    @model_validator(mode="after")
    def no_duplicates(self):
        nums = [r.incident for r in self.rows]
        if len(nums) != len(set(nums)):
            raise ValueError("Same incident number appears twice in this shift")
        return self


class DraftRow(BaseModel):
    """A row of a draft: the fields of Row, not checked until the handover is completed."""
    priority: Literal["P1", "P2", "P3", "P4"] = "P3"
    incident: str = ""
    ci: str = ""
    status: str = ""
    next_action: str = ""
    assignee: str = ""
    previous_assignee: str = ""
    sn_assignee: str = ""
    sn_state: str = ""
    opened_at: str = ""
    update: str = ""
    state: Literal["open", "resolved"] = "open"
    root_cause: str = ""
    fix: str = ""


class DraftIn(BaseModel):
    rows: list[DraftRow] | None = None
    team: list[str] | None = None
    version: str | None = None      # of the draft on screen; None when there is none yet


def _dicts(rows):
    return None if rows is None else [r.model_dump() for r in rows]


class BriefTicket(BaseModel):
    incident: str
    ci: str = ""
    status: str = ""


class BriefIn(BaseModel):
    tickets: list[BriefTicket]


def _day(s):
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise HTTPException(422, "Date must be YYYY-MM-DD")


def _shift(s):
    if s not in SHIFTS:
        raise HTTPException(422, f"Shift must be one of {SHIFTS}")
    return s


def _sn_errors(fn, *a, **kw):
    """Turn ServiceNow / Confluence failures into clear HTTP errors."""
    try:
        return fn(*a, **kw)
    except ServiceNowError as e:
        raise HTTPException(503, str(e))
    except Conflict:
        raise HTTPException(409, "Someone else saved at the same time, try again")
    except Stale as e:
        raise HTTPException(409, str(e))
    except NotFound:
        raise HTTPException(404, "No handover page with that id")
    except NoAccess as e:
        raise HTTPException(502, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except requests.HTTPError as e:
        resp = e.response
        code = resp.status_code if resp is not None else "?"
        who = "ServiceNow" if resp is not None and "/api/now/" in resp.url else "Confluence"
        if code == 401 and who == "ServiceNow":
            raise HTTPException(502, "ServiceNow rejected the login for its API (401). If the same login works in a "
                                     "browser, the instance is blocking basic authentication for this user's API calls.")
        if code in (401, 403):
            raise HTTPException(502, f"{who} rejected the login or permissions ({code}). Check the credentials.")
        raise HTTPException(502, f"{who} returned {code}")
    except requests.RequestException as e:
        url = getattr(e.request, "url", "") or ""
        who = "ServiceNow" if "/api/now/" in url else "Confluence"
        raise HTTPException(502, f"Could not reach {who}")


def require_api_key(x_api_key: str = Header("", alias="X-API-Key")):
    """/sync writes to Confluence, so it needs the SYNC_API_KEY secret in an X-API-Key header."""
    expected = os.environ.get("SYNC_API_KEY", "")
    if not expected:
        raise HTTPException(503, "SYNC_API_KEY is not set on the server, so saving sync is disabled")
    if not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(401, "Missing or wrong X-API-Key")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/now")
def now():
    """The shift running now, by SHIFT_TZ and SHIFT_HOURS."""
    day, shift = _sn_errors(current_shift)
    return {"day": day.isoformat(), "shift": shift}


@app.get("/config")
def config():
    return {"sn_url": public_url()}


@app.get("/shift/{day}/{shift}")
def read_shift(day: str, shift: str):
    return _sn_errors(get_shift, _day(day), _shift(shift))


@app.get("/pull")
def pull():
    """Active ServiceNow incidents only (kept for compatibility; the UI now uses /sync?dry_run=true)."""
    return _sn_errors(pull_incidents)


@app.post("/sync/{day}/{shift}/preview")
def sync_preview(day: str, shift: str, rows: list[dict] | None = Body(None, embed=True)):
    """Dry run: pull ServiceNow and merge, nothing is saved.
    Send {"rows": [...]} to merge into the rows being edited in the browser;
    without a body it merges into what is saved in Confluence."""
    return _sn_errors(run_sync, _day(day), _shift(shift), dry_run=True, base_rows=rows)


@app.post("/sync/{day}/{shift}", dependencies=[Depends(require_api_key)])
def sync(day: str, shift: str, dry_run: bool = False):
    """Pull the shift's incidents from ServiceNow and save them to the day's Confluence page."""
    result = _sn_errors(run_sync, _day(day), _shift(shift), dry_run=dry_run)
    insights.clear_cache()
    return result


@app.put("/shift/{day}/{shift}")
def write_shift(day: str, shift: str, body: ShiftIn):
    saved, _url = _sn_errors(save_shift, _day(day), _shift(shift), [r.model_dump() for r in body.rows],
                             body.version)
    insights.clear_cache()
    return {"ok": True, "version": shift_version(saved)}


@app.get("/drafts")
def list_drafts():
    return drafts.pending()


@app.get("/draft/{day}/{shift}")
def read_draft(day: str, shift: str):
    return {"draft": drafts.public(drafts.load(_day(day), _shift(shift)))}


@app.post("/draft/{day}/{shift}/pull")
def pull_draft(day: str, shift: str, body: DraftIn = DraftIn()):
    """Pull ServiceNow into the draft. Nothing is written to Confluence."""
    return _sn_errors(drafts.pull, _day(day), _shift(shift), _dicts(body.rows), body.team, body.version)


@app.put("/draft/{day}/{shift}")
def write_draft(day: str, shift: str, body: DraftIn):
    data = _sn_errors(drafts.save, _day(day), _shift(shift), _dicts(body.rows) or [], body.team or [], body.version)
    return {"ok": True, "version": drafts.version(data), "writeback": writeback_enabled()}


@app.post("/draft/{day}/{shift}/assign")
def assign_draft(day: str, shift: str, body: DraftIn):
    """Owners changed: save the draft and update ServiceNow straight away (if SN_WRITEBACK=1)."""
    return _sn_errors(drafts.assign, _day(day), _shift(shift), _dicts(body.rows) or [], body.team or [],
                      body.version)


@app.delete("/draft/{day}/{shift}")
def delete_draft(day: str, shift: str):
    drafts.discard(_day(day), _shift(shift))
    return {"ok": True}


@app.post("/draft/{day}/{shift}/complete")
def complete_draft(day: str, shift: str, body: ShiftIn):
    """"Handover complete": validate and publish to Confluence."""
    result = _sn_errors(drafts.complete, _day(day), _shift(shift), [r.model_dump() for r in body.rows], body.version)
    insights.clear_cache()
    return result


@app.get("/handover")
def search(q: str | None = None, label: str | None = None):
    return _sn_errors(search_handovers, q=q, label=label)


@app.get("/handover/{page_id}")
def read(page_id: str):
    if not re.fullmatch(r"\d{1,20}", page_id):
        raise HTTPException(422, "Bad page id")
    return _sn_errors(get_handover, page_id)


@app.get("/search")
def search_incident_rows(q: str):
    return _sn_errors(search_incidents, q)


@app.get("/live")
def live(incidents: str = Query("", max_length=4000)):
    """Current ServiceNow state of these incidents (comma separated), and open ones not in the list. Read only."""
    result = _sn_errors(live_tickets, [n for n in incidents.split(",") if n.strip()])
    insights.refresh_if_solved({n for n, t in result["tickets"].items() if t["resolved"]})
    return result


@app.get("/insights")
def history_insights(incident: str = "", ci: str = "", text: str = "",
                     days: int = Query(60, ge=7, le=insights.MAX_DAYS),
                     scope: Literal["auto", "ci", "similar"] = "auto"):
    """How incidents on this CI, or with a similar description, were solved before."""
    return _sn_errors(insights.build, incident, ci, text, days, scope)


class TicketRef(BaseModel):
    incident: str = Field("", max_length=40)
    ci: str = Field("", max_length=300)
    status: str = Field("", max_length=4000)


class PastFixIn(BaseModel):
    tickets: list[TicketRef] = Field(max_length=300)


@app.post("/pastfix")
def past_fix(body: PastFixIn):
    """Teams threads about these tickets, or tickets like them. Reads only."""
    try:
        return teams.search([t.model_dump() for t in body.tickets])
    except teams.TeamsError as e:
        raise HTTPException(502, str(e))


@app.post("/briefing")
def briefing(body: BriefIn):
    """The likely fix for each open ticket, from past incidents. Read only."""
    return _sn_errors(insights.briefing, [t.model_dump() for t in body.tickets[:100]])


@app.get("/trends")
def trends(days: int = Query(90, ge=7, le=insights.MAX_DAYS)):
    """Problems that keep coming back. Read only."""
    return _sn_errors(insights.trends, days)


@app.get("/health")
def health():
    return {"ok": True}
