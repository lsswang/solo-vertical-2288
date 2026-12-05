"""Acceptance tests for exercise 2185 — 离线修缮账 · 配捐清算.

Run from repository root:
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from renovote.cli import main as cli_main  # noqa: E402
from renovote.matching import (  # noqa: E402
    MatchingBundle,
    MatchingClearingService,
    allocate_batch,
    balance_at,
    build_answer,
    evaluate_trap_claim,
    execute_clearing,
    grant_state,
    net_source_events,
    parse_ts,
    run_matching_exercise,
    streaming_preview,
    verify_legacy_gate,
    verify_receipt_seal,
)
from renovote.repository import DEFAULT_DATA_DIR
from renovote.store import Store


class MatchingFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = MatchingBundle(DEFAULT_DATA_DIR)

    def test_fixture_shape_and_pool_12(self) -> None:
        rc = self.bundle.round_cfg
        self.assertEqual("MATCH-CLEAR-20261205", rc["round_id"])
        self.assertEqual("2026-12-05", rc["business_date"])
        self.assertEqual(12, rc["pool"]["committed_total"])
        self.assertEqual(2, len(self.bundle.donors))
        caps = {d["donor_id"]: d["max_disburse"] for d in self.bundle.donors}
        self.assertEqual({"DON-MATCH-01": 8, "DON-MATCH-02": 4}, caps)
        self.assertEqual(["DRN"], self.bundle.donors[0]["purpose_sections"])
        self.assertEqual(["WAL"], self.bundle.donors[1]["purpose_sections"])
        sections = {s["section"]: s for s in rc["sections"]}
        self.assertTrue(sections["WAL"]["allow_underclaim"])
        self.assertTrue(sections["WAL"]["accept_last_batch"])
        self.assertTrue(sections["DRN"]["full_funding_required"])
        self.assertEqual("2026-12-05T15:40:00+08:00",
                         sections["DRN"]["last_chain_entered_at"])
        self.assertEqual(2, len(self.bundle.replays))
        self.assertEqual(5, len(self.bundle.events))

    def test_donor_and_receipt_seals_verify(self) -> None:
        net = net_source_events(self.bundle.events,
                                as_of="2026-12-05T18:00:00+08:00",
                                key=self.bundle.matching_key)
        self.assertTrue(net["seal_verification_ok"], net["seal_problems"])
        for d in self.bundle.donors:
            state = grant_state(d, parse_ts("2026-12-05T18:00:00+08:00"),
                                self.bundle.round_cfg["round_id"], self.bundle.matching_key)
            self.assertTrue(state["seal_ok"], state["seal_problems"])
            self.assertTrue(state["usable"], state["ineligibility_codes"])


class LegacyGateTest(unittest.TestCase):
    def test_old_receipt_gate_against_2184_store(self) -> None:
        bundle = MatchingBundle(DEFAULT_DATA_DIR)
        store_main = ROOT / "out" / "store_main"
        if not (store_main / "vouchers.json").exists():
            self.skipTest("out/store_main not built; run ./run_demo.sh first")
        gate = verify_legacy_gate(bundle.round_cfg, legacy_store_dir=store_main,
                                  data_dir=DEFAULT_DATA_DIR)
        self.assertTrue(gate["ok"], gate)
        primary = gate["receipts"][0]
        self.assertEqual("RCPT-2026-0001", primary["receipt_no"])
        self.assertTrue(primary["found"])
        self.assertTrue(primary["seal_verification"]["ok"])
        bl = primary["budget_line"]
        self.assertEqual("DRN", bl["item_code"])
        self.assertEqual(4200, bl["approved_quota"])
        self.assertEqual(4200, bl["consumed"])
        self.assertEqual(0, bl["remaining_after"])
        self.assertIsNotNone(primary["chain_budget_line_event"])
        self.assertTrue(gate["chain"]["ok"], gate["chain"])
        wal = gate["receipts"][1]
        self.assertEqual("RCPT-2026-0002", wal["receipt_no"])
        self.assertTrue(wal["seal_verification"]["ok"])
        self.assertEqual("WAL", wal["budget_line"]["item_code"])
        self.assertEqual(1800, wal["budget_line"]["approved_quota"])


class SourceNettingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = MatchingBundle(DEFAULT_DATA_DIR)
        cls.net = net_source_events(cls.bundle.events,
                                    as_of="2026-12-05T18:00:00+08:00",
                                    key=cls.bundle.matching_key)

    def test_wal_gross_8_with_duplicate_forward_excluded(self) -> None:
        wal = self.net["sections"]["WAL"]
        self.assertEqual(8, wal["original_gross"])
        self.assertEqual(8, wal["net"])
        self.assertEqual(["RCPT-WAL-20261205-01", "RCPT-WAL-20261205-02"],
                         [r["receipt_no"] for r in wal["distinct_receipts"]])
        self.assertEqual(1, len(self.net["duplicate_forwards"]))
        dup = self.net["duplicate_forwards"][0]
        self.assertEqual("RCPT-WAL-20261205-02", dup["receipt_no"])
        self.assertTrue(dup["excluded_from_net"])
        self.assertIn("counted once", dup["reason"])

    def test_drn_timing_last_receipt_afternoon(self) -> None:
        self.assertEqual(8, self.net["sections"]["DRN"]["net"])
        self.assertEqual(3, balance_at(self.net, "DRN", "2026-12-05T11:00:00+08:00"))
        self.assertEqual(3, balance_at(self.net, "DRN", "2026-12-05T15:39:59+08:00"))
        self.assertEqual(8, balance_at(self.net, "DRN", "2026-12-05T15:40:00+08:00"))

    def test_partial_refund_exits_at_registration_and_reversal_restores(self) -> None:
        events = copy.deepcopy(self.bundle.events)
        events.append({
            "event_id": "T-REF-1", "type": "refund", "section": "DRN", "amount": 2,
            "against_receipt_no": "RCPT-DRN-20261205-02",
            "registered_at": "2026-12-05T16:40:00+08:00", "registered_in": "source_ledger_only",
        })
        net = net_source_events(events, as_of="2026-12-05T18:00:00+08:00",
                                key=self.bundle.matching_key)
        self.assertEqual(6, net["sections"]["DRN"]["net"])
        self.assertEqual(2, net["sections"]["DRN"]["refund_total"])
        exit_point = net["refund_exits"][0]
        self.assertEqual("2026-12-05T16:40:00+08:00", exit_point["exits_claimable_balance_at"])
        self.assertEqual(8, exit_point["balance_before"])
        self.assertEqual(6, exit_point["balance_after"])
        # Before the refund is registered the full 8 is still claimable.
        self.assertEqual(8, balance_at(net, "DRN", "2026-12-05T16:39:59+08:00"))

        events.append({
            "event_id": "T-REF-1-REV", "type": "refund_reversal", "section": "DRN",
            "amount": 2, "against_refund_event": "T-REF-1",
            "registered_at": "2026-12-05T17:10:00+08:00",
        })
        net2 = net_source_events(events, as_of="2026-12-05T18:00:00+08:00",
                                 key=self.bundle.matching_key)
        self.assertEqual(8, net2["sections"]["DRN"]["net"])
        self.assertEqual(2, net2["sections"]["DRN"]["reversal_total"])

    def test_tampered_receipt_seal_detected(self) -> None:
        events = copy.deepcopy(self.bundle.events)
        events[0]["amount"] = 999
        ok, problems = verify_receipt_seal(events[0], self.bundle.matching_key)
        self.assertFalse(ok)
        self.assertTrue(problems)
        net = net_source_events(events, as_of="2026-12-05T18:00:00+08:00",
                                key=self.bundle.matching_key)
        self.assertFalse(net["seal_verification_ok"])

    def test_forward_without_matching_original_is_flagged(self) -> None:
        events = copy.deepcopy(self.bundle.events)
        events.append({
            "event_id": "T-FWD-BAD", "type": "receipt_forward",
            "receipt_no": "RCPT-X", "section": "WAL", "amount": 1,
            "relayed_at": "2026-12-05T12:00:00+08:00",
            "chain_entered_at": "2026-12-05T12:01:00+08:00",
            "original_event_id": "DOES-NOT-EXIST",
            "receipt_hash": "x", "receipt_seal": "y",
        })
        net = net_source_events(events, as_of="2026-12-05T18:00:00+08:00",
                                key=self.bundle.matching_key)
        self.assertFalse(net["seal_verification_ok"])
        self.assertTrue(any("no sealed original" in p for p in net["seal_problems"]))


class TrapClaimTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = MatchingBundle(DEFAULT_DATA_DIR)

    def test_budget_package_alone_rejected(self) -> None:
        claim = self.bundle.round_cfg["trap_claims"][0]
        self.assertEqual("CLM-WAL-BUDGET-ONLY", claim["claim_id"])
        d = evaluate_trap_claim(claim, self.bundle.round_cfg)
        self.assertEqual("REJECTED", d["decision"])
        self.assertIn("BUDGET_PACKAGE_NOT_PAYMENT_EVIDENCE", d["reason_codes"])

    def test_expired_pool_rejected(self) -> None:
        claim = self.bundle.round_cfg["trap_claims"][1]
        d = evaluate_trap_claim(claim, self.bundle.round_cfg)
        self.assertEqual("REJECTED", d["decision"])
        self.assertIn("POOL_NOT_CURRENT_ROUND", d["reason_codes"])


class AllocationRuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = MatchingBundle(DEFAULT_DATA_DIR)
        cls.cutoff = parse_ts("2026-12-05T18:00:00+08:00")

    def _states(self, donors=None, when=None, key=None):
        when = when or self.cutoff
        return [grant_state(d, when, self.bundle.round_cfg["round_id"], key)
                for d in (donors if donors is not None else self.bundle.donors)]

    def test_canonical_batch_split_and_transfer_gates(self) -> None:
        report = execute_clearing(self.bundle, variant_id="UNIT-CANON",
                                  events=self.bundle.events, persist=False)
        summ = {c["section"]: c for c in report["allocation"]["claim_summaries"]}
        self.assertEqual(8, summ["DRN"]["allocated"])
        self.assertTrue(summ["DRN"]["fully_funded"])
        self.assertEqual("READY_TO_TRANSFER", summ["DRN"]["transfer_decision"]["status"])
        self.assertEqual(4, summ["WAL"]["allocated"])
        self.assertFalse(summ["WAL"]["fully_funded"])  # 8 claimed, 4 capped
        self.assertEqual(4, summ["WAL"]["unhandled_balance"])
        transfers = {t["section"]: t for t in report["transfers"]}
        self.assertEqual("EXECUTED", transfers["DRN"]["status"])
        self.assertEqual(8, transfers["DRN"]["amount"])
        self.assertEqual("PAYEE-001", transfers["DRN"]["payee_no"])
        self.assertEqual("EXECUTED", transfers["WAL"]["status"])
        self.assertEqual(4, transfers["WAL"]["amount"])
        self.assertEqual("PAYEE-002", transfers["WAL"]["payee_no"])
        self.assertEqual(12, report["allocation"]["allocated_total"])

    def test_purpose_earmark_cannot_be_stitched(self) -> None:
        # WAL claim cannot consume the DRN-only donor and vice versa.
        states = self._states(key=self.bundle.matching_key)
        claims = [
            {"claim_id": "C-WAL", "section": "WAL", "requested_net": 8, "unit": "MV",
             "full_funding_required": False, "allow_underclaim": True,
             "designated_payee_no": "PAYEE-002", "designated_payee_name": "WAL team",
             "source_trace": []},
        ]
        res = allocate_batch(claims, states, cutoff=self.cutoff)
        self.assertEqual(["DON-MATCH-02"], [a["donor_id"] for a in res["allocations"]])
        self.assertEqual(4, res["allocations"][0]["amount"])

    def test_deadline_and_revocation_disable_grant(self) -> None:
        late = [copy.deepcopy(self.bundle.donors[0])]
        late[0]["settlement_deadline"] = "2026-12-04T23:59:59+08:00"
        states = self._states(donors=late)
        self.assertFalse(states[0]["usable"])
        self.assertIn("SETTLEMENT_DEADLINE_PASSED", states[0]["ineligibility_codes"])

        revoked = copy.deepcopy(self.bundle.donors[0])
        revoked["permission_status"] = "revoked"
        revoked["revoked_at"] = "2026-12-05T17:20:00+08:00"
        states2 = self._states(donors=[revoked], key=self.bundle.matching_key)
        self.assertFalse(states2[0]["usable"])
        self.assertIn("PURPOSE_PERMISSION_REVOKED", states2[0]["ineligibility_codes"])
        # The seal over commitment terms still verifies after lifecycle override.
        self.assertTrue(states2[0]["seal_ok"])

    def test_rigid_claim_short_of_cap_is_blocked_not_transferred(self) -> None:
        donors = [{
            "donor_id": "D-GEN-RIGID", "name": "generic rigid donor",
            "round_id": "R-GEN", "purpose_sections": ["SEC-R"],
            "max_disburse": 5, "settlement_deadline": "2026-12-05T23:59:59+08:00",
            "permission_status": "active", "special_account_no": "FIC-GEN-1",
        }]
        states = [grant_state(d, self.cutoff, "R-GEN") for d in donors]
        claims = [{
            "claim_id": "C-R", "section": "SEC-R", "requested_net": 8, "unit": "V",
            "full_funding_required": True, "allow_underclaim": False,
            "designated_payee_no": "P-GEN", "designated_payee_name": "generic team",
            "source_trace": [],
        }]
        res = allocate_batch(claims, states, cutoff=self.cutoff)
        summary = res["claim_summaries"][0]
        self.assertEqual(5, summary["allocated"])
        self.assertEqual(3, summary["unhandled_balance"])
        self.assertEqual("BLOCKED_NOT_FULL", summary["transfer_decision"]["status"])

    def test_matching_is_generic_for_fabricated_ids(self) -> None:
        donors = [
            {"donor_id": "D-FUTURE-A", "name": "future donor A", "round_id": "R-FUTURE",
             "purpose_sections": ["SECTION-FUTURE-9"], "max_disburse": 100,
             "settlement_deadline": "2026-12-31T23:59:59+08:00",
             "permission_status": "active", "special_account_no": "FIC-FUT-A"},
        ]
        states = [grant_state(d, self.cutoff, "R-FUTURE") for d in donors]
        claims = [{
            "claim_id": "C-F", "section": "SECTION-FUTURE-9", "requested_net": 42,
            "unit": "V", "full_funding_required": False, "allow_underclaim": True,
            "designated_payee_no": "P-F", "designated_payee_name": "future team",
            "source_trace": [],
        }]
        res = allocate_batch(claims, states, cutoff=self.cutoff)
        self.assertEqual(42, res["claim_summaries"][0]["allocated"])
        self.assertEqual("D-FUTURE-A", res["allocations"][0]["donor_id"])


class ReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = MatchingBundle(DEFAULT_DATA_DIR)
        cls.reports = {}
        for rp in cls.bundle.replays:
            cls.reports[rp["replay_id"]] = execute_clearing(
                cls.bundle, variant_id=rp["replay_id"],
                events=[*cls.bundle.events, *rp["extra_events"]],
                grant_overrides=rp["grant_overrides"], cutoff_at=rp["cutoff_at"],
                persist=False)

    def test_refund_only_replay(self) -> None:
        rep = self.reports["REPLAY-REFUND-ONLY"]
        self.assertEqual(6, rep["source_netting"]["sections"]["DRN"]["net"])
        exit_point = rep["source_netting"]["refund_exits"][0]
        self.assertEqual("2026-12-05T16:40:00+08:00",
                         exit_point["exits_claimable_balance_at"])
        drn = next(c for c in rep["allocation"]["claim_summaries"] if c["section"] == "DRN")
        self.assertEqual(6, drn["allocated"])
        tr = next(t for t in rep["transfers"] if t["section"] == "DRN")
        self.assertEqual("EXECUTED", tr["status"])
        self.assertEqual(6, tr["amount"])
        don01 = next(d for d in rep["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")
        self.assertEqual(2, don01["remaining_cap"])
        wal = next(c for c in rep["allocation"]["claim_summaries"] if c["section"] == "WAL")
        self.assertEqual(4, wal["allocated"])

    def test_restore_and_revoke_replay(self) -> None:
        rep = self.reports["REPLAY-RESTORE-REVOKE"]
        self.assertEqual(8, rep["source_netting"]["sections"]["DRN"]["net"])
        don01 = next(d for d in rep["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")
        self.assertFalse(don01["usable_at_cutoff"])
        self.assertEqual(["PURPOSE_PERMISSION_REVOKED"], don01["ineligibility_codes"])
        drn = next(c for c in rep["allocation"]["claim_summaries"] if c["section"] == "DRN")
        self.assertEqual(0, drn["allocated"])
        tr = next(t for t in rep["transfers"] if t["section"] == "DRN")
        self.assertEqual("BLOCKED_NOT_FULL", tr["status"])
        self.assertEqual(0, tr["amount"])
        wal = next(c for c in rep["allocation"]["claim_summaries"] if c["section"] == "WAL")
        self.assertEqual(4, wal["allocated"])
        # DON-02 remains usable and is the only live claimable donor.
        don02 = next(d for d in rep["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-02")
        self.assertTrue(don02["usable_at_cutoff"])


class StreamingPreviewTest(unittest.TestCase):
    def test_checkpoints_converge(self) -> None:
        bundle = MatchingBundle(DEFAULT_DATA_DIR)
        preview = streaming_preview(bundle.round_cfg, bundle.donors, bundle.events,
                                   bundle.matching_key)
        self.assertEqual(2, len(preview["checkpoints"]))
        first = preview["checkpoints"][0]
        self.assertEqual(8, first["net_by_section"]["WAL"])
        self.assertEqual(3, first["net_by_section"]["DRN"])
        # At 11:00 DRN has only its first 3-value arrival and the last receipt
        # is still pending: tranches accrue, but the rigid transfer is gated.
        drn_decision = next(d for d in first["transfer_decisions"] if d["section"] == "DRN")
        self.assertEqual("BLOCKED_PENDING_LAST_RECEIPT", drn_decision["status"])
        final = preview["checkpoints"][-1]
        self.assertEqual({"DRN|DON-MATCH-01": 8, "WAL|DON-MATCH-02": 4},
                         preview["final_allocation_totals"])
        # The afternoon checkpoint unlocks the DRN transfer.
        drn_final = next(d for d in final["transfer_decisions"] if d["section"] == "DRN")
        self.assertEqual("READY_TO_TRANSFER", drn_final["status"])


class EndToEndArtifactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="renovote_match_e2e_"))
        cls.legacy_store = ROOT / "out" / "store_main"
        if not (cls.legacy_store / "vouchers.json").exists():
            cls.legacy_store = None
        cls.report = run_matching_exercise(
            DEFAULT_DATA_DIR, cls.tmp, legacy_store=cls.legacy_store)
        cls.answer = json.loads((cls.tmp / "matching_answer.json").read_text("utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_all_checks_pass_and_artifacts_written(self) -> None:
        self.assertTrue(self.report["all_checks_passed"],
                        [c for c in self.report["checks"] if not c["ok"]])
        self.assertGreaterEqual(self.report["check_count"], 20)
        expected = [
            self.tmp / "matching_clearing_report.json",
            self.tmp / "matching_answer.json",
            self.tmp / "配捐清算结论.md",
            self.tmp / "store_matching" / "matching_postings.json",
            self.tmp / "store_matching" / "matching_transfers.json",
            self.tmp / "store_matching" / "chain.jsonl",
            self.tmp / "matching_scenarios" / "REPLAY-REFUND-ONLY" / "report.json",
            self.tmp / "matching_scenarios" / "REPLAY-RESTORE-REVOKE" / "report.json",
        ]
        for path in expected:
            self.assertTrue(path.exists(), path)

    def test_persisted_store_reopens_and_chain_verifies(self) -> None:
        store = Store(self.tmp / "store_matching")
        ok, msg = store.verify_chain()
        self.assertTrue(ok, msg)
        postings = json.loads((self.tmp / "store_matching" / "matching_postings.json").read_text("utf-8"))
        transfers = json.loads((self.tmp / "store_matching" / "matching_transfers.json").read_text("utf-8"))
        self.assertEqual(12, sum(p["amount"] for p in postings))
        executed = [t for t in transfers if t["status"] == "EXECUTED"]
        self.assertEqual(12, sum(t["amount"] for t in executed))
        # New-process style query through the CLI command.
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["match-query", "--store", str(self.tmp / "store_matching")])
        self.assertEqual(0, rc)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["chain"]["ok"])
        self.assertEqual(12, payload["total_posted"])

    def test_answer_names_concrete_donors_and_refund_timing(self) -> None:
        a = self.answer
        self.assertIn("DON-MATCH-01", a["answer_to_question"])
        self.assertIn("DON-MATCH-02", a["answer_to_question"])
        drn = a["canonical_batch"]["DRN"]
        self.assertEqual(8, drn["allocated"])
        self.assertEqual("EXECUTED", drn["transfer_status"])
        self.assertEqual("PAYEE-001", drn["payee_no"])
        wal = a["canonical_batch"]["WAL"]
        self.assertEqual(4, wal["allocated"])
        self.assertEqual(4, wal["unhandled_balance"])
        self.assertEqual("2026-12-05T16:40:00+08:00",
                         a["replay_refund_only"]["refund"]["exits_claimable_balance_at"])
        self.assertEqual("DON-MATCH-01",
                         a["replay_restore_and_revoke"]["revoked_donor_id"])
        # build_answer is stable and serializable.
        again = build_answer(self.report, self.report["replays"])
        self.assertEqual(a["answer_to_question"], again["answer_to_question"])


class ServiceFacadeTest(unittest.TestCase):
    def test_named_service_runs_canonical_clear(self) -> None:
        service = MatchingClearingService(DEFAULT_DATA_DIR)
        self.assertEqual("renovote.matching.MatchingClearingService",
                         f"{MatchingClearingService.__module__}.{MatchingClearingService.__name__}")
        report = service.clear(variant_id="SERVICE-CANON")
        self.assertEqual(12, report["allocation"]["allocated_total"])
        drn = next(c for c in report["allocation"]["claim_summaries"] if c["section"] == "DRN")
        self.assertEqual(8, drn["allocated"])
        gate = service.verify_legacy_gate()
        if (ROOT / "out" / "store_main" / "vouchers.json").exists():
            self.assertTrue(gate["ok"], gate)


class CliSmokeTest(unittest.TestCase):
    def test_match_clear_cli_exit_zero(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="renovote_match_cli_"))
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["match-clear", "--data", str(DEFAULT_DATA_DIR),
                               "--out", str(tmp),
                               "--legacy-store", str(ROOT / "out" / "store_main")])
            self.assertEqual(0, rc, buf.getvalue()[-2000:])
            summary = json.loads(buf.getvalue()[buf.getvalue().index("{"):])
            self.assertTrue(summary["all_checks_passed"])
            self.assertEqual(12, summary["canonical_allocated_total"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
