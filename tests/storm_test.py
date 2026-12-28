"""Test "one problem, many tickets": make 4 look-alike incidents in ServiceNow, then remove them.

  python tests/storm_test.py create   4 P2 incidents for the assignment group, left unassigned
  python tests/storm_test.py list     show the test incidents that exist
  python tests/storm_test.py remove   delete them

Uses the SN_* settings in .env. Only incidents tagged by this script are listed or deleted.
"""
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

TAG = "handover-storm-test"
BRANCHES = ["Chennai", "Pune", "Delhi", "Mumbai"]

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
TABLE = os.environ["SN_URL"].strip().rstrip("/") + "/api/now/table/incident"
AUTH = (os.environ["SN_USER"].strip(), os.environ["SN_PASS"].strip())
GROUP = os.environ["SERVICENOW_ASSIGNMENT_GROUP"].strip()


def call(method, url, **kwargs):
    r = requests.request(method, url, auth=AUTH, timeout=30, headers={"Accept": "application/json"}, **kwargs)
    r.raise_for_status()
    return r.json()["result"] if r.content else None


def existing():
    return call("GET", TABLE, params={"sysparm_query": f"correlation_id={TAG}",
                                      "sysparm_fields": "sys_id,number,short_description"})


def main(action):
    if action == "create":
        for branch in BRANCHES:
            made = call("POST", TABLE, params={"sysparm_input_display_value": "true"}, json={
                "short_description": f"Router down at branch office, users cannot reach the network ({branch})",
                "assignment_group": GROUP, "impact": "1", "urgency": "2", "correlation_id": TAG})
            print("created", made["number"], branch)
    elif action == "list":
        for t in existing():
            print(t["number"], t["short_description"])
        print(len(existing()), "test incident(s)")
    elif action == "remove":
        for t in existing():
            call("DELETE", f"{TABLE}/{t['sys_id']}")
            print("deleted", t["number"])
        print(len(existing()), "test incident(s) left")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
