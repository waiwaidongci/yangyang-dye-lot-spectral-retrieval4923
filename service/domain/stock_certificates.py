"""Apply independently versioned operational controls to search candidates."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import swatches as collection, spectral_profiles as policy


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS control(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            version INTEGER NOT NULL,
            starts TEXT NOT NULL,
            config TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(channel,key,version),
            UNIQUE(channel,key,starts)
        )
    """)


def snapshot(db, channel, key, day):
    row = db.execute(
        "SELECT version,starts,config,digest FROM control "
        "WHERE channel=? AND key=? AND starts<=? ORDER BY starts DESC LIMIT 1",
        (channel, key, day),
    ).fetchone()
    if row is None:
        return {"control_version": None, "config": None, "control_digest": None}
    return {"control_version": row["version"], "config": json.loads(row["config"]),
            "control_digest": row["digest"], "starts": row["starts"]}


def publish(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    collection.read(db, {"channel": channel, "key": key})
    version = collection.revision_of(data["version"])
    starts = policy.day_of(data["starts"])
    config = normalize_control(data["config"])
    digest = payload_hash(config)
    existing = db.execute(
        "SELECT starts,digest FROM control WHERE channel=? AND key=? AND version=?",
        (channel, key, version),
    ).fetchone()
    if existing is not None:
        if (existing["starts"], existing["digest"]) != (starts, digest):
            raise ServiceError(409, "control_immutable", "Existing control cannot be rewritten")
        return snapshot(db, channel, key, starts)
    latest = db.execute(
        "SELECT version,starts FROM control "
        "WHERE channel=? AND key=? ORDER BY version DESC LIMIT 1", (channel, key),
    ).fetchone()
    if latest and (version <= latest["version"] or starts <= latest["starts"]):
        raise ServiceError(409, "control_out_of_order", "Control version and effective date must advance")
    db.execute("INSERT INTO control VALUES(?,?,?,?,?,?)",
               (channel, key, version, starts, encode(config), digest))
    return snapshot(db, channel, key, starts)


def read(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    day = policy.day_of(data["day"])
    return {"key": key} | snapshot(db, channel, key, day)


def history(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    rows = db.execute(
        "SELECT version,starts,config,digest FROM control WHERE channel=? AND key=? "
        "ORDER BY version DESC LIMIT 50", (channel, key),
    )
    return {"key": key, "control_history": [
        {"version": row["version"], "starts": row["starts"],
         "config": json.loads(row["config"]), "digest": row["digest"]} for row in rows
    ]}


def eligibility(db, channel, record, query):
    live = snapshot(db, channel, record["key"], query["day"])
    if live["config"] is None:
        return live | {"eligible": False, "reason": "missing_control"}
    allowed, reason = qualify(record["data"], live["config"],
                              query | {"source_revision": record["revision"]})
    return live | {"eligible": allowed, "reason": reason}


def inspect(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    keys = data.get("keys", [])
    if not isinstance(keys, list) or not 1 <= len(keys) <= 100:
        raise ValueError("keys must contain 1–100 source identifiers")
    states = {}
    for key in keys:
        key = collection.key_of(key)
        if key not in states:
            states[key] = snapshot(db, channel, key, day)
    absent = [key for key, control in states.items() if control["config"] is None]
    return {"day": day, "controls": states, "missing": sorted(absent)}


def integer(value, name, minimum=0, maximum=100_000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def choice(value, name, allowed):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(sorted(allowed))}")
    return value




def normalize_control(raw):
    passed = raw["passed"]
    if type(passed) is not bool:
        raise ValueError("passed must be a boolean")
    return {"passed": passed, "stock_grams": integer(raw["stock_grams"], "stock_grams", 0, 10**7),
            "certified_revision": collection.revision_of(raw["certified_revision"]),
            "through": policy.day_of(raw["through"])}


def qualify(source, control, query):
    if not control["passed"]:
        return False, "quarantined_stock"
    if control["certified_revision"] != query["source_revision"]:
        return False, "pending_sample_review"
    if query["day"] > control["through"]:
        return False, "certificate_expired"
    if query["grams"] > control["stock_grams"]:
        return False, "insufficient_stock"
    return True, None


def certificate_gaps(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    grams = integer(data.get("grams", 1), "grams", 1, 10**7)
    results = {}
    for record in collection.active_records(db, channel):
        checked = eligibility(db, channel, record, {"day": day, "grams": grams})
        key = checked["reason"] or "certified"
        results.setdefault(key, []).append(record["key"])
    return {"minimum_grams": grams, "lots": results}
