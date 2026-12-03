"""Rule coverage for two-vat garment re-dye jobs."""
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow, redye_jobs
from service.errors import ServiceError

DAY = {"weights": [1, 2, 3, 2, 1, 1], "max_delta": 400}
SHOP = {"weights": [1, 1, 2, 3, 2, 1], "max_delta": 300}
TARGET = [1000, 1100, 1200, 1300, 1400, 1500]
L1 = [1010, 1110, 1205, 1295, 1410, 1490]
L2 = [1012, 1108, 1206, 1296, 1408, 1492]
L3 = [1018, 1115, 1212, 1290, 1415, 1485]
FAR = [1900, 1900, 1900, 1900, 1900, 1900]


class RedyeCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "redye.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.app.dispatch("stage-spectrum-profile", {
            "version": "p1",
            "settings": {"fibers": ["cotton"], "weights": DAY["weights"],
                         "max_delta": DAY["max_delta"]}})
        self.app.dispatch("activate-spectrum-profile",
                          {"version": "p1", "starts": "2026-11-01"})

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def rejects(self, status, action, data):
        with self.assertRaises(ServiceError) as error:
            self.call(action, data)
        self.assertEqual(error.exception.status, status)
        return error.exception.code

    def swatch(self, key, reflectance, stock=10000, passed=True,
               revision=1, through="2026-12-31"):
        self.call("ingest-swatch", {"key": key, "revision": 1, "data": {
            "fiber": "cotton", "recipe": "R-" + key,
            "reflectance": reflectance, "sampled": "2026-10-20"}})
        self.call("certify-lot", {"key": key, "version": revision,
                                  "starts": "2026-11-02",
                                  "config": {"passed": passed,
                                             "certified_revision": revision,
                                             "stock_grams": stock, "through": through}})

    def job(self, job="J", vats=None, illuminants=None, target=TARGET):
        return self.call("open-redye-job", {
            "job": job, "day": "2026-11-05", "fiber": "cotton", "target": target,
            "vats": vats or [{"vat": "A", "grams": 500}, {"vat": "B", "grams": 300}],
            "illuminants": illuminants or {"daylight": DAY, "store": SHOP}})

    def dose(self, job, vat, lot, grams, ref, day="2026-11-05", request_id=None):
        return self.call("record-dosing", {"job": job, "day": day, "vat": vat,
                                           "lot_key": lot, "grams": grams,
                                           "dosing_ref": ref}, request_id)

    def recommend(self, job="J", day="2026-11-06", vat=None):
        data = {"job": job, "day": day}
        if vat is not None:
            data["vat"] = vat
        return self.call("recommend-redye-lot", data)


class JobAdmission(RedyeCase):
    def test_requires_both_illuminants(self):
        code = self.rejects(422, "open-redye-job", {
            "job": "J", "day": "2026-11-05", "fiber": "cotton", "target": TARGET,
            "vats": [{"vat": "A", "grams": 500}, {"vat": "B", "grams": 300}],
            "illuminants": {"daylight": DAY}})
        self.assertEqual(code, "invalid_action_input")

    def test_illuminant_needs_nonzero_weight(self):
        with self.assertRaisesRegex(ValueError, "nonzero"):
            redye_jobs.normalize_illuminants(
                {"daylight": {"weights": [0] * 6, "max_delta": 10}, "store": SHOP})

    def test_vats_must_be_a_and_b_with_floor(self):
        with self.assertRaises(ValueError):
            redye_jobs.normalize_vats([{"vat": "A", "grams": 50},
                                       {"vat": "B", "grams": 300}])
        with self.assertRaises(ValueError):
            redye_jobs.normalize_vats([{"vat": "A", "grams": 500},
                                       {"vat": "A", "grams": 300}])

    def test_job_definition_is_immutable(self):
        self.job()
        code = self.rejects(409, "open-redye-job", {
            "job": "J", "day": "2026-11-05", "fiber": "cotton",
            "target": [v + 1 for v in TARGET],
            "vats": [{"vat": "A", "grams": 500}, {"vat": "B", "grams": 300}],
            "illuminants": {"daylight": DAY, "store": SHOP}})
        self.assertEqual(code, "redye_job_conflict")

    def test_replayed_open_returns_same_digest(self):
        first = self.job()
        second = self.job()
        self.assertEqual(first["digest"], second["digest"])


class DosingLedger(RedyeCase):
    def test_dosing_retry_with_same_ref_does_not_deduct_twice(self):
        self.swatch("L1", L1, stock=600)
        self.job()
        first, replayed_first = self.app.dispatch(
            "record-dosing",
            {"job": "J", "day": "2026-11-05", "vat": "A", "lot_key": "L1",
             "grams": 500, "dosing_ref": "d1"}, "d1")
        replay, replayed_again = self.app.dispatch(
            "record-dosing",
            {"job": "J", "day": "2026-11-05", "vat": "A", "lot_key": "L1",
             "grams": 500, "dosing_ref": "d1"}, "d1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_again)
        self.assertEqual(replay["seq"], first["seq"])
        # The same booking ref without an idempotency key hits domain-level dedup.
        domain_replay = self.dose("J", "A", "L1", 500, "d1")
        self.assertTrue(domain_replay["deduplicated"])
        ledger = self.call("redye-ledger", {"job": "J"})
        self.assertEqual([event["seq"] for event in ledger["events"]], [1])
        remaining = self.recommend()["candidates"][0]["remaining_grams"]
        self.assertEqual(remaining, 100)

    def test_distinct_ref_rejected_once_vat_booked(self):
        self.swatch("L1", L1, stock=900)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        code = self.rejects(409, "record-dosing",
                            {"job": "J", "day": "2026-11-05", "vat": "A",
                             "lot_key": "L1", "grams": 100, "dosing_ref": "d2"})
        self.assertEqual(code, "vat_already_dosed")

    def test_dosing_ref_cannot_describe_another_event(self):
        self.swatch("L1", L1)
        self.job()
        self.dose("J", "A", "L1", 500, "shared")
        code = self.rejects(409, "record-dosing",
                            {"job": "J", "day": "2026-11-05", "vat": "B",
                             "lot_key": "L1", "grams": 300, "dosing_ref": "shared"})
        self.assertEqual(code, "dosing_reference_conflict")

    def test_dosing_cannot_exceed_planned_grams_or_certificate_stock(self):
        self.swatch("L1", L1, stock=400)
        self.job()
        code = self.rejects(422, "record-dosing",
                            {"job": "J", "day": "2026-11-05", "vat": "A",
                             "lot_key": "L1", "grams": 501, "dosing_ref": "d1"})
        self.assertEqual(code, "invalid_action_input")
        self.assertEqual(
            self.rejects(409, "record-dosing",
                         {"job": "J", "day": "2026-11-05", "vat": "A",
                          "lot_key": "L1", "grams": 500, "dosing_ref": "d1"}),
            "insufficient_stock")

    def test_stock_consumption_is_shared_across_jobs(self):
        self.swatch("L1", L1, stock=800)
        self.job("J1")
        self.job("J2")
        self.dose("J1", "A", "L1", 500, "a1")
        self.assertEqual(
            self.rejects(409, "record-dosing",
                         {"job": "J2", "day": "2026-11-05", "vat": "A",
                          "lot_key": "L1", "grams": 400, "dosing_ref": "a2"}),
            "insufficient_stock")
        self.dose("J2", "A", "L1", 300, "a2")
        self.assertEqual(self.recommend("J2", vat="B")["candidates"][0]["remaining_grams"], 0)

    def test_concurrent_dosing_serializes_by_ledger_sequence(self):
        self.swatch("L1", L1, stock=600)
        self.job()

        def dose(pair):
            ref, grams = pair
            try:
                body, replayed = self.app.dispatch(
                    "record-dosing",
                    {"job": "J", "day": "2026-11-05", "vat": "A", "lot_key": "L1",
                     "grams": grams, "dosing_ref": ref}, ref)
                return ("ok", replayed)
            except ServiceError as error:
                return ("conflict", error.code)

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(dose, [("r1", 500), ("r1", 500), ("r2", 500)]))
        # One genuine write, one transport-level replay, one domain conflict (409).
        tags = sorted(tag for tag, _ in outcomes)
        self.assertEqual(tags, ["conflict", "ok", "ok"])
        self.assertEqual(sorted(replayed for tag, replayed in outcomes if tag == "ok"),
                         [False, True])
        self.assertIn({code for tag, code in outcomes if tag == "conflict"},
                      [{"insufficient_stock"}, {"vat_already_dosed"}])
        ledger = self.call("redye-ledger", {"job": "J"})
        self.assertEqual(len(ledger["events"]), 1)
        self.assertEqual(ledger["events"][0]["grams"], 500)

    def test_stock_booked_by_dosing_cannot_be_recommended_beyond_remainder(self):
        self.swatch("L1", L1, stock=600)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        row = self.recommend()["candidates"][0]
        self.assertIn("insufficient_stock", row["reasons"])
        self.assertEqual(row["remaining_grams"], 100)

    def test_retest_requires_a_dosing_and_takes_next_sequence(self):
        self.swatch("L1", L1)
        self.job()
        self.assertEqual(
            self.rejects(409, "record-retest",
                         {"job": "J", "day": "2026-11-05", "vat": "A",
                          "reflectance": L2}),
            "vat_not_dosed")
        self.dose("J", "A", "L1", 500, "d1")
        retest = self.call("record-retest", {"job": "J", "day": "2026-11-06",
                                             "vat": "A", "reflectance": L2})
        self.assertEqual(retest["seq"], 2)
        view = self.call("get-redye-job", {"job": "J"})
        self.assertEqual(view["effective_spectra"]["A"],
                         {"source": "retest", "seq": 2, "reflectance": L2})


class Recommendation(RedyeCase):
    def test_needs_peer_spectrum(self):
        self.swatch("L1", L1)
        self.job()
        self.assertEqual(self.rejects(409, "recommend-redye-lot",
                                      {"job": "J", "day": "2026-11-06", "vat": "B"}),
                         "peer_vat_not_ready")

    def test_certificate_reasons_keep_lot_out_of_feasible_set(self):
        self.swatch("L1", L1, stock=700)
        self.swatch("L2", L2, passed=False)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        report = self.recommend()
        by_lot = {row["lot_key"]: row for row in report["candidates"]}
        self.assertIn("insufficient_stock", by_lot["L1"]["reasons"])
        self.assertIn("quarantined_stock", by_lot["L2"]["reasons"])
        self.assertEqual(report["status"], "held")

    def test_tightest_color_line_maximin_chooses_lot(self):
        self.swatch("L1", L1)
        self.swatch("L2", L2)
        self.swatch("L3", L3)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        report = self.recommend()
        self.assertEqual(report["status"], "recommended")
        chosen = report["selection"]["lot_key"]
        fractions = {}
        for row in report["candidates"]:
            fractions[row["lot_key"]] = min(
                Fraction(line["margin"], line["budget"]) for line in row["lines"])
        self.assertEqual(chosen, max(fractions, key=fractions.get))
        self.assertEqual(report["selection"]["min_headroom"],
                         round(float(fractions[chosen]), 6))
        self.assertEqual(report["selection"]["tightest_line"]["passed"], True)

    def test_all_six_illuminant_lines_gate_the_handover(self):
        tight = {"weights": DAY["weights"], "max_delta": 5}
        self.swatch("L1", L1)
        self.swatch("L2", L2)
        self.job(illuminants={"daylight": tight, "store": SHOP})
        self.dose("J", "A", "L1", 500, "d1")
        report = self.recommend()
        self.assertEqual(report["status"], "held")
        for row in report["candidates"]:
            self.assertTrue(any(not line["passed"] for line in row["lines"]))

    def test_retest_spectrum_constrains_the_other_vat_selection(self):
        self.swatch("L1", L1)
        self.swatch("L2", L2)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        before = self.recommend()
        self.assertEqual(before["peer_spectrum"],
                         {"vat": "A", "source": "dosing", "seq": 1,
                          "reflectance": L1, "lot_key": "L1"})
        self.call("record-retest", {"job": "J", "day": "2026-11-06",
                                    "vat": "A", "reflectance": FAR})
        after = self.recommend(day="2026-11-07")
        self.assertEqual(after["peer_spectrum"]["source"], "retest")
        self.assertEqual(after["peer_spectrum"]["reflectance"], FAR)
        self.assertEqual(after["status"], "held")
        for row in after["candidates"]:
            cross = [line for line in row["lines"]
                     if line["pair"] == redye_jobs.PEER_PAIR]
            self.assertTrue(all(not line["passed"] for line in cross))

    def test_expired_certificate_blocks_recommendation(self):
        self.swatch("L1", L1, through="2026-11-03")
        self.job()
        self.dose("J", "A", "L1", 500, "d1", day="2026-11-03")
        report = self.recommend(day="2026-11-06")
        self.assertEqual(report["candidates"][0]["reasons"], ["certificate_expired"])
        self.assertEqual(report["status"], "held")

    def test_maximin_tie_breaks_on_lot_key_even_for_prefix_keys(self):
        # Identical spectra make every fraction tie; prefix keys must not break selection.
        self.swatch("L1", L1)
        self.swatch("L10", L1)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        report = self.recommend()
        self.assertEqual(report["status"], "recommended")
        self.assertEqual(report["selection"]["lot_key"], "L1")


class BlendedReflectance(unittest.TestCase):
    def test_weighted_mix_uses_exact_integer_arithmetic(self):
        first = {"vat": "A", "reflectance": [1000, 2000]}
        second = {"vat": "B", "reflectance": [1100, 2300]}
        mixed = redye_jobs.blended_reflectance(first, 7, second, 3)
        self.assertEqual(mixed["numerator"], [10300, 20900])
        self.assertEqual(mixed["denominator"], 10)
        self.assertEqual(mixed["reflectance"], [1030, 2090])

    def test_rounded_mix_never_breaks_exact_threshold_judgement(self):
        illuminant = {"weights": [1, 1], "max_delta": 100}
        numerator, denominator = [1050 * 3 + 1080 * 7], 10
        line = redye_jobs.evaluate_line(numerator, denominator, [1000], illuminant,
                                        redye_jobs.BLEND_PAIR)
        # Blend value 1071 vs target 1000: weighted error 71^2 held at scale 100.
        self.assertEqual(line["squared_error"], 71 ** 2 * 100)
        self.assertEqual(line["budget"], 100 ** 2 * 2 * 100)
        self.assertTrue(line["passed"])


class Handover(RedyeCase):
    def _two_vats(self):
        self.swatch("L1", L1)
        self.swatch("L2", L2)
        self.job()
        self.dose("J", "A", "L1", 500, "d1")
        selection = self.recommend()["selection"]["lot_key"]
        self.dose("J", "B", selection, 300, "d2")

    def test_handover_snapshots_basis_and_freezes_on_reissue(self):
        self._two_vats()
        first = self.call("issue-redye-handover",
                          {"job": "J", "day": "2026-11-06", "vat": "A"})
        self.assertEqual(first["status"], "issued")
        self.assertEqual(len(first["color_basis"]["own_lines"]), 2)
        self.assertEqual(len(first["color_basis"]["peer_lines"]), 6)
        self.assertIsNotNone(first["mixed_reflectance"])
        second = self.call("issue-redye-handover",
                           {"job": "J", "day": "2026-11-08", "vat": "A"})
        self.assertEqual(second["status"], "frozen")
        self.assertEqual(second["receipt"], first["receipt"])
        self.assertEqual(second["basis_digest"], first["basis_digest"])

    def test_handover_requires_dosing(self):
        self.job()
        self.assertEqual(
            self.rejects(409, "issue-redye-handover",
                         {"job": "J", "day": "2026-11-06", "vat": "A"}),
            "vat_not_dosed")

    def test_late_retest_revalidates_and_can_reject_handover(self):
        tight = {"weights": DAY["weights"], "max_delta": 200}
        self.swatch("L1", L1)
        self.swatch("L2", L2)
        self.job(illuminants={"daylight": tight, "store": SHOP})
        self.dose("J", "A", "L1", 500, "d1")
        selection = self.recommend()["selection"]["lot_key"]
        self.dose("J", "B", selection, 300, "d2")
        self.call("issue-redye-handover",
                  {"job": "J", "day": "2026-11-06", "vat": "A"})
        self.call("record-retest", {"job": "J", "day": "2026-11-07",
                                    "vat": "B", "reflectance": FAR})
        code = self.rejects(409, "issue-redye-handover",
                            {"job": "J", "day": "2026-11-08", "vat": "B"})
        self.assertEqual(code, "color_line_failed")
        self.assertEqual(
            self.rejects(404, "get-redye-handover", {"job": "J", "vat": "B"}),
            "handover_unknown")

    def test_basis_readback_returns_historical_color_evidence(self):
        self._two_vats()
        issued = self.call("issue-redye-handover",
                           {"job": "J", "day": "2026-11-06", "vat": "A"})
        readback = self.call("get-redye-handover", {"job": "J", "vat": "A"})
        self.assertEqual(readback["receipt"], issued["receipt"])
        self.assertEqual(readback["color_basis"], issued["color_basis"])
        self.assertEqual(readback["mixed_reflectance"], issued["mixed_reflectance"])
        self.assertEqual(readback["status"], "frozen")
        for line in readback["color_basis"]["peer_lines"]:
            self.assertTrue(line["passed"])

    def test_late_retest_is_used_in_second_handover_mix(self):
        self._two_vats()
        self.call("record-retest", {"job": "J", "day": "2026-11-07",
                                    "vat": "B", "reflectance": L2})
        handover = self.call("issue-redye-handover",
                             {"job": "J", "day": "2026-11-08", "vat": "B"})
        self.assertEqual(handover["reflectance"], L2)
        # Weighted mix is 5 parts of L1 and 3 parts of the measured B spectrum.
        numerator = [a * 500 + b * 300 for a, b in zip(L1, L2)]
        self.assertEqual(handover["mixed_reflectance"]["numerator"], numerator)
        self.assertEqual(handover["mixed_reflectance"]["denominator"], 800)
