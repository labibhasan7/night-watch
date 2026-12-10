"""Tests for every mechanic defined in the problem statement.

The rule engine is replaced by a fake that obeys a test-only field
`x_force` on the event (unknown fields are ignored by the real service),
so ledger / hold / freeze / capacity paths can be driven directly.
"""
import asyncio
import copy
import json

import httpx
import pytest

from app import main, session
from app.rules import CompileError, RuleResult


class FakeRules:
    def __init__(self, raw):
        if raw.get("x_fail"):
            raise CompileError()
        self.raw = raw

    def evaluate(self, night, ev):
        f = ev.get("x_force")
        if f == "HOLD":
            return RuleResult("HOLD", ["MULE_ACTIVITY"], ["R1"], False, {"f": 1})
        if f == "DECLINE":
            return RuleResult("DECLINE", ["ACCOUNT_TAKEOVER"], ["R2"], False, {"f": 2})
        if f == "FREEZE":
            return RuleResult("DECLINE", ["ACCOUNT_TAKEOVER"], ["R3"], True, {"f": 3})
        return RuleResult("APPROVE", ["NONE"], [], False, {})


@pytest.fixture(autouse=True)
def fake_rules(monkeypatch):
    async def fake(raw):
        return FakeRules(raw)
    monkeypatch.setattr(session, "compile_ruleset", fake)
    main.NIGHTS.clear()


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c


CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")


def ts(sec):
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"2026-12-10T{22 + h:02d}:{m:02d}:{s:02d}+06:00"


def start(sid="S-1", gap=300, cap=2, bal=10000):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": bal},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 500}],
                       "rules": {"version": "v1", "rules": []}}}


def transfer(seq, amt, sid="S-1", force=None, rail="NPSB", to="X-9", acc="A-1", cust=CUST):
    e = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(seq), "received_at": ts(seq + 1),
         "customer": copy.deepcopy(cust), "account_id": acc, "amount": amt, "rail": rail, "device_id": "D-1",
         "geo": "Dhaka", "counterparty": {"account_id": to, "bank": "B", "name": "N", "first_seen": None},
         "memo": None}
    if force:
        e["x_force"] = force
    return e


def credit(seq, amt, sid="S-1", acc="A-1"):
    return {"session_id": sid, "seq": seq, "type": "SALARY_CREDIT", "ts": ts(seq),
            "received_at": ts(seq), "customer": CUST, "account_id": acc, "amount": amt, "source": "ACME"}


def verdict(seq, ref, v, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": ts(seq),
            "received_at": ts(seq), "ref_seq": ref, "verdict": v}


def login(seq, sid="S-1"):
    return {"session_id": sid, "seq": seq, "type": "LOGIN", "ts": ts(seq), "received_at": ts(seq),
            "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": True}


async def post(c, ev):
    r = await c.post("/decide", content=json.dumps(ev) if not isinstance(ev, (bytes, str)) else ev)
    return r.status_code, r.json()


ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


# ------------------------------------------------------------------ basics
async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_start_and_nonmoney_ack(client):
    assert await post(client, start()) == (200, ACK)
    assert await post(client, login(2)) == (200, ACK)


async def test_end_to_end_ledger(client):
    await post(client, start(bal=10000))
    s, b = await post(client, transfer(2, 3000))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 7000 and b["actions"] == []
    s, b = await post(client, credit(3, 500))
    assert b == {**b, "decision": "APPROVE", "reason_codes": ["NONE"], "balance_after": 7500}
    s, b = await post(client, transfer(4, 8000))
    assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 7500
    assert b["matched_rules"] == [] and b["actions"] == []
    s, b = await post(client, transfer(5, 7500))  # exactly equal is fine
    assert b["decision"] == "APPROVE" and b["balance_after"] == 0


async def test_internal_transfer_credits_receiver(client):
    await post(client, start())
    s, b = await post(client, transfer(2, 1000, rail="INTERNAL", to="A-2"))
    assert b["balance_after"] == 9000
    s, b = await post(client, transfer(3, 1500, acc="A-2", cust=CUST2))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 0  # 500 + 1000 - 1500


# --------------------------------------------------------------- holds
async def test_hold_reserves_and_verdicts(client):
    await post(client, start(bal=10000))
    s, b = await post(client, transfer(2, 4000, force="HOLD"))
    assert b["decision"] == "HOLD" and b["balance_after"] == 6000 and b["matched_rules"] == ["R1"]
    assert await post(client, verdict(3, 2, "FRAUD")) == (200, ACK)
    s, b = await post(client, transfer(4, 1, force=None))
    assert b["balance_after"] == 9999  # released
    # repeated verdict: no effect
    await post(client, verdict(5, 2, "LEGIT"))
    s, b = await post(client, transfer(6, 1))
    assert b["balance_after"] == 9998


async def test_legit_internal_hold_credits_receiver_only_then(client):
    await post(client, start())
    s, b = await post(client, transfer(2, 1000, force="HOLD", rail="INTERNAL", to="A-2"))
    assert b["balance_after"] == 9000
    s, b = await post(client, transfer(3, 600, acc="A-2", cust=CUST2))
    assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"]  # receiver not credited yet
    await post(client, verdict(4, 2, "LEGIT"))
    s, b = await post(client, transfer(5, 600, acc="A-2", cust=CUST2))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 900
    s, b = await post(client, transfer(6, 1))
    assert b["balance_after"] == 8999  # sender stays debited


async def test_verdict_on_non_hold_or_future_has_no_effect(client):
    await post(client, start())
    await post(client, transfer(2, 1000))          # approved
    await post(client, verdict(3, 2, "FRAUD"))     # not a hold
    await post(client, verdict(4, 9, "LEGIT"))     # future
    s, b = await post(client, transfer(5, 1))
    assert b["balance_after"] == 8999


async def test_fraud_verdict_marks_payee(client):
    await post(client, start())
    await post(client, transfer(2, 100, to="X-BAD"))
    await post(client, verdict(3, 2, "FRAUD"))
    assert "X-BAD" in main.NIGHTS["S-1"].fraud_payees


async def test_hold_capacity_per_hour(client):
    await post(client, start(cap=1))
    s, b = await post(client, transfer(2, 100, force="HOLD"))
    assert b["decision"] == "HOLD"
    s, b = await post(client, transfer(3, 100, force="HOLD"))
    assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b["matched_rules"] == ["R1"] and b["balance_after"] == 9800
    # resolving does not bring capacity back
    await post(client, verdict(4, 2, "FRAUD"))
    s, b = await post(client, transfer(5, 100, force="HOLD"))
    assert b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    # next Dhaka hour: capacity again
    e = transfer(6, 100, force="HOLD"); e["ts"] = "2026-12-10T23:00:00+06:00"; e["received_at"] = e["ts"]
    s, b = await post(client, e)
    assert b["decision"] == "HOLD"


async def test_capacity_zero(client):
    await post(client, start(cap=0))
    s, b = await post(client, transfer(2, 100, force="HOLD"))
    assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]


# ------------------------------------------------------------- freeze
async def test_freeze(client):
    await post(client, start())
    s, b = await post(client, transfer(2, 100, force="DECLINE"))
    assert b["actions"] == [] and b["balance_after"] == 10000
    s, b = await post(client, transfer(3, 100, force="FREEZE"))
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    s, b = await post(client, transfer(4, 1))
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert b["matched_rules"] == [] and b["actions"] == []
    s, b = await post(client, credit(5, 50))  # money in still credited
    assert b["decision"] == "APPROVE" and b["balance_after"] == 10050


async def test_frozen_precedes_funds(client):
    await post(client, start())
    await post(client, transfer(2, 1, force="FREEZE"))
    s, b = await post(client, transfer(3, 999999))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"]


# -------------------------------------------------------- idempotency
async def test_duplicate_returns_first_answer(client):
    await post(client, start())
    first = await post(client, transfer(2, 3000))
    await post(client, transfer(3, 100))
    dup = transfer(2, 3000); dup["received_at"] = ts(50)
    assert await post(client, dup) == first


async def test_duplicate_session_start(client):
    a = await post(client, start())
    assert await post(client, start()) == a


async def test_payload_mismatch(client):
    await post(client, start())
    await post(client, transfer(2, 3000))
    assert await post(client, transfer(2, 3001)) == (409, {"error": "PAYLOAD_MISMATCH"})


async def test_duplicate_while_pending(client):
    await post(client, start(gap=400))
    t1 = asyncio.create_task(post(client, transfer(3, 100)))
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(post(client, transfer(3, 100)))
    await asyncio.sleep(0.05)
    await post(client, transfer(2, 200))
    r1, r2 = await t1, await t2
    assert r1 == r2 and r1[1]["balance_after"] == 9700


# ------------------------------------------------------- out of order
async def test_out_of_order_wave(client):
    await post(client, start(gap=1500))
    t4 = asyncio.create_task(post(client, transfer(4, 4000)))
    await asyncio.sleep(0.05)
    t3 = asyncio.create_task(post(client, transfer(3, 3000)))
    await asyncio.sleep(0.05)
    t2 = await post(client, transfer(2, 2000))
    assert t2[1]["balance_after"] == 8000
    assert (await t3)[1]["balance_after"] == 5000
    assert (await t4)[1]["balance_after"] == 1000


async def test_gap_timeout_then_stale(client):
    await post(client, start(gap=300))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    s, b = await post(client, transfer(3, 1000))  # seq 2 lost
    waited = loop.time() - t0
    assert s == 200 and b["balance_after"] == 9000
    assert 0.25 < waited < 1.0
    assert await post(client, transfer(2, 1)) == (409, {"error": "STALE_SEQ"})


async def test_two_missing_given_up_together(client):
    await post(client, start(gap=300))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    s, b = await post(client, transfer(4, 1000))  # 2 and 3 lost
    assert loop.time() - t0 < 0.6 and b["balance_after"] == 9000
    assert (await post(client, login(3)))[0] == 409


async def test_invalid_does_not_take_turn(client):
    await post(client, start(gap=1500))
    bad = transfer(2, 100); bad["amount"] = -5
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    t3 = asyncio.create_task(post(client, transfer(3, 100)))
    await asyncio.sleep(0.05)
    s, b = await post(client, transfer(2, 100))   # valid copy arrives later
    assert s == 200 and b["balance_after"] == 9900
    assert (await t3)[1]["balance_after"] == 9800


async def test_compile_fail_takes_turn(client):
    await post(client, start())
    ru = {"session_id": "S-1", "seq": 2, "type": "RULES_UPDATE", "ts": ts(2), "received_at": ts(2),
          "rules": {"x_fail": True}}
    assert await post(client, ru) == (422, {"error": "COMPILATION_FAILED"})
    s, b = await post(client, transfer(3, 100))
    assert s == 200 and b["balance_after"] == 9900


# ---------------------------------------------------- concurrency rush
async def test_rush_never_overdraws(client):
    await post(client, start(bal=10000, gap=1500))
    seqs = list(range(2, 32))
    import random
    random.Random(7).shuffle(seqs)
    tasks = [asyncio.create_task(post(client, transfer(s, 1000))) for s in seqs]
    res = {s: (await t) for s, t in zip(seqs, tasks)}
    approved = [s for s in sorted(res) if res[s][1]["decision"] == "APPROVE"]
    assert approved == list(range(2, 12))   # exactly the first ten in seq order
    assert all(res[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] for s in range(12, 32))


# ----------------------------------------------------------- isolation
async def test_sessions_isolated(client):
    await post(client, start("S-A"))
    await post(client, start("S-B", bal=50))
    s, a = await post(client, transfer(2, 3000, sid="S-A"))
    s, b = await post(client, transfer(2, 3000, sid="S-B"))
    assert a["decision"] == "APPROVE" and b["reason_codes"] == ["INSUFFICIENT_FUNDS"]


# ---------------------------------------------------------- validation
@pytest.mark.parametrize("mutate,code", [
    (lambda e: e.pop("amount"), "MISSING_FIELD"),
    (lambda e: e.__setitem__("amount", None), "MISSING_FIELD"),
    (lambda e: e.__setitem__("amount", 0), "INVALID_FIELD"),
    (lambda e: e.__setitem__("amount", 10.5), "INVALID_FIELD"),
    (lambda e: e.__setitem__("amount", "100"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("amount", True), "INVALID_FIELD"),
    (lambda e: e.__setitem__("rail", "SWIFT"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("ts", "2026-12-10 22:00:00"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("ts", "2026-12-10T22:00:00Z"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("ts", "2026-02-30T22:00:00+06:00"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("type", "WIRE"), "UNKNOWN_TYPE"),
    (lambda e: e.pop("type"), "MISSING_FIELD"),
    (lambda e: e.pop("session_id"), "MISSING_FIELD"),
    (lambda e: e.__setitem__("seq", "2"), "INVALID_FIELD"),
    (lambda e: e.__setitem__("session_id", "S-NOPE"), "UNKNOWN_SESSION"),
    (lambda e: e.__setitem__("account_id", "A-404"), "UNKNOWN_ACCOUNT"),
    (lambda e: (e.__setitem__("rail", "INTERNAL"), e["counterparty"].__setitem__("account_id", "A-404")), "UNKNOWN_ACCOUNT"),
    (lambda e: e["counterparty"].pop("first_seen"), "MISSING_FIELD"),
    (lambda e: e["customer"].pop("segment"), "MISSING_FIELD"),
    (lambda e: e["customer"].__setitem__("age_band", "70+"), "INVALID_FIELD"),
    (lambda e: e.pop("customer"), "MISSING_FIELD"),
    (lambda e: e.pop("device_id"), "MISSING_FIELD"),
])
async def test_validation(client, mutate, code):
    await post(client, start())
    e = transfer(2, 100)
    mutate(e)
    assert await post(client, e) == (400, {"error": code})
    # invalid event changed nothing; a valid seq 2 still works immediately
    s, b = await post(client, transfer(2, 100))
    assert s == 200 and b["balance_after"] == 9900


async def test_memo_optional(client):
    await post(client, start())
    e = transfer(2, 100); e.pop("memo")
    assert (await post(client, e))[0] == 200


async def test_malformed_json(client):
    assert await post(client, b"{not json") == (400, {"error": "MALFORMED_JSON"})
    assert await post(client, b"[1,2]") == (400, {"error": "MALFORMED_JSON"})
