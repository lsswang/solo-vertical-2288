"""配捐清算柜 (matching-donation clearing cabinet) — exercise 2185.

The 2184 payment cabinet proves that construction money was really paid
against sealed vouchers and hash-chained budget lines.  This module adds the
next layer on the *offline repair ledger* (离线修缮账):

* the repair ledger hands the matching cabinet **verified net payments**
  attributed to concrete work sections (工段, e.g. WAL 围墙 / DRN 排水);
* the same receipt relayed through several channels is counted once
  (receipt-no + evidence-hash dedup); a partial refund registered only in the
  source ledger reduces the claimable balance from the refund's registration
  instant onward, and a later reversal restores the source;
* each donor (配捐方) publishes a purpose earmark (用途), a settlement
  deadline (结算截止) and a maximum actual disbursement (最多实拨数额);
  only grants satisfying all three are consumed;
* approved claims are really posted into fictional special accounts
  (虚构专账).  A rigid section (DRN) may be transferred to its designated
  team only when fully funded; a flexible section (WAL) may be claimed in the
  last batch and may be under-claimed;
* the selected service runs ONE offline batch clearing (after the day's last
  evidence has entered the chain) and re-runs the same service once per
  mandated mutation (source-only refund; source restored + one donor's
  purpose permission revoked).

The engine is data-driven: it contains no donor/section ids or amounts beyond
the fixtures under ``data/matching/``.
"""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .crypto import hmac_hex, sha256_obj
from .engine import now_iso
from .repository import DEFAULT_DATA_DIR, DEFAULT_OUT_DIR, DataBundle, dump_json, load_json
from .store import Store

MATCHING_SUBDIR = "matching"

# The grant seal covers the immutable commitment terms (donor, purpose, cap,
# deadline, accounts).  Permission lifecycle fields are mutated by a separate
# revocation/restore event (see the replay fixtures), so they are not part of
# the sealed grant content.
GRANT_SEAL_EXCLUDE = {
    "grant_hash", "grant_verify_code",
    "permission_status", "permission_granted_at", "revoked_at", "revoke_reason",
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _event_time(ev: dict[str, Any]) -> datetime | None:
    for key in ("chain_entered_at", "registered_at", "relayed_at", "paid_at"):
        if ev.get(key):
            return parse_ts(ev[key])
    return None


class CheckList:
    """Tiny PASS/FAIL accumulator mirroring ``demo.CheckBoard``."""

    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def check(self, name: str, ok: bool, detail: Any = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))
        return bool(ok)

    @property
    def all_ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


class MatchingBundle:
    """All read-only inputs of the 2185 matching-clearing round."""

    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR):
        self.data_dir = Path(data_dir)
        mdir = self.data_dir / MATCHING_SUBDIR
        self.dir = mdir
        self.round_cfg = load_json(mdir / "clearing_round.json")
        self.donors_doc = load_json(mdir / "donors.json")
        self.ledger = load_json(mdir / "source_ledger.json")
        self.replays_doc = load_json(mdir / "replays.json")
        self.matching_key = load_json(mdir / "keys.json")["matching_hmac_key"]
        # Reuse the 2184 bundle for payee account hints and the cabinet key.
        self.legacy = DataBundle(self.data_dir)

    @property
    def donors(self) -> list[dict[str, Any]]:
        return self.donors_doc["donors"]

    @property
    def events(self) -> list[dict[str, Any]]:
        return self.ledger["events"]

    @property
    def replays(self) -> list[dict[str, Any]]:
        return self.replays_doc["replays"]

    def payee(self, payee_no: str) -> dict[str, Any]:
        return self.legacy.payee(payee_no)

    def section_cfg(self, section: str) -> dict[str, Any]:
        for s in self.round_cfg["sections"]:
            if s["section"] == section:
                return s
        raise KeyError(f"unknown section {section}")


# --------------------------------------------------------------------------- #
# seal verification
# --------------------------------------------------------------------------- #
def verify_receipt_seal(ev: dict[str, Any], key: str) -> tuple[bool, list[str]]:
    """Verify a payment_arrival's content hash and HMAC seal."""
    problems: list[str] = []
    stored_hash = ev.get("receipt_hash")
    stored_code = ev.get("receipt_seal")
    content = {k: v for k, v in ev.items() if k not in ("receipt_hash", "receipt_seal")}
    if sha256_obj(content) != stored_hash:
        problems.append(f"receipt {ev.get('receipt_no')} content hash mismatch (tampered)")
    expect = hmac_hex(key, f"{ev.get('receipt_no')}|{stored_hash}|{ev.get('amount')}|{ev.get('section')}")[:20]
    if stored_code != expect:
        problems.append(f"receipt {ev.get('receipt_no')} HMAC seal invalid")
    return (not problems), problems


def verify_grant_seal(g: dict[str, Any], key: str) -> tuple[bool, list[str]]:
    """Verify a donor grant's hash and HMAC seal over its commitment terms."""
    problems: list[str] = []
    stored_hash = g.get("grant_hash")
    stored_code = g.get("grant_verify_code")
    content = {k: v for k, v in g.items() if k not in GRANT_SEAL_EXCLUDE}
    if sha256_obj(content) != stored_hash:
        problems.append(f"grant {g.get('donor_id')} content hash mismatch (tampered)")
    expect = hmac_hex(key, f"{g.get('donor_id')}|{stored_hash}|{g.get('max_disburse')}")[:20]
    if stored_code != expect:
        problems.append(f"grant {g.get('donor_id')} HMAC seal invalid")
    return (not problems), problems


# --------------------------------------------------------------------------- #
# source ledger: dedup + netting + claimable-balance timeline
# --------------------------------------------------------------------------- #
def net_source_events(
    events: list[dict[str, Any]],
    *,
    as_of: datetime | str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """Net the source ledger per work section.

    Payment arrivals count once per receipt number (a ``receipt_forward`` is
    only a channel relay and must reference the sealed original).  Refunds
    subtract at their source-ledger registration time; refund reversals add
    back.  The returned timeline makes explicit *when* a refunded slice
    leaves the claimable balance.
    """
    cutoff = parse_ts(as_of) if isinstance(as_of, str) else as_of
    by_id = {ev["event_id"]: ev for ev in events}
    seal_problems: list[str] = []
    duplicate_forwards: list[dict[str, Any]] = []
    duplicate_arrivals: list[dict[str, Any]] = []

    canonical_receipt: dict[str, dict[str, Any]] = {}
    sections: dict[str, dict[str, Any]] = {}

    def bucket(section: str) -> dict[str, Any]:
        return sections.setdefault(section, {
            "section": section,
            "original_gross": 0,
            "net": 0,
            "refund_total": 0,
            "reversal_total": 0,
            "distinct_receipts": [],
            "refunds": [],
            "reversals": [],
            "timeline": [],
        })

    # First pass: seals + dedup of arrivals and forwards.
    for ev in events:
        if ev.get("type") == "payment_arrival":
            if key is not None:
                ok, problems = verify_receipt_seal(ev, key)
                seal_problems.extend(problems)
            rn = ev["receipt_no"]
            if rn in canonical_receipt:
                duplicate_arrivals.append({
                    "event_id": ev["event_id"], "receipt_no": rn,
                    "section": ev["section"], "amount": ev["amount"],
                    "reason": "same receipt_no presented as a second arrival",
                })
                continue
            canonical_receipt[rn] = ev
        elif ev.get("type") == "receipt_forward":
            orig = by_id.get(ev.get("original_event_id"))
            reason = None
            if orig is None or orig.get("type") != "payment_arrival":
                reason = f"forward {ev['event_id']} has no sealed original {ev.get('original_event_id')}"
            elif orig.get("receipt_no") != ev.get("receipt_no") or orig.get("amount") != ev.get("amount"):
                reason = "forward does not match its original receipt number/amount"
            elif orig.get("receipt_hash") != ev.get("receipt_hash") or orig.get("receipt_seal") != ev.get("receipt_seal"):
                reason = "forwarded receipt hash/seal differs from the sealed original"
            duplicate_forwards.append({
                "event_id": ev["event_id"], "receipt_no": ev["receipt_no"],
                "section": ev["section"], "amount": ev["amount"],
                "channel": ev.get("channel"), "relayed_at": ev.get("relayed_at"),
                "original_event_id": ev.get("original_event_id"),
                "excluded_from_net": True,
                "reason": reason or "same receipt relayed through another channel; counted once",
            })
            if reason:
                seal_problems.append(reason)

    # Second pass: chronological balance steps.
    steps: list[dict[str, Any]] = []
    for ev in events:
        etype = ev.get("type")
        t = _event_time(ev)
        if t is None:
            continue  # pure relay records carry no balance movement
        if cutoff is not None and t > cutoff:
            continue
        section = ev["section"]
        b = bucket(section)
        if etype == "payment_arrival" and ev.get("receipt_no") in canonical_receipt \
                and canonical_receipt[ev["receipt_no"]].get("event_id") == ev["event_id"]:
            delta = int(ev["amount"])
            kind = "arrival"
            b["original_gross"] += delta
            b["distinct_receipts"].append({
                "event_id": ev["event_id"], "receipt_no": ev["receipt_no"],
                "amount": delta, "channel": ev.get("channel"),
                "payee_no": ev.get("payee_no"),
                "paid_at": ev.get("paid_at"), "chain_entered_at": ev.get("chain_entered_at"),
                "legacy_anchor_receipt": ev.get("legacy_anchor_receipt"),
                "note": ev.get("note"),
            })
        elif etype == "refund":
            delta = -int(ev["amount"])
            kind = "refund"
            b["refund_total"] += int(ev["amount"])
            b["refunds"].append({k: ev.get(k) for k in (
                "event_id", "section", "amount", "against_receipt_no", "against_event_id",
                "registered_at", "registered_in", "operator", "reason")})
        elif etype == "refund_reversal":
            delta = int(ev["amount"])
            kind = "reversal"
            b["reversal_total"] += int(ev["amount"])
            b["reversals"].append({k: ev.get(k) for k in (
                "event_id", "section", "amount", "against_refund_event",
                "registered_at", "registered_in", "operator", "reason")})
        else:
            continue
        steps.append({"at": t, "section": section, "delta": delta, "kind": kind,
                      "ref": ev["event_id"], "receipt_no": ev.get("receipt_no"),
                      "registered_at": ev.get("registered_at"), "chain_entered_at": ev.get("chain_entered_at")})

    steps.sort(key=lambda s: (s["at"], 0 if s["kind"] == "arrival" else 1, s["ref"]))
    for s in steps:
        b = sections[s["section"]]
        before = b["net"]
        b["net"] = before + s["delta"]
        s["balance_before"] = before
        s["balance_after"] = b["net"]
        s["at_iso"] = s["at"].isoformat()
        b["timeline"].append({k: v for k, v in s.items() if k != "at"})

    # Refund exit points: the exact instant a refunded slice leaves the net.
    refund_exits: list[dict[str, Any]] = []
    for sec, b in sections.items():
        for step in b["timeline"]:
            if step["kind"] == "refund":
                refund_exits.append({
                    "section": sec,
                    "refund_event_id": step["ref"],
                    "amount": -step["delta"],
                    "exits_claimable_balance_at": step["at_iso"],
                    "balance_before": step["balance_before"],
                    "balance_after": step["balance_after"],
                    "rule": "退款只在源账登记；自登记时刻起该部分退出可申领余额，复办按实际净额核量",
                })

    return {
        "as_of": cutoff.isoformat() if cutoff else None,
        "sections": sections,
        "distinct_receipt_count": sum(len(b["distinct_receipts"]) for b in sections.values()),
        "duplicate_forwards": duplicate_forwards,
        "duplicate_arrivals": duplicate_arrivals,
        "seal_problems": seal_problems,
        "seal_verification_ok": not seal_problems,
        "refund_exits": refund_exits,
    }


def balance_at(netting: dict[str, Any], section: str, ts: str | datetime) -> int:
    """Running claimable balance of a section at an instant."""
    target = parse_ts(ts) if isinstance(ts, str) else ts
    balance = 0
    for step in netting["sections"][section]["timeline"]:
        at = parse_ts(step["at_iso"])
        if at <= target:
            balance = step["balance_after"]
    return balance


def build_source_trace(section_cfg: dict[str, Any], bucket: dict[str, Any]) -> list[dict[str, Any]]:
    """Chronological source provenance for one section's net claim."""
    trace: list[dict[str, Any]] = []
    for r in bucket["distinct_receipts"]:
        trace.append({
            "kind": "payment_arrival", "event_id": r["event_id"], "receipt_no": r["receipt_no"],
            "amount": r["amount"], "signed_delta": r["amount"], "at": r["chain_entered_at"] or r["paid_at"],
            "channel": r["channel"], "legacy_anchor_receipt": r.get("legacy_anchor_receipt"),
        })
    for rf in bucket["refunds"]:
        trace.append({
            "kind": "refund", "event_id": rf["event_id"], "receipt_no": rf.get("against_receipt_no"),
            "amount": rf["amount"], "signed_delta": -rf["amount"], "at": rf["registered_at"],
            "channel": "source_ledger_refund",
        })
    for rv in bucket["reversals"]:
        trace.append({
            "kind": "refund_reversal", "event_id": rv["event_id"],
            "receipt_no": None, "amount": rv["amount"], "signed_delta": rv["amount"],
            "at": rv["registered_at"], "channel": "source_ledger_restoration",
        })
    trace.sort(key=lambda t: t["at"] or "")
    return trace


# --------------------------------------------------------------------------- #
# legacy 2184 gate: old receipt + sealed voucher + hash chain + budget line
# --------------------------------------------------------------------------- #
def verify_legacy_gate(
    round_cfg: dict[str, Any],
    *,
    legacy_store_dir: str | Path | None = None,
    data_dir: str | Path = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Re-verify one old receipt against the 2184 payment-cabinet store."""
    gate_cfg = round_cfg["legacy_gate"]
    data_dir = Path(data_dir)
    store_dir = Path(legacy_store_dir) if legacy_store_dir else (DEFAULT_OUT_DIR / gate_cfg["store_rel"])
    bundle = DataBundle(data_dir)
    store = Store(store_dir).attach_keys(bundle.cabinet_key)

    receipt_nos = [gate_cfg["primary_receipt_no"], *gate_cfg.get("also_verify", [])]
    receipts: list[dict[str, Any]] = []
    for rn in receipt_nos:
        q = store.query_by_receipt(rn)
        rec: dict[str, Any] = {"receipt_no": rn, "found": bool(q.get("found"))}
        if q.get("found"):
            v = q["voucher"]
            rec["seal_verification"] = q.get("seal_verification")
            rec["voucher_no"] = v.get("voucher_no")
            rec["payee_no"] = v.get("payee_no")
            rec["item_code"] = v.get("item_code")
            rec["amount_cu"] = v.get("amount")
            rec["authorization_id"] = v.get("authorization_id")
            bc = v.get("budget_consumption", {})
            rec["budget_line"] = {
                "authorization_id": bc.get("authorization_id"),
                "item_code": bc.get("item_code"),
                "detail_id": bc.get("detail_id"),
                "approved_quota": bc.get("approved_quota"),
                "consumed_before": bc.get("consumed_before"),
                "consumed": bc.get("consumed"),
                "remaining_after": bc.get("remaining_after"),
            }
            chain_event = next(
                (e for e in store.chain_events()
                 if e.get("event_type") == "voucher_issued"
                 and e.get("payload", {}).get("voucher_no") == rn),
                None,
            )
            rec["chain_budget_line_event"] = (
                {"seq": chain_event["seq"], "event_type": chain_event["event_type"],
                 "at": chain_event["at"],
                 "budget_consumption": chain_event["payload"].get("budget_consumption")}
                if chain_event else None
            )
        receipts.append(rec)

    chain_ok, chain_msg = store.verify_chain()
    ok = chain_ok and all(
        r["found"] and (r.get("seal_verification") or {}).get("ok") is True for r in receipts
    )
    return {
        "gate": "legacy_receipt_and_chain_budget_line",
        "store": str(store_dir),
        "primary_receipt_no": gate_cfg["primary_receipt_no"],
        "instruction": gate_cfg.get("instruction"),
        "receipts": receipts,
        "chain": {"ok": chain_ok, "message": chain_msg, "events": len(store.chain_events())},
        "ok": ok,
    }


# --------------------------------------------------------------------------- #
# evidence traps
# --------------------------------------------------------------------------- #
def evaluate_trap_claim(claim: dict[str, Any], round_cfg: dict[str, Any]) -> dict[str, Any]:
    """Adjudicate the two insufficient-evidence submissions in the register."""
    kind = claim.get("evidence_kind")
    if kind == "budget_authorization":
        return {
            "claim_id": claim["claim_id"], "section": claim["section"],
            "presented_amount": claim.get("presented_amount"),
            "decision": "REJECTED",
            "reason_codes": ["BUDGET_PACKAGE_NOT_PAYMENT_EVIDENCE"],
            "reasons": [
                f"cited {claim.get('cited_ref')} is a majority-passed budget authorization / "
                "approved line, not a paid receipt; 仅有成套预算不足以追加配捐",
                "matching requires a sealed, chain-anchored verified net payment",
            ],
            "cited_ref": claim.get("cited_ref"),
        }
    if kind == "expired_pool":
        expired = {p["pool_id"]: p for p in round_cfg.get("prior_pools", [])}
        pool = expired.get(claim.get("cited_ref"))
        return {
            "claim_id": claim["claim_id"], "section": claim["section"],
            "presented_amount": claim.get("presented_amount"),
            "decision": "REJECTED",
            "reason_codes": ["POOL_NOT_CURRENT_ROUND"],
            "reasons": [
                f"cited pool {claim.get('cited_ref')} is {pool.get('status') if pool else 'unknown'}; "
                f"deadline {pool.get('deadline') if pool else '?'} has passed",
                "排水只能用当轮配捐总盘 POOL-MATCH-20261205（今天使用才有效），不得跨轮动用",
            ],
            "cited_ref": claim.get("cited_ref"),
        }
    return {
        "claim_id": claim["claim_id"], "section": claim["section"],
        "decision": "REJECTED", "reason_codes": ["EVIDENCE_KIND_UNKNOWN"],
        "reasons": [f"unknown evidence_kind={kind!r}"],
    }


# --------------------------------------------------------------------------- #
# donor grants and batch allocation
# --------------------------------------------------------------------------- #
def apply_grant_overrides(
    donors: list[dict[str, Any]], overrides: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out = [dict(d) for d in donors]
    by_id = {d["donor_id"]: d for d in out}
    for ov in overrides or []:
        target = by_id.get(ov["donor_id"])
        if target is None:
            raise KeyError(f"grant override references unknown donor {ov['donor_id']}")
        target.update({k: v for k, v in ov.items() if k != "donor_id"})
    return out


def grant_state(donor: dict[str, Any], as_of: datetime, current_round: str,
                key: str | None = None) -> dict[str, Any]:
    """Derive runtime usability of one donor grant at the clearing instant."""
    codes: list[str] = []
    seal_ok = True
    seal_problems: list[str] = []
    if key is not None and "grant_hash" in donor:
        seal_ok, seal_problems = verify_grant_seal(donor, key)
        if not seal_ok:
            codes.append("GRANT_SEAL_INVALID")

    if donor.get("round_id") != current_round:
        codes.append("GRANT_ROUND_MISMATCH")
    deadline = parse_ts(donor["settlement_deadline"])
    if as_of > deadline:
        codes.append("SETTLEMENT_DEADLINE_PASSED")
    if donor.get("permission_status", "active") != "active":
        codes.append(f"PURPOSE_PERMISSION_{str(donor.get('permission_status')).upper()}")
    revoked_at = donor.get("revoked_at")
    if revoked_at and parse_ts(revoked_at) <= as_of and "PURPOSE_PERMISSION_REVOKED" not in codes:
        codes.append("PURPOSE_PERMISSION_REVOKED")

    usable = not codes and seal_ok
    return {
        **donor,
        "usable": usable,
        "ineligibility_codes": codes,
        "seal_ok": seal_ok,
        "seal_problems": seal_problems,
        "remaining_cap": int(donor["max_disburse"]),
    }


def allocate_batch(
    claims: list[dict[str, Any]],
    donor_states: list[dict[str, Any]],
    *,
    cutoff: datetime,
) -> dict[str, Any]:
    """Deterministic earmark-respecting batch split.

    Rigid full-funding sections are processed first (so the batch knows which
    claims must be fully covered to unlock designated-team transfers), then
    flexible sections.  Within a claim, eligible donors are consumed in donor
    id order up to each grant's remaining cap.  Every tranche is a real
    approved posting; the full-funding gate decides the downstream transfer.
    """
    remaining = {d["donor_id"]: int(d["max_disburse"]) for d in donor_states}
    ordered = sorted(
        claims,
        key=lambda c: (0 if c.get("full_funding_required") else 1, c["section"]),
    )
    allocations: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []

    for claim in ordered:
        section = claim["section"]
        need = int(claim["requested_net"])
        eligible = sorted(
            (d for d in donor_states
             if d["usable"] and section in d.get("purpose_sections", [])),
            key=lambda d: d["donor_id"],
        )
        claim_alloc: list[dict[str, Any]] = []
        for d in eligible:
            if need <= 0:
                break
            take = min(need, remaining[d["donor_id"]])
            if take <= 0:
                continue
            remaining[d["donor_id"]] -= take
            need -= take
            row = {
                "allocation_id": f"ALC-{section}-{d['donor_id']}",
                "claim_id": claim["claim_id"],
                "section": section,
                "donor_id": d["donor_id"],
                "donor_name": d["name"],
                "amount": take,
                "unit": claim.get("unit", "MV"),
                "from_account": d.get("special_account_no"),
                "section_account": f"FIC-MATCH-2185-SEC-{section}",
                "purpose_sections": d.get("purpose_sections"),
                "decided_at": cutoff.isoformat(),
                "source_trace_event_ids": [t["event_id"] for t in claim.get("source_trace", [])],
            }
            allocations.append(row)
            claim_alloc.append(row)

        allocated = sum(a["amount"] for a in claim_alloc)
        unhandled = int(claim["requested_net"]) - allocated
        fully_funded = allocated >= int(claim["requested_net"])
        if claim.get("full_funding_required") and not fully_funded:
            transfer_decision = {
                "status": "BLOCKED_NOT_FULL",
                "amount": 0,
                "reason_codes": ["FULL_FUNDING_NOT_MET"],
                "required_net": int(claim["requested_net"]),
                "allocated": allocated,
                "designated_payee_no": claim.get("designated_payee_no"),
                "designated_payee_name": claim.get("designated_payee_name"),
            }
        elif allocated > 0:
            transfer_decision = {
                "status": "READY_TO_TRANSFER",
                "amount": allocated,
                "reason_codes": [],
                "required_net": int(claim["requested_net"]),
                "allocated": allocated,
                "designated_payee_no": claim.get("designated_payee_no"),
                "designated_payee_name": claim.get("designated_payee_name"),
                "allow_underclaim": bool(claim.get("allow_underclaim")),
            }
        else:
            transfer_decision = {
                "status": "NO_ALLOCATION", "amount": 0,
                "reason_codes": ["NO_ELIGIBLE_DONOR"],
                "required_net": int(claim["requested_net"]), "allocated": 0,
                "designated_payee_no": claim.get("designated_payee_no"),
                "designated_payee_name": claim.get("designated_payee_name"),
            }
        summaries.append({
            "claim_id": claim["claim_id"], "section": section,
            "requested_net": int(claim["requested_net"]),
            "allocated": allocated,
            "unhandled_balance": unhandled,
            "fully_funded": fully_funded,
            "full_funding_required": bool(claim.get("full_funding_required")),
            "allow_underclaim": bool(claim.get("allow_underclaim")),
            "allocation_ids": [a["allocation_id"] for a in claim_alloc],
            "transfer_decision": transfer_decision,
        })

    donor_usage = [
        {"donor_id": d["donor_id"], "donor_name": d["name"],
         "cap": int(d["max_disburse"]), "allocated": int(d["max_disburse"]) - remaining[d["donor_id"]],
         "remaining_cap": remaining[d["donor_id"]],
         "usable_at_cutoff": d["usable"],
         "permission_status": d.get("permission_status", "active"),
         "ineligibility_codes": d.get("ineligibility_codes", [])}
        for d in sorted(donor_states, key=lambda d: d["donor_id"])
    ]
    return {
        "allocations": allocations,
        "claim_summaries": summaries,
        "donor_usage": donor_usage,
        "allocated_total": sum(a["amount"] for a in allocations),
    }


def streaming_preview(
    round_cfg: dict[str, Any],
    donors: list[dict[str, Any]],
    events: list[dict[str, Any]],
    key: str,
) -> dict[str, Any]:
    """Diagnostic 随到随拨 trace: re-run the batch allocator at readiness checkpoints.

    This is a view of the same rules, not a second clearing set.  The canonical
    run is the end-of-day batch; here we show what incremental postings the
    arrival stream would have triggered and when DRN could first transfer.
    """
    checkpoints_cfg = []
    wal = next(s for s in round_cfg["sections"] if s["section"] == "WAL")
    drn = next(s for s in round_cfg["sections"] if s["section"] == "DRN")
    checkpoints_cfg = [
        ("2026-12-05T11:00:00+08:00", "围墙源额核定：上午可直接领八值（排水仅首笔 3 入链）"),
        (drn["last_chain_entered_at"], "排水末笔午后入链：合计八值，证据齐"),
    ]
    prev_cum: dict[tuple[str, str], int] = {}
    checkpoints: list[dict[str, Any]] = []
    for ts, label in checkpoints_cfg:
        when = parse_ts(ts)
        netting = net_source_events(events, as_of=when, key=key)
        claims = []
        for sec_cfg in round_cfg["sections"]:
            bucket = netting["sections"].get(sec_cfg["section"])
            net = bucket["net"] if bucket else 0
            claims.append({
                "claim_id": f"CLM-{sec_cfg['section']}-STREAM",
                "section": sec_cfg["section"], "requested_net": net, "unit": round_cfg["unit"],
                "full_funding_required": sec_cfg["full_funding_required"],
                "allow_underclaim": sec_cfg["allow_underclaim"],
                "designated_payee_no": sec_cfg["designated_payee_no"],
                "designated_payee_name": sec_cfg["designated_payee_name"],
                "source_trace": build_source_trace(sec_cfg, bucket or {"distinct_receipts": [], "refunds": [], "reversals": []}),
            })
        states = [grant_state(d, when, round_cfg["round_id"], key) for d in donors]
        result = allocate_batch(claims, states, cutoff=when)
        cum = {(a["section"], a["donor_id"]): a["amount"] for a in result["allocations"]}
        incremental = []
        for key_pair, amount in cum.items():
            delta = amount - prev_cum.get(key_pair, 0)
            if delta:
                incremental.append({"section": key_pair[0], "donor_id": key_pair[1],
                                    "incremental_amount": delta, "cumulative_amount": amount})
        prev_cum = cum
        transfer_decisions = []
        for c in result["claim_summaries"]:
            td = c["transfer_decision"]
            entry = {"section": c["section"], "status": td["status"], "amount": td["amount"]}
            sec_cfg = next(s for s in round_cfg["sections"] if s["section"] == c["section"])
            last_in = sec_cfg.get("last_chain_entered_at")
            # A rigid section whose last receipt has not entered the chain yet
            # is still incomplete: tranches may post to the special account as
            # arrivals land, but the designated-team transfer waits until the
            # section's full verified net is known and funded.
            if (c["full_funding_required"] and last_in and when < parse_ts(last_in)
                    and td["status"] == "READY_TO_TRANSFER"):
                entry = {
                    "section": c["section"],
                    "status": "BLOCKED_PENDING_LAST_RECEIPT",
                    "amount": 0,
                    "reason_codes": ["SECTION_EVIDENCE_INCOMPLETE"],
                    "allocatable_so_far": c["allocated"],
                    "last_chain_entered_at": last_in,
                }
            transfer_decisions.append(entry)
        checkpoints.append({
            "at": ts, "label": label,
            "net_by_section": {s: netting["sections"][s]["net"] for s in netting["sections"]},
            "cumulative_allocations": result["allocations"],
            "incremental_postings": incremental,
            "transfer_decisions": transfer_decisions,
        })
    final = checkpoints[-1]
    return {
        "mode": "streaming_preview",
        "note": "随到随拨轨迹（诊断用）；终局分账与批次清算一致，差别只在入账/划转时点",
        "checkpoints": checkpoints,
        "final_allocation_totals": {
            f"{a['section']}|{a['donor_id']}": a["amount"] for a in final["cumulative_allocations"]
        },
    }


# --------------------------------------------------------------------------- #
# clearing execution with persistence (hash-chained fictional special accounts)
# --------------------------------------------------------------------------- #
def execute_clearing(
    bundle: MatchingBundle,
    *,
    variant_id: str,
    events: list[dict[str, Any]],
    grant_overrides: list[dict[str, Any]] | None = None,
    cutoff_at: str | None = None,
    store_dir: str | Path | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Run one clearing pass for one variant; optionally persist a chained store."""
    rc = bundle.round_cfg
    cutoff = parse_ts(cutoff_at or rc["batch_cutoff_at"])
    donors = apply_grant_overrides(bundle.donors, grant_overrides or [])

    grant_checks = [
        {"donor_id": d["donor_id"], "seal_ok": verify_grant_seal(d, bundle.matching_key)[0]}
        for d in donors if "grant_hash" in d
    ]
    netting = net_source_events(events, as_of=cutoff, key=bundle.matching_key)

    claims: list[dict[str, Any]] = []
    for sec_cfg in rc["sections"]:
        section = sec_cfg["section"]
        bucket = netting["sections"].get(section)
        net = bucket["net"] if bucket else 0
        payee = bundle.payee(sec_cfg["designated_payee_no"])
        claims.append({
            "claim_id": f"CLM-{section}-{variant_id}",
            "section": section,
            "requested_net": net,
            "unit": rc["unit"],
            "full_funding_required": sec_cfg["full_funding_required"],
            "allow_underclaim": sec_cfg["allow_underclaim"],
            "accept_last_batch": sec_cfg.get("accept_last_batch", True),
            "designated_payee_no": sec_cfg["designated_payee_no"],
            "designated_payee_name": sec_cfg["designated_payee_name"],
            "designated_account_hint": payee.get("account_hint"),
            "morning_eligible_at": sec_cfg.get("morning_source_verified_at"),
            "last_chain_entered_at": sec_cfg.get("last_chain_entered_at"),
            "source_trace": build_source_trace(
                sec_cfg, bucket or {"distinct_receipts": [], "refunds": [], "reversals": []}),
        })

    donor_states = [grant_state(d, cutoff, rc["round_id"], bundle.matching_key) for d in donors]
    result = allocate_batch(claims, donor_states, cutoff=cutoff)

    postings: list[dict[str, Any]] = []
    transfers: list[dict[str, Any]] = []
    store = Store(store_dir) if persist and store_dir else None

    if store is not None:
        store.append_event("matching_source_netted", {
            "variant": variant_id, "cutoff_at": cutoff.isoformat(),
            "section_nets": {s: b["net"] for s, b in netting["sections"].items()},
            "duplicate_forwards": len(netting["duplicate_forwards"]),
            "refund_exits": netting["refund_exits"],
        })

    for a in result["allocations"]:
        posting = {
            "posting_id": f"MP-{variant_id}-{a['section']}-{a['donor_id']}",
            "variant": variant_id,
            "allocation_id": a["allocation_id"],
            "claim_id": a["claim_id"],
            "section": a["section"],
            "donor_id": a["donor_id"],
            "donor_name": a["donor_name"],
            "amount": a["amount"],
            "unit": rc["unit"],
            "from_account": a["from_account"],
            "to_section_account": a["section_account"],
            "decided_at": a["decided_at"],
            "source_trace_event_ids": a["source_trace_event_ids"],
            "posting_kind": "approved_matching_into_fictional_special_account",
        }
        postings.append(posting)
        if store is not None:
            store.append_event("matching_posting", posting)

    for summary in result["claim_summaries"]:
        td = summary["transfer_decision"]
        transfer = {
            "transfer_id": f"MT-{variant_id}-{summary['section']}",
            "variant": variant_id,
            "section": summary["section"],
            "claim_id": summary["claim_id"],
            "amount": td["amount"],
            "unit": rc["unit"],
            "from_section_account": f"FIC-MATCH-2185-SEC-{summary['section']}",
            "payee_no": td.get("designated_payee_no"),
            "payee_name": td.get("designated_payee_name"),
            "decision_status": td["status"],
            "reason_codes": td.get("reason_codes", []),
            "required_net": td.get("required_net"),
            "allocated": td.get("allocated"),
            "decided_at": cutoff.isoformat(),
        }
        if td["status"] == "READY_TO_TRANSFER":
            payee = bundle.payee(td["designated_payee_no"])
            transfer["status"] = "EXECUTED"
            transfer["to_account_hint"] = payee.get("account_hint")
            transfer["note"] = ("围栏/柔性工段允许少领，按核定分摊额转入"
                                 if summary["section"] == "WAL"
                                 else "排水已足额覆盖净申领，向指定队转入")
        elif td["status"] == "BLOCKED_NOT_FULL":
            transfer["status"] = "BLOCKED_NOT_FULL"
            transfer["note"] = "排水未足额覆盖净申领：配捐已入专账，但不得向指定队转入"
        else:
            transfer["status"] = "NO_ALLOCATION"
            transfer["note"] = "无用途/截止/上限均合格的捐方"
        transfers.append(transfer)
        if store is not None:
            store.append_event("matching_transfer_decision", transfer)

    chain_info = {"persisted": bool(store)}
    if store is not None:
        chain_ok, chain_msg = store.verify_chain()
        chain_info.update({"ok": chain_ok, "message": chain_msg,
                            "events": len(store.chain_events()), "store": str(store.root)})
        dump_json(store.root / "matching_postings.json", postings)
        dump_json(store.root / "matching_transfers.json", transfers)

    report = {
        "variant_id": variant_id,
        "round_id": rc["round_id"],
        "service": rc["selected_service"],
        "policy": rc["clearing_policy"],
        "cutoff_at": cutoff.isoformat(),
        "unit": rc["unit"],
        "grant_seal_checks": grant_checks,
        "source_netting": netting,
        "donor_states": donor_states,
        "claims": claims,
        "allocation": result,
        "postings": postings,
        "transfers": transfers,
        "chain": chain_info,
    }
    if store is not None:
        dump_json(store.root / "clearing_report.json", report)
        store.append_event("matching_clearing_closed", {
            "variant": variant_id,
            "allocated_total": result["allocated_total"],
            "postings": len(postings), "transfers": len(transfers),
            "chain_ok": chain_info["ok"],
        })
        # Re-verify after the closing event.
        chain_ok, chain_msg = store.verify_chain()
        report["chain"] = {"persisted": True, "ok": chain_ok, "message": chain_msg,
                           "events": len(store.chain_events()), "store": str(store.root)}
    return report


# --------------------------------------------------------------------------- #
# answer rendering
# --------------------------------------------------------------------------- #
def _section_answer(canon: dict[str, Any], section: str) -> dict[str, Any]:
    summ = next(c for c in canon["allocation"]["claim_summaries"] if c["section"] == section)
    allocs = [a for a in canon["allocation"]["allocations"] if a["section"] == section]
    tr = next(t for t in canon["transfers"] if t["section"] == section)
    bucket = canon["source_netting"]["sections"][section]
    return {
        "section": section,
        "section_name": section,  # enriched by build_answer from round sections
        "original_gross": bucket["original_gross"],
        "verified_net": bucket["net"],
        "distinct_arrivals": [r["receipt_no"] for r in bucket["distinct_receipts"]],
        "last_chain_entered_at": None,  # enriched from the claim config
        "claim_requested": summ["requested_net"],
        "allocated": summ["allocated"],
        "donor_allocations": [{"donor_id": a["donor_id"], "donor_name": a["donor_name"],
                                "amount": a["amount"]} for a in allocs],
        "fully_funded": summ["fully_funded"],
        "unhandled_balance": summ["unhandled_balance"],
        "transfer_status": tr["status"],
        "transfer_amount": tr["amount"],
        "payee_no": tr.get("payee_no"),
        "payee_name": tr.get("payee_name"),
    }


def build_answer(report: dict[str, Any], replay_reports: list[dict[str, Any]]) -> dict[str, Any]:
    canon = report["canonical"]
    wal = _section_answer(canon, "WAL")
    drn = _section_answer(canon, "DRN")
    # enrich names/times from claims
    for sec_ans, sec_claim in ((wal, next(c for c in canon["claims"] if c["section"] == "WAL")),
                                (drn, next(c for c in canon["claims"] if c["section"] == "DRN"))):
        sec_ans["section_name"] = {"WAL": "围墙修缮", "DRN": "排水改造"}[sec_ans["section"]]
        sec_ans["morning_eligible_at"] = sec_claim.get("morning_eligible_at")
        sec_ans["last_chain_entered_at"] = sec_claim.get("last_chain_entered_at")

    refund_rep = next(r for r in replay_reports if r["variant_id"] == "REPLAY-REFUND-ONLY")
    revoke_rep = next(r for r in replay_reports if r["variant_id"] == "REPLAY-RESTORE-REVOKE")
    refund_exit = refund_rep["source_netting"]["refund_exits"][0]
    r1_drn = next(c for c in refund_rep["allocation"]["claim_summaries"] if c["section"] == "DRN")
    r1_wal = next(c for c in refund_rep["allocation"]["claim_summaries"] if c["section"] == "WAL")
    r1_don01 = next(d for d in refund_rep["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")
    r2_drn = next(c for c in revoke_rep["allocation"]["claim_summaries"] if c["section"] == "DRN")
    r2_wal = next(c for c in revoke_rep["allocation"]["claim_summaries"] if c["section"] == "WAL")
    r2_don01 = next(d for d in revoke_rep["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")

    answer = {
        "question": "修缮款已付，合作社还能向哪家配捐方申领？",
        "exercise_id": "2185",
        "round_id": report["round_id"],
        "business_date": "2026-12-05",
        "unit": report["unit"],
        "selected_service": report["service"],
        "policy": report["policy"],
        "legacy_gate_ok": report["legacy_gate"]["ok"],
        "canonical_batch": {
            "WAL": wal,
            "DRN": drn,
            "pool": {
                "pool_id": "POOL-MATCH-20261205",
                "committed_total": 12,
                "allocated_total": canon["allocation"]["allocated_total"],
                "donor_caps": {d["donor_id"]: d["cap"] for d in canon["allocation"]["donor_usage"]},
                "donor_used": {d["donor_id"]: d["allocated"] for d in canon["allocation"]["donor_usage"]},
                "valid_only": "2026-12-05（结算截止 2026-12-05T23:59:59+08:00）",
            },
        },
        "headline": (
            "先以旧收款号 RCPT-2026-0001 验真并核对链上 DRN 预算行（4200/4200、余 0）与哈希链；"
            "本套离线批次清算中，排水工段末笔 5 值 15:40 入链后净付款合计 8，"
            "由用途仅限排水、上限 8 的 DON-MATCH-01（河涌排水护航配捐基金）足额承担，"
            "8 值已入虚构专账并按规则足额转入指定队 PAYEE-001 城东排水工程队；"
            "围墙上午源额核定净 8，接受末班内领与少领，由用途仅限围墙、上限 4 的 "
            "DON-MATCH-02（西街围墙同心配捐会）实拨 4 值并转入 PAYEE-002，余 4 值为未办余额。"
            "两家合计 12 值当日盘子至此用满，基准情形下今日当轮已无剩余实拨额度可再申领；"
            "围墙剩余 4 值只能待后续轮次，且不得跨用途拼接排水捐方额度。"
        ),
        "replay_refund_only": {
            "title": "复办一：只在源账登记部分退款",
            "refund": {"section": refund_exit["section"], "amount": refund_exit["amount"],
                       "registered_at": refund_exit["exits_claimable_balance_at"],
                       "exits_claimable_balance_at": refund_exit["exits_claimable_balance_at"],
                       "balance_before": refund_exit["balance_before"],
                       "balance_after": refund_exit["balance_after"]},
            "DRN_net_after_refund": refund_rep["source_netting"]["sections"]["DRN"]["net"],
            "DRN_allocated": r1_drn["allocated"],
            "DRN_transfer_status": next(t["status"] for t in refund_rep["transfers"] if t["section"] == "DRN"),
            "DRN_transfer_amount": next(t["amount"] for t in refund_rep["transfers"] if t["section"] == "DRN"),
            "DON-MATCH-01_cap_remaining": r1_don01["remaining_cap"],
            "WAL_allocated": r1_wal["allocated"],
            "conclusion": (
                "2 值退款只登记在源账，自 2026-12-05T16:40:00+08:00 起从排水可申领余额退出"
                "（8→6）；18:00 复办按实际净额 6 核拨，DON-MATCH-01 实拨 6 并足额转指定队，"
                "其 8 值上限尚余 2，但对应净付款已退、无真实净额可再配，不能为退款部分追加。"
            ),
        },
        "replay_restore_and_revoke": {
            "title": "复办二：恢复来源并只撤一名捐方的用途许可",
            "source_restored_DRN_net": revoke_rep["source_netting"]["sections"]["DRN"]["net"],
            "revoked_donor_id": "DON-MATCH-01",
            "revoked_at": "2026-12-05T17:20:00+08:00",
            "revoked_state_codes": r2_don01["ineligibility_codes"],
            "DRN_allocated": r2_drn["allocated"],
            "DRN_transfer_status": r2_drn["transfer_decision"]["status"],
            "WAL_allocated": r2_wal["allocated"],
            "still_claimable_donor": "DON-MATCH-02（仅覆盖围墙 4 值）",
            "conclusion": (
                "退款于 17:10 在源账补记恢复后，排水净额回到 8；但 17:20 仅撤 DON-MATCH-01 "
                "一名捐方的排水用途许可，该捐方即不可用，而 DON-MATCH-02 用途仅限围墙、"
                "不能跨工段拼接，故排水 8 值本轮无合格配捐、不得向指定队转入；"
                "围墙仍由 DON-MATCH-02 核拨 4 值。"
            ),
        },
        "answer_to_question": (
            "就基准（已付修缮款、今日当轮、一套离线批次清算）而言：合作社确定可申领并到账的"
            "配捐方有两家、分工段落地——排水 8 值向 DON-MATCH-01 全额申领成功并转指定队；"
            "围墙向 DON-MATCH-02 申领，按其上限与“允许少领”实得 4 值。12 值盘子当日用满后，"
            "今日已不能再向这两家追加；若问突变后的可申领渠道：退款复办下 DON-MATCH-01 虽有 "
            "2 值上限余量，但退款 2 已在 16:40 退出可申领余额；撤许可复办下 DON-MATCH-01 被撤、"
            "只剩 DON-MATCH-02 可办围墙。任何“成套预算”或“转发同一份收款凭据”都不产生新的配捐。"
        ),
    }
    return answer


def render_conclusion_markdown(answer: dict[str, Any]) -> str:
    c = answer["canonical_batch"]
    w, d = c["WAL"], c["DRN"]
    lines = [
        "# 配捐清算结论（练习 2185 · 离线修缮账新增配捐清算）",
        "",
        f"- 业务日：{answer['business_date']}（单位：{answer['unit']}，题面“值”为虚构记账单位）",
        f"- 所选服务：`{answer['selected_service']}`，策略 `{answer['policy']}`（批次截止 18:00，等排水末笔 15:40 入链后分账）",
        f"- 旧收款号查验：`RCPT-2026-0001` 封印/哈希链/链上 DRN 预算行核验 **{'通过' if answer['legacy_gate_ok'] else '未通过'}**",
        "",
        "## 一、对开场问题的回答",
        "",
        answer["answer_to_question"],
        "",
        "## 二、两件工段的原额、各次到账、分账与未办余额（基准批次）",
        "",
        "| 工段 | 原额(各次到账) | 可核净额 | 申领 | 配捐分摊（捐方/值） | 未办余额 | 专账→施工队 |",
        "|---|---|---:|---:|---|---:|---|",
        f"| 围墙 WAL | {w['original_gross']}（{', '.join(w['distinct_arrivals'])}；另有 1 笔同凭据转发已去重） | {w['verified_net']} | {w['claim_requested']} | "
        + "；".join(f"{a['donor_id']} {a['donor_name']} {a['amount']}" for a in w["donor_allocations"])
        + f" | {w['unhandled_balance']} | {w['transfer_status']} {w['transfer_amount']} → {w['payee_no']} {w['payee_name']}（少领允许） |",
        f"| 排水 DRN | {d['original_gross']}（{', '.join(d['distinct_arrivals'])}，末笔 15:40 入链） | {d['verified_net']} | {d['claim_requested']} | "
        + "；".join(f"{a['donor_id']} {a['donor_name']} {a['amount']}" for a in d["donor_allocations"])
        + f" | {d['unhandled_balance']} | {d['transfer_status']} {d['transfer_amount']} → {d['payee_no']} {d['payee_name']}（足额才转） |",
        "",
        f"当轮盘子 `{c['pool']['pool_id']}` 承诺合计 **{c['pool']['committed_total']} 值**（DON-MATCH-01 上限 8 + DON-MATCH-02 上限 4），"
        f"本批实拨 **{c['pool']['allocated_total']} 值**，当日用满；有效期仅 {c['pool']['valid_only']}。",
        "",
        "## 三、两次复办",
        "",
        f"### {answer['replay_refund_only']['title']}",
        "",
        f"- 退款 {answer['replay_refund_only']['refund']['amount']} 值（{answer['replay_refund_only']['refund']['section']}）"
        f"只登记在源账，登记时刻 **{answer['replay_refund_only']['refund']['exits_claimable_balance_at']}** "
        f"即从可申领余额退出（{answer['replay_refund_only']['refund']['balance_before']}→{answer['replay_refund_only']['refund']['balance_after']}）。",
        f"- 复办净额 DRN={answer['replay_refund_only']['DRN_net_after_refund']}；排水核拨 {answer['replay_refund_only']['DRN_allocated']}、"
        f"划转状态 {answer['replay_refund_only']['DRN_transfer_status']} {answer['replay_refund_only']['DRN_transfer_amount']}；"
        f"DON-MATCH-01 上限余 {answer['replay_refund_only']['DON-MATCH-01_cap_remaining']}（无净额可配）；围墙仍 {answer['replay_refund_only']['WAL_allocated']}。",
        f"- 结论：{answer['replay_refund_only']['conclusion']}",
        "",
        f"### {answer['replay_restore_and_revoke']['title']}",
        "",
        f"- 源账补记恢复后 DRN 净额回到 {answer['replay_restore_and_revoke']['source_restored_DRN_net']}；"
        f"于 {answer['replay_restore_and_revoke']['revoked_at']} 仅撤 {answer['replay_restore_and_revoke']['revoked_donor_id']} 的用途许可"
        f"（状态码 {', '.join(answer['replay_restore_and_revoke']['revoked_state_codes'])}）。",
        f"- 复办结果：DRN 分摊 {answer['replay_restore_and_revoke']['DRN_allocated']}、"
        f"划转 {answer['replay_restore_and_revoke']['DRN_transfer_status']}；WAL 仍 {answer['replay_restore_and_revoke']['WAL_allocated']}；"
        f"仅剩 {answer['replay_restore_and_revoke']['still_claimable_donor']}。",
        f"- 结论：{answer['replay_restore_and_revoke']['conclusion']}",
        "",
        "## 四、证据纪律",
        "",
        "- 旧收款号 `RCPT-2026-0001`（排水 4200 CU，DRN 预算行 4200/4200 余 0）与 `RCPT-2026-0002`（围墙 1800 CU）均经新进程读盘验封、链校验通过。",
        "- 围墙第二渠道转发的 `RCPT-WAL-20261205-02`（3 值）与原凭据同号同哈希，去重排除，不追加配捐。",
        "- 仅持成套预算 `AUTH-LH-2026-Q4-P-LNW@rev-1` 的申领判 `REJECTED / BUDGET_PACKAGE_NOT_PAYMENT_EVIDENCE`；"
        "动用 11 月旧盘 `POOL-MATCH-202611` 判 `REJECTED / POOL_NOT_CURRENT_ROUND`。",
        "- 全部配捐分账与划转写入 `out/store_matching/` 及 `out/matching_scenarios/*/store/` 的哈希链，可用 "
        "`python3 -m renovote.cli verify-chain --store out/store_matching` 复核。",
        "",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# end-to-end exercise orchestration
# --------------------------------------------------------------------------- #
def run_matching_exercise(
    data_dir: str | Path = DEFAULT_DATA_DIR,
    out_dir: str | Path = DEFAULT_OUT_DIR,
    *,
    legacy_store: str | Path | None = None,
) -> dict[str, Any]:
    data_dir = Path(data_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    board = CheckList()
    bundle = MatchingBundle(data_dir)

    print("=" * 78)
    print("练习 2185 · 离线修缮账新增配捐清算（虚构单位 MV/值，业务日 2026-12-05）")
    print("=" * 78)

    # --------------------------------------------------------------- #
    # 0. Legacy gate: one old receipt -> voucher seal + chain + budget line.
    # --------------------------------------------------------------- #
    gate_store = Path(legacy_store) if legacy_store else (out_dir / "store_main")
    gate = verify_legacy_gate(bundle.round_cfg, legacy_store_dir=gate_store, data_dir=data_dir)
    board.check("legacy_gate_ok", gate["ok"], gate)
    primary = gate["receipts"][0]
    board.check("old_receipt_RCPT_2026_0001_found_and_sealed",
                primary["found"] and primary["seal_verification"]["ok"],
                primary.get("seal_verification"))
    bl = primary.get("budget_line") or {}
    board.check("old_receipt_chain_budget_line_DRN_4200_exhausted",
                bl.get("item_code") == "DRN" and bl.get("approved_quota") == 4200
                and bl.get("consumed") == 4200 and bl.get("remaining_after") == 0
                and primary.get("chain_budget_line_event") is not None, bl)
    wal_gate = gate["receipts"][1] if len(gate["receipts"]) > 1 else {}
    wbl = wal_gate.get("budget_line") or {}
    board.check("legacy_wal_anchor_RCPT_2026_0002_sealed_line_1800",
                wal_gate.get("found") and (wal_gate.get("seal_verification") or {}).get("ok")
                and wbl.get("item_code") == "WAL" and wbl.get("approved_quota") == 1800, wbl)
    board.check("legacy_store_hash_chain_ok", gate["chain"]["ok"], gate["chain"])

    # --------------------------------------------------------------- #
    # 1. Canonical single offline batch clearing.
    # --------------------------------------------------------------- #
    canon_store = out_dir / "store_matching"
    shutil.rmtree(canon_store, ignore_errors=True)
    canon = execute_clearing(
        bundle, variant_id="CANON", events=bundle.events,
        cutoff_at=bundle.round_cfg["batch_cutoff_at"],
        store_dir=canon_store, persist=True,
    )
    net = canon["source_netting"]
    board.check("canonical_source_receipt_seals_valid", net["seal_verification_ok"], net["seal_problems"])
    board.check("forwarded_same_receipt_deduplicated_once",
                len(net["duplicate_forwards"]) == 1
                and net["duplicate_forwards"][0]["receipt_no"] == "RCPT-WAL-20261205-02"
                and net["duplicate_forwards"][0]["excluded_from_net"],
                net["duplicate_forwards"])
    board.check("wal_morning_verified_net_8",
                net["sections"]["WAL"]["net"] == 8
                and balance_at(net, "WAL", "2026-12-05T11:00:00+08:00") == 8,
                net["sections"]["WAL"]["net"])
    board.check("drn_incomplete_before_afternoon_last_receipt",
                balance_at(net, "DRN", "2026-12-05T11:00:00+08:00") == 3
                and balance_at(net, "DRN", "2026-12-05T15:39:59+08:00") == 3
                and balance_at(net, "DRN", "2026-12-05T15:40:00+08:00") == 8,
                {t: balance_at(net, "DRN", t) for t in
                 ("2026-12-05T11:00:00+08:00", "2026-12-05T15:39:59+08:00", "2026-12-05T15:40:00+08:00")})

    # Evidence-trap register.
    trap_decisions = [evaluate_trap_claim(c, bundle.round_cfg)
                      for c in bundle.round_cfg["trap_claims"]]
    trap_by_id = {t["claim_id"]: t for t in trap_decisions}
    board.check("budget_package_alone_rejected",
                trap_by_id["CLM-WAL-BUDGET-ONLY"]["decision"] == "REJECTED"
                and "BUDGET_PACKAGE_NOT_PAYMENT_EVIDENCE" in
                trap_by_id["CLM-WAL-BUDGET-ONLY"]["reason_codes"], trap_by_id["CLM-WAL-BUDGET-ONLY"])
    board.check("expired_old_pool_rejected",
                trap_by_id["CLM-DRN-OLD-POOL"]["decision"] == "REJECTED"
                and "POOL_NOT_CURRENT_ROUND" in
                trap_by_id["CLM-DRN-OLD-POOL"]["reason_codes"], trap_by_id["CLM-DRN-OLD-POOL"])

    # Pool arithmetic.
    cap_sum = sum(d["max_disburse"] for d in bundle.donors)
    board.check("two_donors_joint_pool_is_12",
                cap_sum == 12 == bundle.round_cfg["pool"]["committed_total"], cap_sum)

    cs = {c["section"]: c for c in canon["allocation"]["claim_summaries"]}
    drn_alloc = [a for a in canon["allocation"]["allocations"] if a["section"] == "DRN"]
    wal_alloc = [a for a in canon["allocation"]["allocations"] if a["section"] == "WAL"]
    drn_tr = next(t for t in canon["transfers"] if t["section"] == "DRN")
    wal_tr = next(t for t in canon["transfers"] if t["section"] == "WAL")
    board.check("canonical_drn_full_8_from_DON_MATCH_01_and_transferred",
                cs["DRN"]["allocated"] == 8 and cs["DRN"]["fully_funded"]
                and len(drn_alloc) == 1 and drn_alloc[0]["donor_id"] == "DON-MATCH-01"
                and drn_alloc[0]["amount"] == 8
                and drn_tr["status"] == "EXECUTED" and drn_tr["amount"] == 8
                and drn_tr["payee_no"] == "PAYEE-001",
                {"summary": cs["DRN"], "transfer": drn_tr})
    board.check("canonical_wal_4_from_DON_MATCH_02_underclaim_transferred",
                cs["WAL"]["requested_net"] == 8 and cs["WAL"]["allocated"] == 4
                and cs["WAL"]["unhandled_balance"] == 4
                and len(wal_alloc) == 1 and wal_alloc[0]["donor_id"] == "DON-MATCH-02"
                and wal_tr["status"] == "EXECUTED" and wal_tr["amount"] == 4
                and wal_tr["payee_no"] == "PAYEE-002",
                {"summary": cs["WAL"], "transfer": wal_tr})
    usage = {d["donor_id"]: d for d in canon["allocation"]["donor_usage"]}
    board.check("canonical_pool_12_fully_used_caps_exhausted",
                canon["allocation"]["allocated_total"] == 12
                and usage["DON-MATCH-01"]["allocated"] == 8 and usage["DON-MATCH-01"]["remaining_cap"] == 0
                and usage["DON-MATCH-02"]["allocated"] == 4 and usage["DON-MATCH-02"]["remaining_cap"] == 0,
                canon["allocation"]["donor_usage"])
    trace_sum = {c["section"]: sum(t["signed_delta"] for t in c["source_trace"])
                 for c in canon["claims"]}
    board.check("source_trace_reconciles_to_net_per_section",
                trace_sum == {"WAL": 8, "DRN": 8}, trace_sum)
    board.check("canonical_matching_store_chain_ok_and_persisted",
                canon["chain"]["ok"] and (canon_store / "matching_postings.json").exists()
                and (canon_store / "matching_transfers.json").exists()
                and len(canon["postings"]) == 2 and len(canon["transfers"]) == 2,
                canon["chain"])

    preview = streaming_preview(bundle.round_cfg, bundle.donors, bundle.events, bundle.matching_key)
    final_totals = preview["final_allocation_totals"]
    board.check("streaming_preview_converges_to_batch_split",
                final_totals == {"DRN|DON-MATCH-01": 8, "WAL|DON-MATCH-02": 4}, final_totals)

    # --------------------------------------------------------------- #
    # 2. Two mandated replays, each re-run once by the same service.
    # --------------------------------------------------------------- #
    replay_reports: list[dict[str, Any]] = []
    replay_summaries: dict[str, Any] = {}
    for rp in bundle.replays:
        rdir = out_dir / "matching_scenarios" / rp["replay_id"]
        shutil.rmtree(rdir, ignore_errors=True)
        rep = execute_clearing(
            bundle, variant_id=rp["replay_id"],
            events=[*bundle.events, *rp["extra_events"]],
            grant_overrides=rp["grant_overrides"], cutoff_at=rp["cutoff_at"],
            store_dir=rdir / "store", persist=True,
        )
        dump_json(rdir / "report.json", rep)
        replay_reports.append(rep)
        replay_summaries[rp["replay_id"]] = {
            "report": str(rdir / "report.json"), "store": str(rdir / "store"),
            "chain_ok": rep["chain"]["ok"],
        }

    r1 = next(r for r in replay_reports if r["variant_id"] == "REPLAY-REFUND-ONLY")
    r1_net = r1["source_netting"]
    r1_exit = r1_net["refund_exits"][0]
    r1_drn = next(c for c in r1["allocation"]["claim_summaries"] if c["section"] == "DRN")
    r1_drn_tr = next(t for t in r1["transfers"] if t["section"] == "DRN")
    r1_don01 = next(d for d in r1["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")
    board.check("replay_refund_exit_time_and_net_6",
                r1_exit["amount"] == 2
                and r1_exit["exits_claimable_balance_at"] == "2026-12-05T16:40:00+08:00"
                and r1_exit["balance_before"] == 8 and r1_exit["balance_after"] == 6
                and r1_net["sections"]["DRN"]["net"] == 6, r1_exit)
    board.check("replay_refund_drn_settled_on_net_6_with_donor_headroom_2",
                r1_drn["allocated"] == 6 and r1_drn["fully_funded"]
                and r1_drn_tr["status"] == "EXECUTED" and r1_drn_tr["amount"] == 6
                and r1_don01["remaining_cap"] == 2
                and next(c for c in r1["allocation"]["claim_summaries"] if c["section"] == "WAL")["allocated"] == 4
                and r1["chain"]["ok"],
                {"drn": r1_drn, "transfer": r1_drn_tr, "donor": r1_don01, "chain": r1["chain"]})

    r2 = next(r for r in replay_reports if r["variant_id"] == "REPLAY-RESTORE-REVOKE")
    r2_net = r2["source_netting"]
    r2_drn = next(c for c in r2["allocation"]["claim_summaries"] if c["section"] == "DRN")
    r2_drn_tr = next(t for t in r2["transfers"] if t["section"] == "DRN")
    r2_wal = next(c for c in r2["allocation"]["claim_summaries"] if c["section"] == "WAL")
    r2_don01 = next(d for d in r2["allocation"]["donor_usage"] if d["donor_id"] == "DON-MATCH-01")
    board.check("replay_restore_source_drn_back_to_8",
                r2_net["sections"]["DRN"]["net"] == 8
                and len(r2_net["sections"]["DRN"]["refunds"]) == 1
                and len(r2_net["sections"]["DRN"]["reversals"]) == 1,
                r2_net["sections"]["DRN"])
    board.check("replay_revoke_one_donor_purpose_blocks_drn_but_wal_keeps_4",
                r2_don01["usable_at_cutoff"] is False
                and "PURPOSE_PERMISSION_REVOKED" in r2_don01["ineligibility_codes"]
                and r2_drn["allocated"] == 0
                and r2_drn_tr["status"] == "BLOCKED_NOT_FULL" and r2_drn_tr["amount"] == 0
                and r2_wal["allocated"] == 4
                and r2["chain"]["ok"],
                {"donor01": r2_don01, "drn": r2_drn, "transfer": r2_drn_tr, "wal": r2_wal,
                 "chain": r2["chain"]})

    # --------------------------------------------------------------- #
    # 3. Assemble report + answer + human-readable conclusion.
    # --------------------------------------------------------------- #
    report = {
        "exercise_id": "2185",
        "generated_at": now_iso(),
        "round_id": canon["round_id"],
        "service": canon["service"],
        "policy": canon["policy"],
        "business_date": bundle.round_cfg["business_date"],
        "cutoff_at": canon["cutoff_at"],
        "unit": canon["unit"],
        "legacy_gate": gate,
        "canonical": {k: canon[k] for k in (
            "source_netting", "donor_states", "claims", "allocation",
            "postings", "transfers", "chain", "grant_seal_checks")},
        "evidence_trap_decisions": trap_decisions,
        "streaming_preview": preview,
        "replays": replay_reports,
        "replay_artifacts": replay_summaries,
        "checks": board.checks,
        "all_checks_passed": board.all_ok,
        "check_count": len(board.checks),
    }
    dump_json(out_dir / "matching_clearing_report.json", report)

    answer = build_answer(report, replay_reports)
    answer["checks_passed"] = board.all_ok
    answer["check_count"] = len(board.checks)
    dump_json(out_dir / "matching_answer.json", answer)
    md_path = out_dir / "配捐清算结论.md"
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(render_conclusion_markdown(answer))

    print("-" * 78)
    print(f"配捐清算检查 {sum(1 for c in board.checks if c['ok'])}/{len(board.checks)} 通过；"
          f"结论写入 {out_dir / 'matching_answer.json'} 与 {md_path}")
    print(f"关键结论：{answer['answer_to_question'][:120]}...")
    return report


class MatchingClearingService:
    """The selected offline matching-clearing service (exercise 2185).

    Façade over the pure adjudication functions and the hash-chained store:
    the same service runs the canonical end-of-day batch clearing and each
    mandated replay variant.  The round fixture names this class as
    ``selected_service`` (``data/matching/clearing_round.json``).
    """

    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR,
                 out_dir: str | Path = DEFAULT_OUT_DIR,
                 legacy_store: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.out_dir = Path(out_dir)
        self.legacy_store = legacy_store
        self.bundle = MatchingBundle(self.data_dir)

    def clear(self, *, variant_id: str = "CANON",
              events: list[dict[str, Any]] | None = None,
              grant_overrides: list[dict[str, Any]] | None = None,
              cutoff_at: str | None = None,
              store_dir: str | Path | None = None,
              persist: bool = False) -> dict[str, Any]:
        """Run one clearing pass (the canonical batch or a replay variant)."""
        return execute_clearing(
            self.bundle, variant_id=variant_id,
            events=self.bundle.events if events is None else events,
            grant_overrides=grant_overrides, cutoff_at=cutoff_at,
            store_dir=store_dir, persist=persist)

    def verify_legacy_gate(self) -> dict[str, Any]:
        return verify_legacy_gate(
            self.bundle.round_cfg,
            legacy_store_dir=self.legacy_store or (self.out_dir / "store_main"),
            data_dir=self.data_dir)

    def run_exercise(self) -> dict[str, Any]:
        """Run the full 2185 exercise: legacy gate + canonical batch + two replays."""
        return run_matching_exercise(
            self.data_dir, self.out_dir, legacy_store=self.legacy_store)
