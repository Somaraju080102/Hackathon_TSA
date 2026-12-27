"""Past fixes from the team's Microsoft Teams channel. Read only.

People work on an incident in the channel: a post, then replies saying what they tried and what fixed it.
This reads those threads and finds the ones about a ticket, or about a ticket like it.

Settings, one of:
  TEAMS_CHANNEL_LINK, TEAMS_CLIENT_ID, TEAMS_CLIENT_SECRET
               reads the channel itself. The link is the channel's "Get link to channel" in Teams;
               TEAMS_TENANT_ID, TEAMS_TEAM_ID and TEAMS_CHANNEL_ID can be given instead. The app
               registration needs ChannelMessage.Read.Group (consent for that one team) or
               ChannelMessage.Read.All, see docs/Teams_access_request.md
  TEAMS_FILE   a JSON file shaped like Microsoft Graph's answer for channel messages with replies

Test the connection:  python -m app.teams            (add a ticket number to see what it finds)
"""
import html
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

log = logging.getLogger("handover.teams")
LOGIN = "https://login.microsoftonline.com"
GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_KEYS = ("TEAMS_TENANT_ID", "TEAMS_CLIENT_ID", "TEAMS_CLIENT_SECRET", "TEAMS_TEAM_ID", "TEAMS_CHANNEL_ID")
TIMEOUT = 20
CACHE_SECONDS = 300
MAX_ITEMS = 1000
PER_TICKET = 5
NUMBER = re.compile(r"\b[A-Z]{3,4}\d{5,10}\b", re.I)
FIX = re.compile(r"\b(fix|fixed|resolved|resolution|root cause|rca|workaround|restarted|rolled back|rollback|"
                 r"solved|cleared|recycled|redeployed|reverted)\b", re.I)
NOT_FIXED = re.compile(r"(\bnot|n't)\s+(yet\s+)?(been\s+)?(fixed|resolved|solved)\b|"
                       r"\bno\s+(fix|resolution|workaround)\b", re.I)
# words too general to say that two tickets are alike
COMMON = set("about above after again also been before below check checked data down error errors from have here "
             "high incident into issue issues more over page please server service showing team than that their them "
             "there they this ticket time unable user users were what when with working".split())


class TeamsError(Exception):
    """Teams is set up but could not be read."""


def source():
    """"file", "channel", or "" when Teams is not set up."""
    if os.environ.get("TEAMS_FILE", "").strip():
        return "file"
    signed = all(os.environ.get(k, "").strip() for k in ("TEAMS_CLIENT_ID", "TEAMS_CLIENT_SECRET"))
    return "channel" if signed else ""


def _settings():
    """The Graph settings. The channel link fills the tenant, team and channel ids."""
    values = {k: os.environ.get(k, "").strip() for k in GRAPH_KEYS}
    link = os.environ.get("TEAMS_CHANNEL_LINK", "").strip()
    if link:
        url = urlparse(link)
        channel = re.search(r"/l/channel/([^/]+)", url.path)
        query = parse_qs(url.query)
        found = {"TEAMS_CHANNEL_ID": unquote(channel.group(1)) if channel else "",
                 "TEAMS_TEAM_ID": query.get("groupId", [""])[0],
                 "TEAMS_TENANT_ID": query.get("tenantId", [""])[0]}
        for key, value in found.items():
            values[key] = values[key] or value
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise TeamsError("Teams settings are incomplete: " + ", ".join(missing)
                         + ". Set TEAMS_CHANNEL_LINK to the channel's link from Teams")
    return values


def _plain(body):
    """The text of a message body, which Teams mostly sends as HTML."""
    body = body or {}
    text = str(body.get("content") or "")
    if body.get("contentType") == "html":
        text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d)>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _post(message):
    """{who, at, text, fix} of one message, or None for system notices, deleted and empty ones."""
    if message.get("messageType", "message") != "message" or message.get("deletedDateTime"):
        return None
    text = _plain(message.get("body"))
    if not text:
        return None
    sender = message.get("from") or {}
    who = (sender.get("user") or sender.get("application") or {}).get("displayName") or "Unknown"
    fix = bool(FIX.search(text)) and not NOT_FIXED.search(text) and not text.endswith("?")
    return {"who": who, "at": message.get("createdDateTime") or "", "text": text, "fix": fix}


def _threads(messages):
    out = []
    for m in messages:
        posts = [p for p in map(_post, [m, *(m.get("replies") or [])]) if p]
        if not posts:
            continue
        posts.sort(key=lambda p: p["at"])
        subject = (m.get("subject") or "").strip() or posts[0]["text"].split("\n")[0][:90]
        out.append({"id": str(m.get("id") or ""), "subject": subject, "url": m.get("webUrl") or "",
                    "at": posts[-1]["at"], "posts": posts})
    return out


def _from_file(name):
    path = Path(name)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path
    try:
        return list(json.loads(path.read_text(encoding="utf-8-sig"))["value"])
    except OSError:
        raise TeamsError(f"TEAMS_FILE was not found: {path.name}")
    except (ValueError, KeyError, TypeError):
        raise TeamsError(f'TEAMS_FILE {path.name} is not a channel export, expected {{"value": [messages]}}')


def _call(method, url, what, **kwargs):
    """One request to Microsoft. Messages never hold the address or the secret."""
    try:
        r = requests.request(method, url, timeout=TIMEOUT, **kwargs)
        data = r.json() if r.ok else None
    except ValueError:
        raise TeamsError("Microsoft did not answer with JSON")
    except requests.RequestException as e:
        raise TeamsError(f"No connection to Microsoft ({type(e).__name__})")
    if not r.ok:
        raise TeamsError(f"{what} (HTTP {r.status_code})")
    return data


def _all(url, token):
    """Every item of a Graph list, following its next links."""
    items = []
    while url and len(items) < MAX_ITEMS:
        if not url.startswith(GRAPH + "/"):      # never send the token anywhere else
            raise TeamsError("Microsoft sent an unexpected next page address")
        data = _call("get", url, "Teams did not show the channel. Check the team and channel ids, and that the "
                                 "app has ChannelMessage.Read.Group or ChannelMessage.Read.All",
                     headers={"Authorization": f"Bearer {token}"})
        items += data.get("value") or []
        url = data.get("@odata.nextLink")
    return items


def _from_graph():
    tenant, client, secret, team, channel = _settings().values()
    refused = "Microsoft did not accept the app sign-in. Check TEAMS_TENANT_ID, TEAMS_CLIENT_ID and TEAMS_CLIENT_SECRET"
    token = _call("post", f"{LOGIN}/{quote(tenant, safe='')}/oauth2/v2.0/token", refused,
                  data={"client_id": client, "client_secret": secret, "grant_type": "client_credentials",
                        "scope": "https://graph.microsoft.com/.default"}).get("access_token")
    if not token:
        raise TeamsError(refused)
    messages = _all(f"{GRAPH}/teams/{quote(team, safe='')}/channels/{quote(channel, safe='')}"
                    "/messages?$top=50&$expand=replies", token)
    for m in messages:
        if m.get("replies@odata.nextLink"):      # a long thread: the rest of its replies
            m["replies"] = (m.get("replies") or []) + _all(m["replies@odata.nextLink"], token)
    return messages


_cache = {"key": None, "at": 0.0, "threads": []}
_lock = threading.Lock()


def threads():
    """All threads of the channel, kept for a few minutes so that each screen does not read it again."""
    key = tuple(os.environ.get(k, "") for k in ("TEAMS_FILE", "TEAMS_CHANNEL_LINK", *GRAPH_KEYS))
    with _lock:
        if _cache["key"] != key or time.monotonic() - _cache["at"] > CACHE_SECONDS:
            name = os.environ.get("TEAMS_FILE", "").strip()
            found = _threads(_from_file(name) if name else _from_graph())
            _cache.update(key=key, at=time.monotonic(), threads=found)
            log.info("Teams: %d threads read", len(found))
        return _cache["threads"]


def clear_cache():
    _cache["key"] = None


def _words(text):
    text = re.sub(r"\[[^\]]*\]", " ", text.lower())      # the app's own [flags] are not about the problem
    return {w for w in re.findall(r"[a-z][a-z0-9]{3,}", text) if w not in COMMON}


def match(ticket, thread):
    """(score, why) of one thread for one ticket. Score 0 means not related."""
    text = "\n".join([thread["subject"], *(p["text"] for p in thread["posts"])])
    number = ticket.get("incident", "").strip().upper()
    if number and number in {n.upper() for n in NUMBER.findall(text)}:
        return 100, "This ticket"
    shared = _words(ticket.get("status", "")) & _words(text)
    ci = ticket.get("ci", "").strip()
    if ci and not ci.startswith("(") and re.search(rf"(?<!\w){re.escape(ci)}(?!\w)", text, re.I):
        return 10 + len(shared), "Same service"
    return (len(shared), "Similar words") if len(shared) >= 3 else (0, "")


def search(tickets):
    """For each ticket, the threads about it or like it, the closest first."""
    kind = source()
    if not kind:
        return {"configured": False, "results": {}, "note": "Past fixes: Teams is not connected yet (see README)."}
    found = threads()
    results = {}
    for ticket in tickets:
        number = ticket.get("incident", "").strip().upper()
        if not number:
            continue
        scored = [(match(ticket, t), t) for t in found]
        best = sorted((x for x in scored if x[0][0]), key=lambda x: (x[0][0], x[1]["at"]), reverse=True)
        if best:
            results[number] = [{**t, "why": why, "answer": next((p for p in reversed(t["posts"]) if p["fix"]), None)}
                               for (_, why), t in best[:PER_TICKET]]
    note = f"{len(found)} Teams threads read" + (" from a file" if kind == "file" else "") + "."
    return {"configured": True, "source": kind, "results": results, "note": note}


def main(args):
    """Check the connection with the settings in .env. Shows counts and titles, not the conversations."""
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", encoding="utf-8-sig")
    sys.stdout.reconfigure(errors="replace")      # emoji in a title must not stop a Windows console
    kind = source()
    if not kind:
        print("Teams is not set up. In .env set TEAMS_CHANNEL_LINK, TEAMS_CLIENT_ID and TEAMS_CLIENT_SECRET,\n"
              "or TEAMS_FILE=samples/teams_channel.json to try the made-up sample.")
        return 1
    try:
        found = threads()
    except TeamsError as e:
        print(f"FAILED: {e}")
        return 1
    numbered = sum(1 for t in found if NUMBER.search("\n".join([t["subject"], *(p["text"] for p in t["posts"])])))
    fixed = sum(1 for t in found if any(p["fix"] for p in t["posts"]))
    print(f"OK: {len(found)} threads read from " + ("the file." if kind == "file" else "the channel."))
    print(f"{numbered} mention a ticket number, {fixed} mention a fix.")
    print("Newest:")
    for t in sorted(found, key=lambda t: t["at"], reverse=True)[:5]:
        print(f"  {t['at'][:10]}  {t['subject']}")
    for number in args:
        results = search([{"incident": number}])["results"].get(number.strip().upper(), [])
        print(f"{number.upper()}: {len(results)} thread(s) mention it")
        for t in results:
            print(f"  {t['subject']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
