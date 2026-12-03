"""Two-vat garment re-dye jobs with dual-illuminant color lines and a dosing ledger.

A re-dye job splits one garment order into two vats.  Every color decision is
held against two lights (daylight and store light): each vat against the
original sample, and the two vats against each other.  Dosing and retest
events share one append-only ledger whose autoincrement sequence defines the
authoritative booking order under concurrent writers.
"""
from fractions import Fraction
import json
import secrets

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import spectral_profiles as policy, stock_certificates as constraints
from . import swatches as collection

VATS = ("A", "B")
ILLUMINANTS = ("daylight", "store")
SELF_PAIR = "vat-vs-original"
PEER_PAIR = "vat-vs-vat"
BLEND_PAIR = "blend-vs-original"
MATERIAL_FLOOR = 100


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS redye_job(
            channel TEXT NOT NULL,
            job TEXT NOT NULL,
            fiber TEXT NOT NULL,
            target TEXT NOT NULL,
            vat_grams TEXT NOT NULL,
            illuminants TEXT NOT NULL,
            digest TEXT NOT NULL,
            opened_day TEXT NOT NULL,
            PRIMARY KEY(channel, job)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS redye_event(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            job TEXT NOT NULL,
            vat TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('dosing','retest')),
            lot_key TEXT,
            grams INTEGER,
            revision INTEGER,
            control_version INTEGER,
            reflectance TEXT,
            event_day TEXT NOT NULL,
            ref TEXT,
            digest TEXT NOT NULL,
            UNIQUE(channel, job, ref)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS redye_event_job ON redye_event(channel,job,seq)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS redye_dosing_lot ON redye_event(channel,lot_key,kind)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS redye_handover(
            channel TEXT NOT NULL,
            job TEXT NOT NULL,
            vat TEXT NOT NULL,
            receipt TEXT NOT NULL,
            dosing_seq INTEGER NOT NULL,
            lot_key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            control_version INTEGER,
            grams INTEGER NOT NULL,
            reflectance TEXT NOT NULL,
            mixed TEXT NOT NULL,
            basis TEXT NOT NULL,
            basis_digest TEXT NOT NULL,
            issued_day TEXT NOT NULL,
            PRIMARY KEY(channel, job, vat)
        )
    """)


# ---------------------------------------------------------------- admission

def vat_of(value):
    return constraints.choice(value, "vat", VATS)


def normalize_illuminants(raw):
    if not isinstance(raw, dict) or set(raw) != set(ILLUMINANTS):
        raise ValueError("illuminants must define exactly daylight and store")
    normalized = {}
    for name in ILLUMINANTS:
        config = raw[name]
        if not isinstance(config, dict):
            raise ValueError(f"{name} illuminant must be an object")
        weights = policy.vector(config["weights"], f"{name}.weights", 0, 1000)
        delta = constraints.integer(config["max_delta"], f"{name}.max_delta", 1, 3000)
        if not any(weights):
            raise ValueError(f"{name} needs at least one nonzero wavelength weight")
        normalized[name] = {"weights": weights, "max_delta": delta}
    return normalized


def normalize_vats(raw):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("a re-dye job needs exactly two vats")
    planned = {}
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("each vat entry must be an object")
        vat = vat_of(entry["vat"])
        grams = constraints.integer(entry["grams"], "grams", MATERIAL_FLOOR, 10**7)
        if vat in planned:
            raise ValueError(f"vat {vat} is listed twice")
        planned[vat] = grams
    if set(planned) != set(VATS):
        raise ValueError("vats must be A and B")
    return [{"vat": vat, "grams": planned[vat]} for vat in VATS]


def load_job(db, channel, job):
    row = db.execute("SELECT * FROM redye_job WHERE channel=? AND job=?",
                     (channel, job)).fetchone()
    if row is None:
        raise ServiceError(404, "redye_job_unknown", "No re-dye job with this identifier")
    return row


def open_job(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    fiber = policy.channel_of({"channel": data["fiber"]})
    target = policy.vector(data["target"], "target", 0, 10000)
    vats = normalize_vats(data["vats"])
    illuminants = normalize_illuminants(data["illuminants"])
    day = policy.day_of(data["day"])
    body = {"fiber": fiber, "target": target, "vats": vats, "illuminants": illuminants}
    digest = payload_hash(body)
    existing = db.execute(
        "SELECT digest FROM redye_job WHERE channel=? AND job=?", (channel, job),
    ).fetchone()
    if existing is not None:
        if existing["digest"] != digest:
            raise ServiceError(409, "redye_job_conflict", "Job already describes another request")
        return describe_job(db, load_job(db, channel, job))
    db.execute(
        "INSERT INTO redye_job(channel,job,fiber,target,vat_grams,illuminants,digest,opened_day) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (channel, job, fiber, encode(target), encode(vats), encode(illuminants), digest, day),
    )
    return describe_job(db, load_job(db, channel, job))


# ------------------------------------------------------------------ ledger

def job_events(db, channel, job):
    return db.execute(
        "SELECT * FROM redye_event WHERE channel=? AND job=? ORDER BY seq",
        (channel, job),
    ).fetchall()


def dosing_for(db, channel, job, vat):
    return db.execute(
        "SELECT * FROM redye_event WHERE channel=? AND job=? AND vat=? AND kind='dosing'",
        (channel, job, vat),
    ).fetchall()


def lot_grams_used(db, channel, lot_key):
    row = db.execute(
        "SELECT coalesce(sum(grams),0) AS used FROM redye_event "
        "WHERE channel=? AND lot_key=? AND kind='dosing'", (channel, lot_key),
    ).fetchone()
    return row["used"]


def effective_spectrum(events, vat):
    """Measured retest spectra win over the dosed swatch snapshot."""
    dosing = None
    measured = None
    for event in events:
        if event["vat"] != vat:
            continue
        if event["kind"] == "retest":
            measured = event
        elif dosing is None:
            dosing = event
    if measured is not None:
        return {"source": "retest", "seq": measured["seq"],
                "reflectance": json.loads(measured["reflectance"])}
    if dosing is not None:
        return {"source": "dosing", "seq": dosing["seq"],
                "reflectance": json.loads(dosing["reflectance"]),
                "lot_key": dosing["lot_key"]}
    return None


def record_dosing(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    row = load_job(db, channel, job)
    vat = vat_of(data["vat"])
    day = policy.day_of(data["day"])
    lot_key = collection.key_of(data["lot_key"])
    grams = constraints.integer(data["grams"], "grams", MATERIAL_FLOOR, 10**7)
    ref = policy.version_of(data["dosing_ref"])
    duplicate = db.execute(
        "SELECT * FROM redye_event WHERE channel=? AND job=? AND ref=?",
        (channel, job, ref),
    ).fetchone()
    if duplicate is not None:
        if duplicate["kind"] != "dosing" or duplicate["vat"] != vat or duplicate["lot_key"] != lot_key:
            raise ServiceError(409, "dosing_reference_conflict",
                               "Dosing reference already describes another event")
        return render_event(duplicate, deduplicated=True)
    if dosing_for(db, channel, job, vat):
        raise ServiceError(409, "vat_already_dosed",
                           "The vat already has a dosing entry; retries must reuse dosing_ref")
    planned = {entry["vat"]: entry["grams"] for entry in json.loads(row["vat_grams"])}
    if grams > planned[vat]:
        raise ValueError("dosing grams cannot exceed the planned vat quantity")
    record = collection.get_head(db, channel, lot_key)
    if record is None or not record["active"]:
        raise ServiceError(409, "source_inactive", "Dosing lot is not an active swatch")
    source = collection.hydrate(record)
    if source["data"]["fiber"] != row["fiber"]:
        raise ValueError("dosing lot fiber does not match the re-dye job")
    if source["data"]["sampled"] > day:
        raise ValueError("dosing lot was sampled after the dosing day")
    certificate = constraints.snapshot(db, channel, lot_key, day)
    if certificate["config"] is None:
        raise ServiceError(409, "missing_control", "Lot has no stock certificate for this day")
    config = certificate["config"]
    if not config["passed"]:
        raise ServiceError(409, "quarantined_stock", "Lot is quarantined by quality control")
    if config["certified_revision"] != source["revision"]:
        raise ServiceError(409, "pending_sample_review",
                           "Certificate does not cover the current swatch revision")
    if day > config["through"]:
        raise ServiceError(409, "certificate_expired", "Stock certificate expired")
    available = config["stock_grams"] - lot_grams_used(db, channel, lot_key)
    if grams > available:
        raise ServiceError(409, "insufficient_stock",
                           f"Only {available} g remain under the certificate")
    reflectance = source["data"]["reflectance"]
    digest = payload_hash({"vat": vat, "lot": lot_key, "grams": grams, "day": day, "ref": ref})
    cursor = db.execute(
        "INSERT INTO redye_event(channel,job,vat,kind,lot_key,grams,revision,control_version,"
        "reflectance,event_day,ref,digest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (channel, job, vat, "dosing", lot_key, grams, source["revision"],
         certificate["control_version"], encode(reflectance), day, ref, digest),
    )
    return render_event(db.execute("SELECT * FROM redye_event WHERE seq=?",
                                   (cursor.lastrowid,)).fetchone())


def record_retest(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    load_job(db, channel, job)
    vat = vat_of(data["vat"])
    day = policy.day_of(data["day"])
    reflectance = policy.vector(data["reflectance"], "reflectance", 0, 10000)
    if not dosing_for(db, channel, job, vat):
        raise ServiceError(409, "vat_not_dosed", "A retest needs a dosing entry first")
    digest = payload_hash({"vat": vat, "reflectance": reflectance, "day": day})
    cursor = db.execute(
        "INSERT INTO redye_event(channel,job,vat,kind,reflectance,event_day,digest) "
        "VALUES(?,?,?,?,?,?,?)",
        (channel, job, vat, "retest", encode(reflectance), day, digest),
    )
    return render_event(db.execute("SELECT * FROM redye_event WHERE seq=?",
                                   (cursor.lastrowid,)).fetchone())


def render_event(row, deduplicated=False):
    event = {"seq": row["seq"], "vat": row["vat"], "kind": row["kind"],
             "event_day": row["event_day"], "deduplicated": deduplicated}
    if row["kind"] == "dosing":
        event.update({"lot_key": row["lot_key"], "grams": row["grams"],
                      "revision": row["revision"], "control_version": row["control_version"],
                      "dosing_ref": row["ref"],
                      "reflectance": json.loads(row["reflectance"])})
    else:
        event["reflectance"] = json.loads(row["reflectance"])
    return event


def ledger(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    load_job(db, channel, job)
    return {"job": job, "events": [render_event(row) for row in job_events(db, channel, job)]}


# ------------------------------------------------------------- color lines

def line_error(numerator, denominator, target, weights):
    """Exact weighted squared error.

    Spectra are integer vectors (denominator 1) or gram-weighted blends held
    as numerator/denominator.  Returned values stay in integer space so the
    squared-distance threshold never depends on floating point rounding.
    """
    scaled = sum((num - band * denominator) ** 2 * weight
                 for num, band, weight in zip(numerator, target, weights))
    scale = denominator * denominator
    return scaled, scale


def evaluate_line(numerator, denominator, target, illuminant, pair):
    weights = illuminant["weights"]
    weight_sum = sum(weights)
    scaled_error, scale = line_error(numerator, denominator, target, weights)
    budget = illuminant["max_delta"] ** 2 * weight_sum * scale
    margin = budget - scaled_error
    return {
        "illuminant": None,  # filled by caller which knows the name
        "pair": pair,
        "squared_error": scaled_error,
        "scale": scale,
        "budget": budget,
        "margin": margin,
        "passed": margin >= 0,
        "headroom": round(float(Fraction(margin, budget)), 6),
        "rms_delta": round((scaled_error / (weight_sum * scale)) ** 0.5, 3),
    }


def blended_reflectance(first, first_grams, second, second_grams):
    total = first_grams + second_grams
    numerator = [a * first_grams + b * second_grams
                 for a, b in zip(first["reflectance"], second["reflectance"])]
    rounded = [(value + total // 2) // total for value in numerator]
    return {"numerator": numerator, "denominator": total,
            "reflectance": rounded,
            "vat_grams": {first["vat"]: first_grams, second["vat"]: second_grams}}


def color_lines(spectrum_a, spectrum_b, target, illuminants):
    """All job-level lines: each vat vs original, and the vats against each other."""
    lines = []
    for name in ILLUMINANTS:
        illuminant = illuminants[name]
        for spectrum, pair in ((spectrum_a, SELF_PAIR), (spectrum_b, SELF_PAIR)):
            line = evaluate_line(spectrum["reflectance"], 1, target, illuminant, pair)
            line["illuminant"] = name
            line["vat"] = spectrum["vat"]
            lines.append(line)
        line = evaluate_line(spectrum_a["reflectance"], 1, spectrum_b["reflectance"],
                             illuminant, PEER_PAIR)
        line["illuminant"] = name
        lines.append(line)
    return lines


def blend_lines(mixed, target, illuminants):
    lines = []
    for name in ILLUMINANTS:
        illuminant = illuminants[name]
        line = evaluate_line(mixed["numerator"], mixed["denominator"], target,
                             illuminant, BLEND_PAIR)
        line["illuminant"] = name
        lines.append(line)
    return lines


def headroom_fraction(line):
    return Fraction(line["margin"], line["budget"])


# ---------------------------------------------------------- lot selection

def candidate_lots(db, row, day, grams_needed):
    channel = row["channel"]
    target = json.loads(row["target"])
    candidates = []
    for record in collection.active_records(db, channel):
        source = record["data"]
        if source["fiber"] != row["fiber"] or source["sampled"] > day:
            continue
        certificate = constraints.snapshot(db, channel, record["key"], day)
        reasons = []
        config = certificate["config"]
        if config is None:
            reasons.append("missing_control")
        else:
            if not config["passed"]:
                reasons.append("quarantined_stock")
            if config["certified_revision"] != record["revision"]:
                reasons.append("pending_sample_review")
            if day > config["through"]:
                reasons.append("certificate_expired")
            available = config["stock_grams"] - lot_grams_used(db, channel, record["key"])
            if grams_needed > available:
                reasons.append("insufficient_stock")
        candidates.append({"lot_key": record["key"], "revision": record["revision"],
                           "control_version": certificate["control_version"],
                           "reflectance": source["reflectance"],
                           "remaining_grams": None if config is None else available,
                           "reasons": reasons})
    return candidates


def recommend(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    row = load_job(db, channel, job)
    day = policy.day_of(data["day"])
    events = job_events(db, channel, job)
    vat = data.get("vat")
    vat = vat_of(vat) if vat is not None else undosed_vat(events)
    peer_vat = "B" if vat == "A" else "A"
    peer_spectrum = effective_spectrum(events, peer_vat)
    if peer_spectrum is None:
        raise ServiceError(409, "peer_vat_not_ready",
                           "The other vat has no dosed or measured spectrum yet")
    planned = {entry["vat"]: entry["grams"] for entry in json.loads(row["vat_grams"])}
    dosed = dosing_for(db, channel, job, vat)
    if dosed:
        raise ServiceError(409, "vat_already_dosed", "Select a lot before dosing this vat")
    grams_needed = planned[vat]
    illuminants = json.loads(row["illuminants"])
    target = json.loads(row["target"])
    lots = candidate_lots(db, row, day, grams_needed)
    peer_marked = _marked(peer_spectrum, peer_vat)
    reports = []
    feasible = []
    for lot in lots:
        if lot["reasons"]:
            reports.append({"lot_key": lot["lot_key"], "eligible": False,
                            "remaining_grams": lot["remaining_grams"],
                            "reasons": lot["reasons"]})
            continue
        lines = []
        for name in ILLUMINANTS:
            illuminant = illuminants[name]
            own = evaluate_line(lot["reflectance"], 1, target, illuminant, SELF_PAIR)
            own["illuminant"] = name
            own["vat"] = vat
            cross = evaluate_line(lot["reflectance"], 1, peer_marked["reflectance"],
                                  illuminant, PEER_PAIR)
            cross["illuminant"] = name
            lines.extend((own, cross))
        report = {"lot_key": lot["lot_key"], "revision": lot["revision"],
                  "control_version": lot["control_version"],
                  "remaining_grams": lot["remaining_grams"], "eligible": True,
                  "lines": lines,
                  "min_headroom": round(float(min(headroom_fraction(line) for line in lines)), 6)}
        reports.append(report)
        if all(line["passed"] for line in lines):
            feasible.append((report, lines))
    peer_view = {"vat": peer_vat, **peer_spectrum}
    if not feasible:
        return {"job": job, "vat": vat, "day": day, "grams_needed": grams_needed,
                "status": "held", "considered": len(lots),
                "peer_spectrum": peer_view,
                "candidates": reports}
    # Deterministic maximin: largest headroom on the tightest line, lot key as tiebreaker.
    best_report, best_lines = feasible[0]
    best_fraction = min(headroom_fraction(line) for line in best_lines)
    for report, lines in feasible[1:]:
        fraction = min(headroom_fraction(line) for line in lines)
        if fraction > best_fraction or (
                fraction == best_fraction and report["lot_key"] < best_report["lot_key"]):
            best_report, best_lines, best_fraction = report, lines, fraction
    tightest = min(best_lines, key=headroom_fraction)
    return {"job": job, "vat": vat, "day": day, "grams_needed": grams_needed,
            "status": "recommended", "considered": len(lots),
            "peer_spectrum": peer_view,
            "selection": {"lot_key": best_report["lot_key"],
                          "revision": best_report["revision"],
                          "control_version": best_report["control_version"],
                          "tightest_line": tightest,
                          "min_headroom": best_report["min_headroom"]},
            "candidates": reports}


def undosed_vat(events):
    dosed = {event["vat"] for event in events if event["kind"] == "dosing"}
    pending = [vat for vat in VATS if vat not in dosed]
    if len(pending) != 1:
        raise ServiceError(409, "vat_selection_required",
                           "Name the vat when both vats are dosed or neither has started")
    return pending[0]


# ------------------------------------------------------------- handovers

def issue_handover(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    row = load_job(db, channel, job)
    vat = vat_of(data["vat"])
    day = policy.day_of(data["day"])
    existing = db.execute(
        "SELECT * FROM redye_handover WHERE channel=? AND job=? AND vat=?",
        (channel, job, vat),
    ).fetchone()
    if existing is not None:
        return render_handover(existing, frozen=True)
    dosing = dosing_for(db, channel, job, vat)
    if not dosing:
        raise ServiceError(409, "vat_not_dosed", "Dose the vat before issuing a handover")
    dosing = dosing[0]
    events = job_events(db, channel, job)
    illuminants = json.loads(row["illuminants"])
    target = json.loads(row["target"])
    spectrum = effective_spectrum(events, vat)
    own_lines = []
    for name in ILLUMINANTS:
        line = evaluate_line(spectrum["reflectance"], 1, target, illuminants[name], SELF_PAIR)
        line["illuminant"] = name
        line["vat"] = vat
        own_lines.append(line)
    failures = [line for line in own_lines if not line["passed"]]
    peer = "B" if vat == "A" else "A"
    peer_spectrum = effective_spectrum(events, peer)
    peer_lines = []
    mixed = None
    if peer_spectrum is not None:
        peer_lines = color_lines(_marked(spectrum, vat), _marked(peer_spectrum, peer),
                                 target, illuminants)
        peer_dosing = dosing_for(db, channel, job, peer)
        planned = {entry["vat"]: entry["grams"] for entry in json.loads(row["vat_grams"])}
        peer_grams = peer_dosing[0]["grams"] if peer_dosing else planned[peer]
        mixed = blended_reflectance(_marked(spectrum, vat), dosing["grams"],
                                    _marked(peer_spectrum, peer), peer_grams)
        failures.extend(line for line in peer_lines if not line["passed"])
        failures.extend(line for line in blend_lines(mixed, target, illuminants)
                        if not line["passed"])
    if failures:
        raise ServiceError(409, "color_line_failed",
                           "One or more illuminant color lines reject this handover")
    basis = {"illuminants": illuminants, "target": target,
             "own_lines": own_lines, "peer_lines": peer_lines,
             "effective_source": spectrum["source"], "effective_seq": spectrum["seq"],
             "dosing_seq": dosing["seq"]}
    receipt = secrets.token_hex(16)
    basis_digest = payload_hash(basis)
    db.execute(
        "INSERT INTO redye_handover(channel,job,vat,receipt,dosing_seq,lot_key,revision,"
        "control_version,grams,reflectance,mixed,basis,basis_digest,issued_day) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (channel, job, vat, receipt, dosing["seq"], dosing["lot_key"], dosing["revision"],
         dosing["control_version"], dosing["grams"], encode(spectrum["reflectance"]),
         encode(mixed), encode(basis), basis_digest, day),
    )
    return render_handover(db.execute(
        "SELECT * FROM redye_handover WHERE channel=? AND job=? AND vat=?",
        (channel, job, vat)).fetchone())


def _marked(spectrum, vat):
    return {"vat": vat, "reflectance": spectrum["reflectance"]}


def render_handover(row, frozen=False):
    basis = json.loads(row["basis"])
    return {"job": row["job"], "vat": row["vat"], "receipt": row["receipt"],
            "status": "frozen" if frozen else "issued",
            "issued_on": row["issued_day"], "lot_key": row["lot_key"],
            "revision": row["revision"], "control_version": row["control_version"],
            "grams": row["grams"], "reflectance": json.loads(row["reflectance"]),
            "mixed_reflectance": json.loads(row["mixed"]),
            "basis_digest": row["basis_digest"], "color_basis": basis}


def get_handover(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    vat = vat_of(data["vat"])
    row = db.execute(
        "SELECT * FROM redye_handover WHERE channel=? AND job=? AND vat=?",
        (channel, job, vat),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "handover_unknown", "No handover receipt for this vat")
    return render_handover(row, frozen=True)


# ----------------------------------------------------------------- reads

def describe_job(db, row):
    events = job_events(db, row["channel"], row["job"])
    handovers = db.execute(
        "SELECT vat FROM redye_handover WHERE channel=? AND job=?",
        (row["channel"], row["job"]),
    ).fetchall()
    effective = {vat: effective_spectrum(events, vat) for vat in VATS}
    return {"job": row["job"], "channel": row["channel"], "fiber": row["fiber"],
            "target": json.loads(row["target"]),
            "vats": json.loads(row["vat_grams"]),
            "illuminants": json.loads(row["illuminants"]),
            "opened_day": row["opened_day"], "digest": row["digest"],
            "effective_spectra": effective,
            "handover_vats": [entry["vat"] for entry in handovers]}


def read_job(db, data):
    channel = policy.channel_of(data)
    job = policy.version_of(data["job"])
    return describe_job(db, load_job(db, channel, job))
