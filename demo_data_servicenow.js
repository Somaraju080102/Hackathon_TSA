// Demo data for the handover app: resolved incidents with past dates, so History has something to learn from.
// Run in a ServiceNow DEV instance only: All > "Scripts - Background", paste, "Run script" (scope: global).
// Safe to run again. To remove everything it created, set REMOVE = true and run it once more.
(function () {
var REMOVE = false;
var GROUP = 'TSA';
var TAG = 'handover-demo';

if (gs.getProperty('instance_name').indexOf('dev') !== 0) { gs.print('Not a developer instance, nothing done.'); return; }

if (REMOVE) {
  ['incident', 'cmdb_ci_service'].forEach(function (table) {
    var old = new GlideRecord(table);
    old.addQuery('correlation_id', 'STARTSWITH', TAG);
    old.query();
    var n = 0;
    while (old.next()) { old.setWorkflow(false); old.deleteRecord(); n++; }
    gs.print('Removed ' + n + ' from ' + table);
  });
  return;
}

// [configuration item, priority, root cause, fix, [[days ago, minutes to solve, solved by, short description]]]
var FAMILIES = [
  ["Barclay", "P2", "Service ran out of memory during the overnight batch", "Restarted the Barclay services and confirmed the health check was green", [[3, 35, "Karthik", "Barclay services went down after overnight batch"], [11, 42, "Karthik", "Barclay services not responding"], [19, 30, "Soma", "Barclay services down, users see a blank page"], [33, 38, "Karthik", "Barclay services went down"], [48, 50, "Radha", "Barclay services down after batch run"], [66, 45, "Karthik", "Barclay services stopped responding"]]],
  ["Barclay", "P2", "Heap size too small for month-end load", "Increased the JVM heap size from 2 GB to 4 GB and restarted the services", [[27, 120, "Karthik", "Barclay services slow and then went down at month end"], [57, 110, "Radha", "Barclay services slow during month-end processing"]]],
  ["Barclay", "P1", "Transaction log filled the database disk", "Cleared old transaction log files, then restarted the database and the Barclay services", [[8, 95, "Radha", "Barclay databases went down, unable to restart services"], [41, 105, "Radha", "Barclay databases down, services unable to connect"], [74, 88, "Anand", "Barclay database went down"]]],
  ["Tomcat", "P1", "Old Tomcat process was still holding port 8080", "Stopped the hung Java process holding port 8080, then restarted Tomcat", [[5, 25, "Soma", "Unable to restart tomcat, port 8080 already in use"], [22, 28, "Soma", "Unable to restart tomcat"], [37, 22, "Sai", "Tomcat restart fails, port already in use"], [59, 30, "Soma", "Unable to start tomcat after shutdown"]]],
  ["Tomcat", "P2", "Stale process id file left behind after patching", "Removed the stale PID and temp files, then restarted Tomcat", [[15, 30, "Soma", "Tomcat not starting after server patching"], [45, 34, "Sai", "Tomcat not starting after patch reboot"]]],
  ["Prod Server", "P1", "Root disk full, the server stopped responding", "Removed old log files from the root disk and rebooted the server", [[6, 55, "Sruthi", "Prod server went down, not reachable"], [29, 48, "Sruthi", "Prod server went down"], [52, 60, "Kamal", "Prod server not reachable, disk alert before it went down"]]],
  ["Prod Server", "P1", "Server did not come back up after the patch reboot", "Rebooted the server from the console and checked all services started", [[17, 45, "Sruthi", "Prod server down after patching"], [63, 52, "Kamal", "Prod server did not come up after patch window"]]],
  ["Oracle DB", "P2", "Listener stopped after a password change", "Reset the service account password in the listener and restarted the database", [[13, 65, "Radha", "Production databases down, listener not running"], [50, 70, "Radha", "Database listener not running, applications cannot connect"]]],
  ["Claims API", "P2", "Connection pool exhausted after a traffic spike", "Restarted the API service and raised max pool size from 50 to 100", [[9, 40, "Satya", "Claims API response time above 5 seconds"], [36, 55, "Harshitha", "Claims API timing out for users"], [70, 48, "Satya", "Claims API very slow, requests timing out"]]],
  ["Member Portal", "P1", "Login certificate expired", "Renewed the expired certificate and restarted the login service", [[24, 80, "Varsha", "Members unable to log in, authentication timeouts"], [68, 90, "Surya", "Member portal login failing for all users"]]],
  ["Reporting DB", "P3", "Old export files were never cleaned up", "Archived exports older than 30 days and added a weekly cleanup job", [[21, 40, "Uday", "Disk usage at 88 percent on reporting server"], [55, 35, "Uday", "Reporting server disk almost full"]]]
];

var group = new GlideRecord('sys_user_group');
if (!group.get('name', GROUP)) { gs.print('Group not found: ' + GROUP); return; }

var people = {};                                   // lower-case name -> sys_id
var m = new GlideRecord('sys_user_grmember');
m.addQuery('group', group.getUniqueValue());
m.query();
while (m.next()) people[m.user.name.toString().trim().toLowerCase()] = m.getValue('user');

function ciId(name) {
  var ci = new GlideRecord('cmdb_ci');
  if (ci.get('name', name)) return ci.getUniqueValue();
  var created = new GlideRecord('cmdb_ci_service');
  created.initialize();
  created.setValue('name', name);
  created.setValue('correlation_id', TAG);
  return created.insert();
}

var made = 0, skipped = 0;
FAMILIES.forEach(function (family, f) {
  var ci = ciId(family[0]), priority = family[1];
  family[4].forEach(function (c, i) {
    var key = TAG + '-' + f + '-' + i;
    var there = new GlideRecord('incident');
    if (there.get('correlation_id', key)) { skipped++; return; }

    var opened = new GlideDateTime();
    opened.addDaysUTC(-c[0]);
    var resolved = new GlideDateTime(opened);
    resolved.addSeconds(c[1] * 60);
    var who = people[c[2].toLowerCase()] || '';

    var inc = new GlideRecord('incident');
    inc.newRecord();                              // fills the number
    inc.setWorkflow(false);                        // no business rules or emails, so the past dates stay
    inc.autoSysFields(true);
    inc.setValue('short_description', c[3]);
    inc.setValue('assignment_group', group.getUniqueValue());
    inc.setValue('assigned_to', who);
    inc.setValue('cmdb_ci', ci);
    inc.setValue('impact', priority === 'P3' ? 2 : 1);
    inc.setValue('urgency', priority === 'P1' ? 1 : 2);
    inc.setValue('priority', priority.substring(1));
    inc.setValue('state', 6);
    inc.setValue('incident_state', 6);
    inc.setValue('close_code', family[2]);        // the app shows this field as root cause
    inc.setValue('close_notes', family[3]);
    inc.setValue('opened_at', opened.getValue());
    inc.setValue('resolved_at', resolved.getValue());
    inc.setValue('resolved_by', who);
    inc.setValue('correlation_id', key);
    if (inc.insert()) made++;
  });
});
gs.print('Created ' + made + ' incidents, ' + skipped + ' were already there.');
})();
