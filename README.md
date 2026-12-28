# handover-app

**We hand over the knowledge, not only the tickets.**

Shift handover for a support team. It pulls open incidents from ServiceNow, helps assign them to the next shift,
shows how similar ones were fixed before, and publishes one Confluence page per day with a table each for the
Morning, Afternoon and Night shifts. ServiceNow stays the source of truth.

## Why
At shift change someone has to collect the open tickets, decide who takes each one and explain what to do.
By hand, tickets get missed and past fixes stay in people's heads. This app puts all of it on one screen.

## Quick start (Git Bash on Windows)
```bash
py -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
cp .env.example .env          # first time only, then fill it in
python -m uvicorn app.main:app --port 8000 --reload
```
Open http://localhost:8000. If you change `.env`, restart the server from a new terminal.

## Demo
**Data first**, use one of these, not both:
- **ServiceNow (developer instance):** as admin, open *Scripts - Background*, paste `demo_data_servicenow.js`
  and run it. It creates 31 resolved incidents for the group `TSA`. Set `REMOVE = true` in it to delete them again.
- **Built-in sample data:** start with `HISTORY_SAMPLE=1 python -m uvicorn app.main:app --port 8000`.
  Suggestions that include it are labelled **Sample**.

**Flow:** Pull from ServiceNow, Auto-assign, read **Start here**, open **History** on a ticket, **Handover complete**,
open the Confluence page, then resolve a ticket in ServiceNow and watch it close in the app.

## What it does
- **Automated sync:** `POST /sync/{day}/{shift}` pulls the shift's incidents from ServiceNow, merges
  them into the shift and saves to the day's Confluence page in one call. It needs an `X-API-Key` header.
- **Pull button in the app:** "Pull from ServiceNow" uses the same merge rules as a preview,
  applied to what is on screen. Nothing is saved until you click Save.
- The app shows when you last pulled, marks tickets **New** or **Changed**, links each ticket to
  ServiceNow and shows how old it is.
- **Current Status** is the ticket title from ServiceNow. Write your own notes under **Shift Update**;
  a pull never touches them.
- **Handover draft:** the next shift's people are added, tickets assigned, and only "Handover complete"
  writes to Confluence (see below).
- **Risk board:** the open tickets, most risky first, with the reason, and who has how much.
- **Past fixes:** what was done before, read from your Teams channel (see below).
- Open items carry over to the next shift, every incident number becomes a page label, and search works across days.

- **Start here:** counts, the three tickets to look at first and why, and a likely fix on every open ticket that was seen before (`POST /briefing`).
- **Ask the history:** describe a new problem to see what fixed it before. **What keeps coming back?** lists repeating problems and the hours they cost (`GET /trends`).
- **Demo data:** `demo_data_servicenow.js` creates resolved incidents with past dates in a developer instance. Do not combine it with `HISTORY_SAMPLE=1`.
- **History:** the History button on a ticket shows how incidents like it were solved before (last 1, 2 or 3 months).

### History
- **Which incidents:** same configuration item, or a similar description when the ticket has no CI. Read from ServiceNow and the handover pages.
- **What it shows:** how many were solved and how fast (median), the fixes used most, who solved them, and a hint to raise a
  problem record when the same fix was needed 3 or more times. **Use this fix** copies a past fix into Next Action.
- **How:** word matching and counting in `app/insights.py`, no AI. Fixes are grouped by wording (`ACTIONS`), so extend that list for your team's terms.
- Times come from ServiceNow. Incidents without a written fix are counted but cannot be suggested. Results are cached for 5 minutes.
- `HISTORY_SAMPLE=1` adds made-up incidents, labelled **Sample**, for a demo. They are never saved anywhere.

### Live from ServiceNow
Tickets are resolved in ServiceNow, not here. While the handover draft or the current shift is open, the app checks ServiceNow
every 20 seconds and when you come back to the tab (read only):
- **Resolved there:** the row closes here and the current shift is saved by itself (not while you have unsaved edits), with root cause and fix filled in. If one is missing, the checklist asks for it.
- **Reopened there:** the row opens again. Pages of past shifts are never changed.
- Each open ticket shows how long it has been open and its latest work note (this app's own notes are skipped).
- The checklist warns about P1/P2 tickets without a work note for a day, and tickets canceled or moved to another group.
- New open tickets of the group are announced; **Pull from ServiceNow** adds them.
- **Mark resolved** is only offered for rows that ServiceNow does not decide, such as rows typed by hand.

### Merge rules
| ServiceNow says | What happens to the row |
|---|---|
| New incident | Row added |
| Incident already in the shift | Priority, CI, status refreshed. Shift update, next action and notes typed by people are kept |
| Reassigned in ServiceNow | Assigned To follows. Otherwise the owner chosen in the app stays |
| Nobody assigned | Assigned To becomes `(unassigned)` |
| Resolved, with root cause and fix | Row marked resolved |
| Resolved, root cause or fix empty | In a draft: row marked resolved, checklist asks for the missing text. In `/sync`: row stays open, status gets `[Resolved in ServiceNow: add root cause and fix, then mark resolved]` |
| Open row no longer returned by the queries below | Looked up by number. Resolved: as above. Canceled, moved to another group or not found: flagged in Current Status |
| Canceled | Not carried over to the next shift |
| (incident typed by hand, not in ServiceNow) | Left alone |
| Resolved outside the shift window | Noticed for open rows that came from ServiceNow, same rules as above |
| (row already resolved in the app) | Never reopened by a pull or sync |

ServiceNow is asked, for the group in `SERVICENOW_ASSIGNMENT_GROUP`, for:
- **Open:** `assignment_group.name=<group>^active=true^stateNOT IN6,7,8`, of any age (no shift time filter). Resolved tickets stay `active=true` until they close, so states 6/7/8 are left out.
- **Unassigned:** the same, plus `^assigned_toISEMPTY`
- **Closed:** `stateIN6,7` resolved during the shift window

Each shift on the Confluence page has three sections, **Open**, **Unassigned** and **Closed** (`None` when empty).
A ticket with nobody assigned is listed only under Unassigned.
The app only writes to day pages it made itself: if another page already has that day's title, saving stops
with a message. If someone else saved a shift after you opened it, your save is refused instead of replacing theirs.
Confluence Cloud is used through its v2 API (the old v1 page endpoints return 410); Data Center uses v1. Each sync logs the count per section.
If the sync logs that ServiceNow returned no open tickets but the group has some, check the integration user's roles and ACLs.

## Settings (Codespaces secrets, never commit them)
Locally, copy `.env.example` to `.env` and fill it in. The web app and `scheduler.py` both read it
at start, so restart the app after changing it.

GitHub > Settings > Codespaces > Secrets > give this repo access. Restart the Codespace after adding.

| Name | Value |
|---|---|
| `CONF_URL` | Cloud: `https://name.atlassian.net/wiki`. Data Center: base URL without `/wiki` |
| `CONF_EMAIL` | Atlassian email (Cloud only) |
| `CONF_TOKEN` | Cloud: API token. Data Center: Personal Access Token |
| `CONF_AUTH_MODE` | `cloud` (default) or `datacenter` |
| `CONF_SPACE` | Space key of the handover space |
| `CONF_PARENT_ID` | Page ID of the parent page the day pages go under |
| `SN_URL` | `https://devXXXXX.service-now.com` |
| `SN_USER` / `SN_PASS` | ServiceNow integration user (see below) |
| `SERVICENOW_ASSIGNMENT_GROUP` | Required. Assignment group name, e.g. `App Support` (old name `SN_GROUP` still works) |
| `SN_TZ` | Time zone on the `SN_USER` profile in ServiceNow (default `UTC`). Only narrows the resolved-ticket query; times are checked against ServiceNow's UTC values |
| `SN_RCA_FIELD` | Field used as root cause (default `close_code`; many instances use `u_root_cause`) |
| `SN_FIX_FIELD` | Field used as fix (default `close_notes`) |
| `SHIFT_TZ` | Time zone the shifts are in (default `Asia/Kolkata`) |
| `SHIFT_HOURS` | Default `Morning=06:30-14:30,Afternoon=14:30-22:30,Night=22:30-06:30`. Minutes allowed (`06:30-14:30`). Night ends the next morning |
| `ROSTER_URL` | SharePoint link to the Excel roster. Empty = `roster.json` |
| `AUTO_DRAFT` | `0` = no automatic draft at each shift end |
| `SN_WRITEBACK` | `1` = set `assigned_to` and a work note in ServiceNow when an owner is chosen in a draft (default `0`) |
| `SYNC_API_KEY` | Long random string. Callers of `/sync` send it as `X-API-Key`. Make one with `python -c "import secrets;print(secrets.token_urlsafe(32))"` |
| `SN_MOCK` | `1` = use built-in sample tickets, no ServiceNow call |
| `APP_PASSWORD` | Password for the app. Without it, only the computer running the app can open it |

### ServiceNow test user
1. On your test/PDI instance create a user (e.g. `handover.sync`) with **Web service access only** ticked.
2. Give it read-only access to incidents: role `itil` on a test instance, or `snc_read_only` + `itil` for read-only.
3. Set its time zone and put the same value in `SN_TZ`.
4. If the app gets 401 although the same login works in a browser, add the role
   `snc_basic_auth_api_access` (ServiceNow's Basic Auth restriction blocks password API logins).
5. A PDI hibernates when unused. If the sync says "did not return JSON", open the instance in a browser to wake it.

Later, for production, swap basic auth for OAuth client credentials. Only `_cfg()`/`_get()` in `app/servicenow.py` change.

## Run
See **Quick start** above. To let other computers use it (or in Codespaces), set `APP_PASSWORD`
and add `--host 0.0.0.0`. The browser asks for the password; any user name works. The password is not
encrypted over plain `http`, so use this only on a trusted network or behind HTTPS.
With the `.venv` folder, this also works in both PowerShell and Git Bash without activating:
```
./.venv/Scripts/python.exe -m uvicorn app.main:app --port 8000
```
A plain `python` without the `tzdata` package makes Pull fail with 422 "Unknown time zone".

Sync a shift on demand:
```
curl -X POST -H "X-API-Key: $SYNC_API_KEY" http://localhost:8000/sync/2026-12-16/Morning
# preview only, nothing saved:
curl -X POST -H "X-API-Key: $SYNC_API_KEY" "http://localhost:8000/sync/2026-12-16/Morning?dry_run=true"
```
The response lists what was `added`, `updated`, `resolved` and `flagged`, plus the `page_url`.

### Shift handover
1. At each shift end the running app pulls ServiceNow into a **draft** for the incoming shift. To test or catch
   up, pick the incoming shift and click **Pull from ServiceNow**. A shift already saved in Confluence is not drafted.
2. Open tickets start as **Unassigned**, with the previous owner shown.
3. Type the next shift's people, then assign one by one, in bulk, or with **Auto-assign**.
4. Fix anything the checklist marks, then click **Handover complete**. Only then is Confluence written:
   open tickets under the incoming shift, resolved ones under the shift that ended.

If the outgoing shift saves notes after the draft was made, Handover complete stops and asks you to pull them in.

**Roster:** set `ROSTER_URL` in `.env` to the Excel roster on SharePoint. A new draft takes the people who are
marked `WD` for that date and shift, and assigns the tickets. The sheet is read again for each new draft.
Layout expected: one tab per month (`CC December 26`), day numbers in row 1, a `Name` column with a heading per
team that contains `Morning`, `Afternoon` or `Night`. A night shift uses the date it starts on.

The link must open without sign-in. If it cannot be read, the draft is still made and the screen says why.
With `ROSTER_URL` empty, `roster.json` is used instead (usual people per shift).

If someone is away, remove them in the draft and their tickets are shared out.

**ServiceNow write-back:** off by default. With `SN_WRITEBACK=1`, the owner and a work note are set as soon as an
owner is chosen, including by the automatic draft, and discarding a draft does not undo it. Only active incidents
of the group are changed, only to members of the group. The API user needs write access.

Drafts are stored in `data/drafts/` on the machine running the app.

### Risk board and past fixes
The **Risk board** appears above the table when the shift has open tickets. A ticket scores more for a higher
priority, no owner, 3 or more days open, P1/P2 without a next action, no shift update, or a ServiceNow flag.

**Past fix** shows the Teams threads about that ticket (by its number), about the same service (the
Configuration Item is named in the thread), or with similar words. "What was done" is the last message that
speaks of a fix, such as "fixed", "resolved", "root cause" or "restarted", so read the conversation too.

Connect the channel in `.env`: `TEAMS_CHANNEL_LINK`, `TEAMS_CLIENT_ID`, `TEAMS_CLIENT_SECRET`. The permission
to ask for and the steps are in [docs/Teams_access_request.md](docs/Teams_access_request.md). Then test it:
```
python -m app.teams                  # reads the channel: counts and the newest titles
python -m app.teams INC0010101       # also lists the threads that mention this ticket
```
To try the screen without Teams, set `TEAMS_FILE=samples/teams_channel.json` (made-up posts). Everyone who can
open the app can read the threads it shows.

### Daily sync at 07:00, 15:00 and 23:00
`scheduler.py` syncs the shift that just ended: 07:00 the previous day's Night, 15:00 Morning, 23:00 Afternoon
(times in `SHIFT_TZ`; change them with `SYNC_TIMES`, e.g. `07:00,15:00,23:00`). It reads `.env` itself.
```
python scheduler.py             # keeps running, syncs at each time (Ctrl+C to stop)
python scheduler.py --once      # sync the last finished shift now and exit (for Task Scheduler / cron)
python scheduler.py --dry-run   # preview only, nothing saved
```
It only syncs while the machine is on and the command is running. A failed run is logged and the next run goes ahead.

## Test without ServiceNow or Confluence
```
python -m tests.smoke
```
This starts a fake Confluence and a fake ServiceNow and checks the whole flow: first sync, edits kept on re-sync,
resolve and flag rules, carry-over, version conflicts, paging, login, and error messages.
Set `CONF_AUTH_MODE=datacenter` to run it against the Data Center API. GitHub runs both on every push
(`.github/workflows/tests.yml`).

## Endpoints
| Method | Path | |
|---|---|---|
| POST | `/sync/{day}/{shift}` | Pull + merge + save to Confluence (API key) |
| POST | `/sync/{day}/{shift}/preview` | Pull + merge, nothing saved. Optional body `{"rows": [...]}` |
| GET | `/shift/{day}/{shift}` | Rows of a shift (or carry-over) |
| PUT | `/shift/{day}/{shift}` | Save rows from the app. Body `{"rows": [...], "version": "..."}`, version from GET |
| GET | `/now` | The shift running now |
| GET | `/config` | ServiceNow address, for ticket links |
| GET | `/handover`, `/handover/{page_id}` | Search and read handover pages |
| GET | `/drafts` | Handovers not yet completed |
| GET, PUT, DELETE | `/draft/{day}/{shift}` | Read, save or discard a draft |
| POST | `/draft/{day}/{shift}/pull`, `/assign`, `/complete` | Pull into the draft, save owners, publish |
| GET | `/pull` | Raw active incidents (kept for compatibility) |
| GET | `/search?q=` | Search incident rows across days |
| GET | `/live?incidents=` | Current ServiceNow state of these incidents, and new ones |
| GET | `/insights?ci=&text=&days=60` | How similar incidents were solved |
| POST | `/pastfix` | Teams threads for the tickets sent. Body `{"tickets": [{"incident", "ci", "status"}]}` |
| POST | `/briefing` | Likely fix for each open ticket |
| GET | `/trends` | Problems that keep coming back |
| GET | `/health` | Liveness check |

## Known limits
- One shared password, no accounts per person.
- All Confluence edits appear under the token's account.
