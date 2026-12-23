"""Review-only correlation. This module has no actuator or access policy."""
import json
import time
import urllib.request
from datetime import datetime

from ._storage import Database, mutex
from .face_gallery import VALID_ROLES
from .presence import MAX_SAMPLE_GAP, _NoRedirect, validate_http_url
from .privacy import is_stable_id, safe_label


def extract_wifi_sessions(rows, profiles=None, now=None):
    """Timestamp transitions at the first of two consecutive agreeing samples."""
    samples = sorted(dict(rows).items())
    if not samples:
        return []
    now = samples[-1][0] if now is None else now
    sessions = []
    for key in {k for _, devices in samples for k in devices}:
        if not is_stable_id(key):
            raise ValueError("Expected keyed devices")
        start = change = previous = pending = None
        current, label = "offline", ""
        for stamp, devices in samples:
            if stamp > now:
                break
            if previous is not None and stamp-previous > MAX_SAMPLE_GAP:
                start = pending = None
                current = "offline"
            item = devices.get(key)
            if not item:
                pending = None
                continue
            previous = stamp
            state = item["state"]
            if state == current:
                pending = None
                continue
            if pending != state:
                pending, change = state, stamp
                continue
            current, pending = state, None
            if state == "online":
                start, label = change, safe_label(item.get("label", ""))
            elif start is not None:
                if change-start >= 90:
                    sessions.append(dict(key=key, label=label, arrival=start, departure=change))
                start = None
        if start is not None and now-start >= 120 and now-previous <= MAX_SAMPLE_GAP:
            sessions.append(dict(key=key, label=label, arrival=start, departure=None))
    for session in sessions:
        for event in ("arrival", "departure"):
            t = session[event]
            session["solo_" + event] = t is not None and not any(
                other["key"] != session["key"] and other[event] is not None and abs(other[event]-t) <= 180
                for other in sessions)
    return sorted((s for s in sessions if s["key"] not in (profiles or {})),
                  key=lambda s: (s["arrival"], s["key"]))


def matching_rules(timestamp, rules):
    """Rules use local weekdays (Monday=0) and inclusive HH:MM windows."""
    local = datetime.fromtimestamp(timestamp)
    clock = local.strftime("%H:%M")
    return [safe_label(rule["label"]) for rule in rules
            if local.weekday() in rule.get("weekdays", range(7))
            and rule["start"] <= clock <= rule["end"]]


class WebhookNotifier:
    def __init__(self, url, *, allow_insecure_http=False):
        self.url = validate_http_url(url, allow_insecure_http=allow_insecure_http, allow_loopback_http=True)

    def notify(self, suggestion):
        payload = {k: suggestion[k] for k in ("id", "person", "cluster", "schedule")}
        payload["actions"] = ["approve", "dismiss"]
        request = urllib.request.Request(self.url, json.dumps(payload).encode(),
                                         {"Content-Type": "application/json"})
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=5):
            pass


class AutoEnrollEngine(Database):
    schema = """
    CREATE TABLE IF NOT EXISTS profiles(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS visits(device TEXT, arrival REAL, departure REAL, person TEXT,
        PRIMARY KEY(device,arrival));
    CREATE TABLE IF NOT EXISTS identity_links(person TEXT, kind TEXT, value TEXT, evidence INTEGER,
        last_seen REAL, PRIMARY KEY(person,kind,value));
    CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY, person TEXT, device TEXT,
        label TEXT, cluster TEXT, schedule TEXT, status TEXT DEFAULT 'pending', UNIQUE(device,cluster));
    """

    def __init__(self, db_path, gallery, profiles, *, stationary_prefixes=(), schedules=(),
                 window=180, notifier=None, reserved_names=()):
        super().__init__(db_path)
        self.gallery, self.profiles = gallery, profiles
        self.stationary_prefixes, self.schedules = tuple(stationary_prefixes), schedules
        self.window, self.notifier = window, notifier
        self.reserved_names = frozenset(reserved_names)

    @staticmethod
    def _link(db, person, kind, value, t):
        db.execute("""INSERT INTO identity_links VALUES(?,?,?,1,?)
            ON CONFLICT(person,kind,value) DO UPDATE SET
            evidence=evidence+1,last_seen=excluded.last_seen
            WHERE excluded.last_seen-last_seen>=600""", (person, kind, value, t))

    def scan(self, rows, ble=(), now=None):
        now = time.time() if now is None else now
        created = []
        ble = sorted(ble, key=lambda r: r["t"])
        with mutex(self.db_path.with_suffix(".lock")), self.connect(True) as db:
            sessions = extract_wifi_sessions(rows, self.profiles.load(), now)
            with self.gallery.connect() as faces:
                for session in sessions:
                    key, arrival = session["key"], session["arrival"]
                    events = [session[e] for e in ("arrival", "departure") if session["solo_" + e]]
                    if not events:
                        continue
                    observations = {}
                    for t in events:
                        for stamp, cluster in faces.execute("""SELECT t,cluster FROM sightings
                                WHERE person IS NULL AND t BETWEEN ? AND ?""",
                                (t-self.window, min(now, t+self.window))):
                            observations.setdefault(cluster, set()).add(stamp)
                    # Never pick between simultaneous unknown faces.
                    if len(observations) != 1:
                        continue
                    cluster, stamps = next(iter(observations.items()))
                    owners = {r[0] for r in db.execute("""SELECT person FROM identity_links
                        WHERE (kind='wifi' AND value=?) OR (kind='face' AND value=?)""", (key, cluster))}
                    if len(owners) > 1:
                        continue
                    if owners:
                        person = owners.pop()
                    else:
                        number = db.execute("INSERT INTO profiles DEFAULT VALUES").lastrowid
                        person = f"Person #{number}"
                        db.execute("UPDATE profiles SET name=? WHERE id=?", (person, number))
                    db.execute("""INSERT INTO visits VALUES(?,?,?,?) ON CONFLICT(device,arrival)
                                  DO UPDATE SET departure=coalesce(excluded.departure,departure)""",
                               (key, arrival, session["departure"], person))
                    for stamp in sorted(stamps):
                        self._link(db, person, "wifi", key, stamp)
                        self._link(db, person, "face", cluster, stamp)
                    for item in ble:
                        if (is_stable_id(item["id"]) and not item.get("label", "").startswith(self.stationary_prefixes)
                                and item["t"] <= now and any(abs(item["t"]-t) <= self.window for t in events)):
                            self._link(db, person, "ble", item["id"], item["t"])
                    hints = matching_rules(arrival, self.schedules)
                    for hint in hints:
                        self._link(db, person, "schedule", hint, arrival)
                    cursor = db.execute("""INSERT OR IGNORE INTO suggestions(person,device,label,cluster,schedule)
                        VALUES(?,?,?,?,?)""", (person, key, session["label"], cluster, ", ".join(hints)))
                    if cursor.rowcount:
                        created.append(dict(db.execute("SELECT * FROM suggestions WHERE id=?",
                                                       (cursor.lastrowid,)).fetchone()))
        if self.notifier:
            for suggestion in created:
                self.notifier.notify(suggestion)
        return created

    def suggestions(self, status=None):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM suggestions WHERE ? IS NULL OR status=?",
                                                (status, status))]

    def graph(self):
        with self.connect() as db:
            return {table: [dict(row) for row in db.execute(f"SELECT * FROM {table}")]
                    for table in ("profiles", "visits", "identity_links")}

    def dismiss_suggestion(self, suggestion_id):
        with self.connect(True) as db:
            return db.execute("UPDATE suggestions SET status='dismissed' WHERE id=? AND status='pending'",
                              (suggestion_id,)).rowcount

    def approve_suggestion(self, suggestion_id, name, role="friend", *, allow_existing=False):
        if role not in VALID_ROLES or not safe_label(name).strip() or name.startswith("Person #"):
            raise ValueError("Provide a name and a valid role")
        if name in self.reserved_names and not allow_existing:
            raise ValueError("Identity name is reserved in guard allowlist")
        with mutex(self.db_path.with_suffix(".lock")), self.connect(True) as db:
            row = db.execute("SELECT * FROM suggestions WHERE id=? AND status='pending'",
                             (suggestion_id,)).fetchone()
            if not row:
                raise ValueError("Suggestion is not pending")
            source, device, cluster = row["person"], row["device"], row["cluster"]
            loaded_profiles = self.profiles.load()
            linked = loaded_profiles.get(device)
            if linked and linked["person"] != name:
                raise ValueError("Conflicting device profile")
            with self.gallery.connect() as faces:
                existing_person = faces.execute("SELECT role FROM people WHERE name=?", (name,)).fetchone()
                owners = {r[0] for r in faces.execute("SELECT person FROM sightings WHERE cluster=?", (cluster,))}
            if not owners or owners - {None, name}:
                raise ValueError("Cluster expired or was assigned elsewhere")
            existing_profile = any(
                k != device and v.get("person") == name for k, v in loaded_profiles.items()
            )
            if (existing_person or existing_profile) and not allow_existing:
                raise ValueError("Identity already exists; pass allow_existing=True to attach new evidence")
            if existing_person and existing_person["role"] == "resident" and not allow_existing:
                raise ValueError("Refusing to attach enrollment evidence to an existing resident")
            # Retrying after an interrupted file write can reuse a named cluster.
            if None in owners:
                self.gallery.name_cluster(cluster, name, role)
            self.profiles.link(device, name, row["label"])
            if source != name:
                dismissed_clusters = {
                    r[0] for r in db.execute(
                        "SELECT cluster FROM suggestions WHERE person=? AND status='dismissed' AND cluster!=?",
                        (source, cluster),
                    )
                }
                for kind_val, val, ev, seen in db.execute(
                    "SELECT kind,value,evidence,last_seen FROM identity_links WHERE person=?", (source,)
                ):
                    if kind_val == "face" and val in dismissed_clusters:
                        continue
                    db.execute("""INSERT INTO identity_links VALUES(?,?,?,?,?)
                        ON CONFLICT(person,kind,value) DO UPDATE SET
                        evidence=evidence+excluded.evidence,
                        last_seen=max(last_seen,excluded.last_seen)""", (name, kind_val, val, ev, seen))
                db.execute("DELETE FROM identity_links WHERE person=?", (source,))
                db.execute("UPDATE visits SET person=? WHERE person=?", (name, source))
                db.execute("UPDATE suggestions SET person=? WHERE person=? AND status!='dismissed'", (name, source))
                db.execute("UPDATE OR IGNORE profiles SET name=? WHERE name=?", (name, source))
                db.execute("DELETE FROM profiles WHERE name=?", (source,))
            db.execute("UPDATE suggestions SET status='approved' WHERE id=?", (suggestion_id,))
        return dict(person=name, cluster=cluster, device=device, status="approved", lock_access_granted=False)
