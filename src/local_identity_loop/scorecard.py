"""Six timestamped signals per trip. Times are seconds on one clock."""
import json
import math
from statistics import mean

from ._storage import Database
from .privacy import safe_label

FIELDS = {
    "camera": ("kind",),
    "lan": ("method",),
    "primary": ("provider",),
    "ble": ("rssi", "surge"),
    "indoor": ("presence_flip", "heartbeat", "lux", "temp"),
    "face": ("confidence", "margin", "frames_matched", "face_px", "high_confidence"),
}
SHADOW = {"dry_run", "dry_run_would_unlock", "shadow_only"}


def collect_signals(observations):
    signals = {}
    for name, fields in FIELDS.items():
        observation = observations.get(name) or {}
        stamp = observation.get("t")
        if stamp is not None and not math.isfinite(stamp):
            raise ValueError("Invalid signal time")
        details = {k: observation[k] for k in fields if k in observation}
        for value in details.values():
            if isinstance(value, str):
                safe_label(value)
            elif not isinstance(value, (int, float, bool, type(None))):
                raise ValueError("Expected scalar observations")
        signals[name] = dict(details, t=stamp)
    lan, primary = signals["lan"], signals["primary"]
    if lan["t"] is not None and primary["t"] is not None:
        lan["lead_seconds"] = primary["t"] - lan["t"]
    return signals


def compute_trends(trips):
    """Newest first. Compare hit rate, then mean latency from trip reference."""
    trips = list(trips)[:20]
    def stats(group, signal):
        hits = [r["signals"][signal]["t"]-r["t"] for r in group
                if r["signals"][signal]["t"] is not None]
        return len(hits)/len(group), mean(hits) if hits else 0

    result = {}
    for key in FIELDS:
        if len(trips) <= 5:
            result[key] = "baseline"
            continue
        recent, lag = stats(trips[:5], key)
        older, prior = stats(trips[5:], key)
        delta = recent-older
        if delta == 0:
            delta = prior-lag if abs(prior-lag) >= 0.5 else 0
        result[key] = "improving" if delta > 0 else "worse" if delta < 0 else "steady"
    return result


def format_report(trip, trends):
    signals = trip["signals"]
    def order(key):
        stamp = signals[key]["t"]
        return stamp if stamp is not None else math.inf
    first = min(map(order, signals))
    lines = [f"### {trip['person']} · {trip['unlock_result']}", "",
             "| Signal | Delay | Trend | Evidence |", "|---|---:|---|---|"]
    for name in sorted(signals, key=order):
        stamp = signals[name]["t"]
        delay = "miss" if stamp is None else "**0.0s (FIRST)**" if stamp == first else f"+{stamp-first:.1f}s"
        details = ", ".join(f"{k} {round(v, 3) if isinstance(v, float) else v}"
                            for k, v in signals[name].items() if k != "t")
        lines.append(f"| {name} | {delay} | {trends[name]} | {details} |")
    return "\n".join(lines)


class SignalScorecard(Database):
    schema = """
    CREATE TABLE IF NOT EXISTS trips(id INTEGER PRIMARY KEY, person TEXT, t REAL,
        signals TEXT, unlock_result TEXT);
    CREATE INDEX IF NOT EXISTS trip_by_person ON trips(person,t);
    """
    format_report = staticmethod(format_report)

    def __init__(self, db_path, dedup_seconds=90):
        super().__init__(db_path)
        self.dedup_seconds = dedup_seconds

    @staticmethod
    def _trip(row):
        return dict(dict(row), signals=json.loads(row["signals"]))

    def record_trip(self, person, t, signals, unlock_result="dry_run"):
        safe_label(person)
        safe_label(unlock_result)
        data = collect_signals(signals)
        with self.connect(True) as db:
            row = db.execute("""SELECT * FROM trips WHERE person=? AND abs(t-?)<=?
                                ORDER BY abs(t-?) LIMIT 1""", (person, t, self.dedup_seconds, t)).fetchone()
            if row:
                trip = self._trip(row)
                if trip["unlock_result"] in SHADOW and unlock_result not in SHADOW:
                    trip["unlock_result"] = unlock_result
                for key, signal in data.items():
                    if trip["signals"][key]["t"] is None:
                        trip["signals"][key] = signal
                trip["signals"] = collect_signals(trip["signals"])
                db.execute("UPDATE trips SET signals=?,unlock_result=? WHERE id=?",
                           (json.dumps(trip["signals"]), trip["unlock_result"], trip["id"]))
                return trip
            cursor = db.execute("INSERT INTO trips(person,t,signals,unlock_result) VALUES(?,?,?,?)",
                                (person, t, json.dumps(data), unlock_result))
            return dict(id=cursor.lastrowid, person=person, t=t, signals=data, unlock_result=unlock_result)

    def recent(self, person=None):
        with self.connect() as db:
            return [self._trip(r) for r in db.execute("""SELECT * FROM trips WHERE ? IS NULL OR person=?
                      ORDER BY t DESC LIMIT 20""", (person, person))]

    def compute_trends(self, person=None):
        return compute_trends(self.recent(person))
