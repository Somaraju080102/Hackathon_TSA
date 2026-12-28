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
- **New tickets assign themselves:** while the app runs, an unassigned open ticket is given to someone on the current shift in ServiceNow (needs `SN_WRITEBACK=1`, `AUTO_ASSIGN=0` turns it off) and appears on screen without pulling.
- **Next action fills itself:** from the latest work note in ServiceNow. Text typed by a person is never overwritten.
- **Resolved closes itself:** a ticket resolved in ServiceNow is written to Confluence under the shift it was resolved in and leaves the screen (checked every minute while the app runs, `AUTO_CLOSE=0` turns it off).
- **P3/P4 out of the way:** the app lists P1/P2 only. P3/P4 are assigned to the next shift automatically and summed up in one line (**Show P3/P4** lists them).
- **Clean Confluence page:** only P1/P2 are listed (`CONF_PRIORITIES`). The others are still assigned, stored with the page and carried to the next shift; the page shows how many and who has them.
- **One problem, many tickets:** when 3 or more open tickets look alike, the app suggests grouping them (tickets linked by *Parent incident* in ServiceNow group by themselves). One owner, one line on the page.
- **Handover window:** the first hour of each shift (06:30, 14:30, 22:30) shows the time left.
- **Progress tracking:** each open ticket shows if the team is working on it (work note in the last 30 minutes) or has had no update. Past fixes are pushed only when nobody is actively on it. The latest work note is written to the page at handover.
- **Automated sync:** `POST /sync/{day}/{shift}` pulls the shift's incidents from ServiceNow, merges
  them into the shift and saves to the day's Confluence page in one call. It needs an `X-API-Key` header.
- **Pull button in the app:** "Pull from ServiceNow" uses the same merge rules as a preview,
  applied to what is on screen. Nothing is saved until you click Save.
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
| Incident already in the shift | Priority, CI, status, assignee refreshed. Next action and notes typed by people are kept |
| Resolved, with root cause and fix | Row marked resolved |
| Resolved, root cause or fix empty | In a draft: row marked resolved, checklist asks for the missing text. In `/sync`: row stays open, status gets `[Resolved in ServiceNow: add root cause and fix, then mark resolved]` |
| (incident typed by hand, not in ServiceNow) | Left alone |
| Resolved outside the shift window | Noticed for every open row, same rules as above |
| (row already resolved in the app) | Never reopened by a pull or sync |

ServiceNow is asked, for the group in `SERVICENOW_ASSIGNMENT_GROUP`, for:
- **Open:** `assignment_group.name=<group>^active=true^stateNOT IN6,7,8`, of any age (no shift time filter). Resolved tickets stay `active=true` until they close, so states 6/7/8 are left out.
- **Unassigned:** the same, plus `^assigned_toISEMPTY`
- **Closed:** `stateIN6,7` resolved during the shift window

Each shift on the Confluence page has three sections, **Open**, **Unassigned** and **Closed** (`None` when empty).
A ticket with nobody assigned is listed only under Unassigned. Each sync logs the count per section.
If the sync logs that ServiceNow returned no open tickets but the group has some, check the integration user's roles and ACLs.

## Settings (Codespaces secrets, never commit them)
Locally, copy `.env.example` to `.env` and fill it in.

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
| `SN_TZ` | Time zone on the `SN_USER` profile in ServiceNow (default `UTC`). Must match, date filters use it |
| `SN_RCA_FIELD` | Field used as root cause (default `close_code`; many instances use `u_root_cause`) |
| `SN_FIX_FIELD` | Field used as fix (default `close_notes`) |
| `SHIFT_TZ` | Time zone the shifts are in (default `Asia/Kolkata`) |
| `SHIFT_HOURS` | Default `Morning=06:30-14:30,Afternoon=14:30-22:30,Night=22:30-06:30`. Night ends the next morning |
| `SYNC_API_KEY` | Long random string. Callers of `/sync` send it as `X-API-Key`. Make one with `python -c "import secrets;print(secrets.token_urlsafe(32))"` |
| `SN_MOCK` | `1` = use built-in sample tickets, no ServiceNow call |

### ServiceNow test user
1. On your test/PDI instance create a user (e.g. `handover.sync`) with **Web service access only** ticked.
2. Give it read-only access to incidents: role `itil` on a test instance, or `snc_read_only` + `itil` for read-only.
3. Set its time zone and put the same value in `SN_TZ`.
4. A PDI hibernates when unused. If the sync says "did not return JSON", open the instance in a browser to wake it.

Later, for production, swap basic auth for OAuth client credentials. Only `_cfg()`/`_get()` in `app/servicenow.py` change.

## Run
See **Quick start** above.

Sync a shift on demand:
```
curl -X POST -H "X-API-Key: $SYNC_API_KEY" http://localhost:8000/sync/2026-12-16/Morning
# preview only, nothing saved:
curl -X POST -H "X-API-Key: $SYNC_API_KEY" "http://localhost:8000/sync/2026-12-16/Morning?dry_run=true"
```
The response lists what was `added`, `updated`, `resolved` and `flagged`, plus the `page_url`.

### Shift handover
1. At each shift end (06:30, 14:30, 22:30 by default) the running app pulls ServiceNow into a **draft** for the
   incoming shift. To test or catch up, pick the incoming shift and click **Pull from ServiceNow**.
2. Open tickets start as **Unassigned**, with the previous owner shown.
3. Type the next shift's people, then assign one by one, in bulk, or with **Auto-assign**.
4. Fix anything the checklist marks, then click **Handover complete**. Only then is Confluence written:
   open tickets under the incoming shift, resolved ones under the shift that ended.

**Roster:** `roster.json` lists who usually works each shift, as ServiceNow display names. A new draft starts with
those people and assigns the tickets. If someone is away, remove them in the draft and their tickets are shared out;
the file is not changed.

**ServiceNow write-back:** with `SN_WRITEBACK=1`, `assigned_to` and a work note are set as soon as an owner is chosen:
on auto-assign (including the automatic draft), on a manual change, and again checked at **Handover complete**.
Discarding a draft does not undo this.
Only active incidents of the group are changed, only to members of the group. The API user needs write access.
Anyone who can reach the app can do this, so keep it private.

Drafts are stored in `data/drafts/` on the machine running the app.
`AUTO_DRAFT=0` turns the timer off. `python scheduler.py` (or `--once`) makes drafts without the web app.

## Test without ServiceNow or Confluence
```
python -m tests.smoke
```
This starts a fake Confluence and a fake ServiceNow and checks the whole flow: first sync, edits kept on re-sync,
resolve and flag rules, carry-over, version conflicts, paging, and error messages.

## Endpoints
| Method | Path | |
|---|---|---|
| POST | `/sync/{day}/{shift}` | Pull + merge + save to Confluence (API key) |
| POST | `/sync/{day}/{shift}/preview` | Pull + merge, nothing saved. Optional body `{"rows": [...]}` |
| GET | `/shift/{day}/{shift}` | Rows of a shift (or carry-over) |
| PUT | `/shift/{day}/{shift}` | Save rows from the app |
| GET | `/pull` | Raw active incidents (kept for compatibility) |
| GET | `/search?q=` | Search incident rows across days |
| GET | `/live?incidents=` | Current ServiceNow state of these incidents, and new ones |
| GET | `/insights?ci=&text=&days=60` | How similar incidents were solved |
| POST | `/briefing` | Likely fix for each open ticket |
| GET | `/trends` | Problems that keep coming back |
| GET | `/health` | Liveness check |

## Known limits
- The app UI has no login yet. Only `/sync` (which writes) is protected by the API key; the preview and the UI's Save are open
  to anyone who can reach the app, same as before.
- All Confluence edits appear under the token's account.
- Sync is on demand. To run it at each shift end, call `/sync` from a scheduler (GitHub Action cron, server cron).
