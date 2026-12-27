import unittest
from pathlib import Path

from tyres import changes, constrain, make_dispatch, pick, reconcile, verify_dispatch


def fixture(name):
    return Path(__file__).with_name(name).read_bytes()


ALLOCATION = fixture("allocation.csv")
GOOD = fixture("recheck.csv")
BAD = fixture("practice.csv")
MODEL = {"compounds": {"soft": {}, "hard": {}, "inter": {}, "wet": {}}}


class GarageTests(unittest.TestCase):
    def test_incomplete_conflicting_or_duplicate_allocation(self):
        for data in (ALLOCATION.split(b"07,I1")[0].rsplit(b"07,H1", 1)[0],
                     ALLOCATION.replace(b"0000", b"0001"),
                     ALLOCATION.replace(b"0000,soft", b"0000,hard"),
                     ALLOCATION.replace(b"FL,", b"FR,"),
                     ALLOCATION.replace(b"clear", b"pending"),
                     ALLOCATION.replace(b"0001,soft,0", b"0001,soft,2")):
            with self.assertRaises(ValueError):
                reconcile(data, GOOD)

    def test_missing_duplicate_unknown_have_source_lines(self):
        r = reconcile(ALLOCATION, BAD)
        self.assertEqual(r["missing"], ["0007"])
        self.assertEqual(r["duplicates"], {"0008": [10, 22]})
        self.assertEqual(r["unknown"], {"0999": [9]})
        self.assertEqual(r["stock"]["07"]["inter"]["blocked"], 1)

    def test_swap_matched_without_missing_tags(self):
        swapped = GOOD.replace(b"0002", b"temp").replace(b"0003", b"0002").replace(b"temp", b"0003")
        r = reconcile(ALLOCATION, swapped)
        self.assertEqual(r["missing"], [])
        self.assertEqual(len(r["misplaced"]), 2)
        self.assertEqual(r["misplaced"][0]["expected"], ("07", "S1", "RR"))
        self.assertEqual(r["stock"]["07"]["soft"]["fresh"], 0)

    def test_cross_car_and_extra_slot_reading(self):
        scans = GOOD.replace(b"07,S1,FL,", b"7,S1,FL,") + b"07,H1,RR,9999\n"
        r = reconcile(ALLOCATION, scans)
        self.assertEqual(r["stock"]["07"]["soft"]["blocked"], 1)
        self.assertEqual(r["stock"]["07"]["hard"]["blocked"], 2)
        self.assertEqual(r["misplaced"][0]["found"][0], "7")

    def test_recheck_is_independent(self):
        old, new = reconcile(ALLOCATION, BAD), reconcile(ALLOCATION, GOOD)
        self.assertEqual(changes(old, new)["cleared"], [["07", "H1"], ["07", "I1"], ["07", "S1"]])
        self.assertEqual(changes(old, new)["still_blocked"], [["07", "H2"]])
        self.assertEqual(changes(new, old)["new_blocks"], changes(old, new)["cleared"])
        self.assertEqual(changes(old, new)["unknown"]["resolved"], ["0999"])
        with self.assertRaises(ValueError):
            changes(old, reconcile(ALLOCATION.replace(b"hold", b"returned"), GOOD))

    def test_hold_and_return_apply_to_entire_set(self):
        r = reconcile(ALLOCATION.replace(b"0000,soft,0,clear", b"0000,soft,0,returned"), GOOD)
        self.assertEqual(r["stock"]["07"]["hard"], {"blocked": 1, "fresh": 1, "used": 0})
        self.assertEqual(r["stock"]["07"]["soft"], {"blocked": 1, "fresh": 0, "used": 1})

    def test_stock_respects_existing_limits_and_absent_compounds(self):
        r = reconcile(ALLOCATION, GOOD)
        conf = {"compounds": {"soft": {}, "hard": {"sets": 0}, "wet": {}}}
        out = constrain(r, "07", conf)
        self.assertEqual([t["sets"] for t in out["compounds"].values()], [1, 0, 0])
        self.assertEqual(conf["compounds"]["soft"], {})
        with self.assertRaises(ValueError):
            constrain(r, "7", conf)
        with self.assertRaises(ValueError):
            constrain(r, "07", dict(conf, start="hard"))

    def test_used_start_matches_age_once(self):
        r = reconcile(ALLOCATION, GOOD)
        config = dict(MODEL, start="soft", start_age=4)
        self.assertEqual(constrain(r, "07", config)["compounds"]["soft"]["sets"], 2)
        for age in (3, True):
            with self.assertRaises(ValueError):
                constrain(r, "07", dict(config, start_age=age))

    def test_fitting_does_not_reuse_a_set(self):
        r = reconcile(ALLOCATION, GOOD)
        plan = dict(compounds=["soft", "soft"], stops=[1], ledger=[
            dict(lap=1, wear_age=4, compound="soft"), dict(lap=2, wear_age=0, compound="soft")])
        self.assertEqual([p["set"] for p in pick(r, "07", plan)], ["S2", "S1"])
        plan["ledger"][0]["wear_age"] = 0
        with self.assertRaisesRegex(ValueError, "lap 2"):
            pick(r, "07", plan)

    def test_bad_plan_and_partial_scans(self):
        r = reconcile(ALLOCATION, GOOD.splitlines()[0])
        self.assertEqual(len(r["missing"]), 20)
        with self.assertRaises(ValueError):
            constrain(r, "07", MODEL)
        with self.assertRaises(ValueError):
            pick(r, "07", dict(compounds=["soft"], stops=[], ledger=[None]))
        with self.assertRaises(ValueError):
            reconcile(ALLOCATION, GOOD.replace(b"FR", b"FF"))

    def dispatch(self):
        plan = dict(compounds=["soft", "hard"], stops=[1], ledger=[
            dict(lap=1, wear_age=0, compound="soft"), dict(lap=2, wear_age=0, compound="hard")])
        return make_dispatch(ALLOCATION, reconcile(ALLOCATION, GOOD), "07", plan)

    def test_dispatch_recheck_blocks_both_planned_sets_with_corner_evidence(self):
        receipt = self.dispatch()
        clean = verify_dispatch(ALLOCATION, reconcile(ALLOCATION, GOOD), receipt)
        self.assertTrue(clean["ready"])
        self.assertFalse(clean["scan_content_changed"])
        report = verify_dispatch(ALLOCATION, reconcile(ALLOCATION, BAD), receipt)
        self.assertFalse(report["ready"])
        self.assertTrue(report["scan_content_changed"])
        self.assertEqual([row["set"] for row in report["fitments"]], ["S1", "H1"])
        self.assertEqual(report["fitments"][0]["reasons"], ["scan_blocked"])
        self.assertIn("missing", report["fitments"][1]["scan_issues"]["RR"]["reasons"])

    def test_clean_scans_with_reassigned_barcodes_do_not_clear_old_dispatch(self):
        new_allocation = ALLOCATION.replace(b"0007,hard", b"0097,hard")
        new_scans = GOOD.replace(b"0007", b"0097")
        report = verify_dispatch(new_allocation, reconcile(new_allocation, new_scans), self.dispatch())
        self.assertTrue(report["allocation_changed"])
        self.assertFalse(report["ready"])
        self.assertEqual(report["fitments"][1]["reasons"], ["barcodes_changed"])
        self.assertFalse(report["fitments"][1]["scan_issues"])

    def test_unrelated_allocation_change_does_not_block_and_malformed_receipt_is_rejected(self):
        data = ALLOCATION.replace(b"0017,hard,0,hold", b"0017,hard,0,clear")
        current = reconcile(data, GOOD)
        receipt = self.dispatch()
        report = verify_dispatch(data, current, receipt)
        self.assertTrue(report["allocation_changed"])
        self.assertTrue(report["ready"])
        receipt["fitments"][1]["set"] = receipt["fitments"][0]["set"]
        with self.assertRaisesRegex(ValueError, "invalid dispatch fitment"):
            verify_dispatch(data, current, receipt)
