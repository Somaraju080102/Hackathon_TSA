"""Made-up solved incidents for demos, used only with HISTORY_SAMPLE=1.
The app labels them "Sample". They are never written to ServiceNow or Confluence."""
from datetime import timedelta

# (days ago, minutes to solve, priority, CI, problem, solved by, root cause, fix)
ROWS = [
    (4, 35, "P2", "Barclay", "Barclay services went down after overnight batch", "Karthik",
     "Service ran out of memory while the batch was running", "Restarted the Barclay services and confirmed the health check was green"),
    (13, 42, "P2", "Barclay", "Barclay services not responding", "Karthik",
     "Service ran out of memory", "Restarted the Barclay services and checked logins with the business team"),
    (22, 95, "P1", "Barclay", "Barclay databases went down, services unable to connect", "Radha",
     "Transaction log filled the disk", "Cleared old transaction log files, then restarted the database and the Barclay services"),
    (31, 38, "P2", "Barclay", "Barclay services down, users see a blank page", "Soma",
     "Service ran out of memory", "Restarted the Barclay services"),
    (47, 120, "P2", "Barclay", "Barclay services slow and then went down", "Karthik",
     "Heap size too small for month-end load", "Increased the JVM heap size from 2 GB to 4 GB and restarted the services"),
    (7, 25, "P1", "Tomcat", "Unable to restart tomcat, port 8080 already in use", "Soma",
     "Old Tomcat process was still holding the port", "Stopped the hung Java process holding port 8080, then restarted Tomcat"),
    (19, 30, "P2", "Tomcat", "Tomcat not starting after server patching", "Soma",
     "Old process id file left behind", "Removed the stale PID and temp files, then restarted Tomcat"),
    (38, 70, "P2", "Tomcat", "Tomcat restart failing with out of memory", "Sai",
     "Heap size larger than the memory free on the server", "Corrected the heap setting in setenv.sh and restarted Tomcat"),
    (9, 55, "P1", "Prod Server", "Prod server went down, not reachable", "Sruthi",
     "Root disk full, the server stopped responding", "Removed old log files from the root disk and rebooted the server"),
    (26, 48, "P1", "Prod Server", "Prod server down after patching", "Sruthi",
     "Server did not come back up after the patch reboot", "Rebooted the server from the console and checked all services started"),
    (52, 140, "P1", "Prod Server", "Prod server went down during peak hours", "Kamal",
     "Hardware fault on the primary node", "Failed over to the standby node and raised a vendor case"),
    (16, 65, "P2", "Oracle DB", "Production databases down, listener not running", "Radha",
     "Listener stopped after a password change", "Reset the service account password in the listener and restarted the database"),
]


def incidents(today):
    return [{"incident": f"SAMPLE{n:03d}", "priority": pri, "ci": ci, "problem": problem, "assignee": who,
             "root_cause": cause, "fix": fix, "resolved": True, "minutes": minutes, "url": "", "sample": True,
             "day": (today - timedelta(days=ago)).isoformat(), "first_day": (today - timedelta(days=ago)).isoformat()}
            for n, (ago, minutes, pri, ci, problem, who, cause, fix) in enumerate(ROWS, 1)]
