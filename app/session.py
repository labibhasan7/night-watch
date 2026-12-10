"""One simulated night: ordering, idempotency, ledger and the decision pipeline.

All processing for a night happens on the asyncio event loop with no awaits
inside _process(), so events of one night are applied strictly one at a time
in seq order. Run the server with a single worker process.
"""
import asyncio
import json
import logging
import time

from . import rules as _rules


async def compile_ruleset(raw):
    return await _rules.compile_ruleset(raw)
from .validation import MONEY_IN, MONEY_OUT

log = logging.getLogger("nightwatch")

_TASKS = set()   # keep strong refs to background compile tasks
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def fingerprint(ev):
    d = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


class Night:
    def __init__(self, session_id, config):
        self.session_id = session_id
        self.config = config
        self.gap_s = config["gap_timeout_ms"] / 1000.0
        self.capacity = config["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: dict(a) for a in config["accounts"]}
        # available balance per account
        self.balance = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.frozen = set()
        self.ruleset = None
        self.holds = {}            # seq -> {account, amount, to, open}
        self.hold_used = {}        # "YYYY-MM-DDTHH" -> count of final HOLDs
        self.fraud_payees = set()  # counterparty.account_id confirmed fraud
        self.history = []          # processed events in seq order: dicts
        self.events = {}           # seq -> event
        self.responses = {}        # seq -> (status, body)
        self.fps = {}              # seq -> fingerprint
        self.given_up = set()
        self.next_seq = 1
        self.pending = {}          # seq -> dict(ev, fp, fut, at)
        self._timer = None
        self.last_touch = time.monotonic()

    # ------------------------------------------------------------ ordering
    async def submit(self, ev):
        self.last_touch = time.monotonic()
        s = ev["seq"]
        fp = fingerprint(ev)
        if s in self.responses:
            if self.fps[s] != fp:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.responses[s]
        if s in self.pending:
            p = self.pending[s]
            if p["fp"] != fp:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p["fut"])
        if s < self.next_seq or s in self.given_up:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        entry = {"ev": ev, "fp": fp, "fut": fut, "at": time.monotonic(),
                 "ready": asyncio.Event(), "compiled": None}
        self.pending[s] = entry
        if ev["type"] in ("SESSION_START", "RULES_UPDATE"):
            raw = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev["rules"]
            t = asyncio.create_task(self._compile_async(entry, raw))
            _TASKS.add(t)
            t.add_done_callback(_TASKS.discard)
        else:
            entry["ready"].set()
        self._pump()
        self._ensure_timer()
        return await asyncio.shield(fut)

    async def _compile_async(self, entry, raw):
        try:
            entry["compiled"] = await compile_ruleset(raw)
        except Exception as e:
            log.warning("compile failed %s seq %s: %r", self.session_id, entry["ev"]["seq"], e)
            entry["compiled"] = None
        entry["ready"].set()
        self._pump()
        self._ensure_timer()

    def _ensure_timer(self):
        if self.pending and self._timer is None:
            self._timer = asyncio.create_task(self._gap_watch())

    def _pump(self):
        while self.next_seq in self.pending and self.pending[self.next_seq]["ready"].is_set():
            p = self.pending.pop(self.next_seq)
            try:
                resp = self._process(p["ev"], p["compiled"])
            except Exception:  # never let one bug wedge the night
                log.exception("processing failed: %s seq %s", self.session_id, self.next_seq)
                resp = (500, {"error": "INTERNAL"})
            self.responses[self.next_seq] = resp
            self.fps[self.next_seq] = p["fp"]
            if not p["fut"].done():
                p["fut"].set_result(resp)
            self.next_seq += 1

    async def _gap_watch(self):
        try:
            while self.pending:
                if self.next_seq in self.pending:
                    await self.pending[self.next_seq]["ready"].wait()
                    self._pump()
                    continue
                earliest = min(p["at"] for p in self.pending.values())
                wait = earliest + self.gap_s - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                if self.pending and self.next_seq not in self.pending:
                    first = min(self.pending)
                    for missing in range(self.next_seq, first):
                        self.given_up.add(missing)
                    self.next_seq = first
                self._pump()
        finally:
            self._timer = None

    # ---------------------------------------------------------- processing
    def _process(self, ev, compiled=None):
        t = ev["type"]
        if t in ("SESSION_START", "RULES_UPDATE"):
            return self._install(compiled, ev)
        if t == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(ev, None)
            return 200, dict(ACK)
        if t in MONEY_IN or t in MONEY_OUT:
            body = self._money(ev)
            self._record(ev, body)
            return 200, body
        self._record(ev, None)
        return 200, dict(ACK)

    def _install(self, compiled, ev):
        self._record(ev, None)
        if compiled is None:   # failed: keep previous rules (none after SESSION_START)
            return 422, {"error": "COMPILATION_FAILED"}
        self.ruleset = compiled
        return 200, dict(ACK)

    def _record(self, ev, body):
        self.events[ev["seq"]] = ev
        self.history.append({"ev": ev, "resp": body})

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        if ref >= ev["seq"]:
            return  # still in the future
        h = self.holds.get(ref)
        if h and h["open"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                self.balance[h["account"]] += h["amount"]          # released
            else:
                if h["to"] is not None:                             # captured
                    self.balance[h["to"]] += h["amount"]
        ref_ev = self.events.get(ref)
        if ev["verdict"] == "FRAUD" and ref_ev and ref_ev["type"] == "TRANSFER":
            self.fraud_payees.add(ref_ev["counterparty"]["account_id"])

    def _money(self, ev):
        t, acc, amt = ev["type"], ev["account_id"], ev["amount"]
        # 1. money in
        if t in MONEY_IN:
            self.balance[acc] += amt
            return self._body("APPROVE", ["NONE"], [], [], acc, {},
                              f"{t} of {amt} credited to {acc}.")
        # 2. frozen
        if acc in self.frozen:
            return self._body("DECLINE", ["ACCOUNT_FROZEN"], [], [], acc, {},
                              f"Account {acc} is frozen; {t} of {amt} declined.")
        # 3. funds
        if self.balance[acc] < amt:
            return self._body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], acc, {},
                              f"Available balance {self.balance[acc]} is below amount {amt}.")
        # 4. rules
        if self.ruleset is not None:
            r = self.ruleset.evaluate(self, ev)
            decision, reasons, matched, freeze, facts = (
                r.decision, list(r.reason_codes), list(r.matched_rules), r.freeze, dict(r.facts))
        else:  # failed SESSION_START: no rules, every event gets the ruleset default
            d = (self.config.get("rules") or {}).get("default") or {}
            decision, reasons, matched, freeze, facts = (
                d.get("decision", "APPROVE"), [d.get("reason", "NONE")], [], False, {})
        if not reasons:
            reasons = ["NONE"]
        why = (f"Rules {', '.join(matched)} matched -> {decision} ({', '.join(reasons)})."
               if matched else f"No rule matched; default {decision}.")
        # 5. hold capacity
        hour = ev["ts"][:13]
        if decision == "HOLD":
            if self.hold_used.get(hour, 0) >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                why += " Analyst capacity for this hour is used up, so it is approved."
            else:
                self.hold_used[hour] = self.hold_used.get(hour, 0) + 1
        # 6. freeze
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)
            why += f" Account {acc} frozen."
        # 7. apply
        to = None
        if t == "TRANSFER" and ev["rail"] == "INTERNAL":
            to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.balance[acc] -= amt
            if to is not None:
                self.balance[to] += amt
        elif decision == "HOLD":
            self.balance[acc] -= amt
            self.holds[ev["seq"]] = {"account": acc, "amount": amt, "to": to, "open": True}
        return self._body(decision, reasons, matched, actions, acc, facts, why)

    def _body(self, decision, reasons, matched, actions, acc, facts, why):
        return {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": matched,
            "actions": actions,
            "balance_after": self.balance[acc],
            "facts": facts,
            "explanation": why,
        }
