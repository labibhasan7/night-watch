"""Operators (§1.4), facts (§1.5), features (§1.6/§2) and rule combination."""
import json

import httpx
import pytest

from app import main, rules
from app.rules import leaf, eval_cond


# ------------------------------------------------------------ operators
@pytest.mark.parametrize("op,fv,v,want", [
    ("eq", True, 1, False), ("eq", 1, True, False), ("eq", True, True, True),
    ("eq", "7000", 7000, False), ("eq", "Cash", "cash", False), ("eq", "a ", "a", False),
    ("neq", None, 5, False), ("neq", "x", 5, False), ("neq", 4, 5, True),
    ("gt", True, 0, False), ("gte", 5, 5, True), ("lt", "3", 5, False), ("lte", 5, 5, True),
    ("gte", 10**12, 10**11, True),
    ("in", "BD", ["BD", "IN"], True), ("in", 1, [True], False), ("in", "x", [], False),
    ("not_in", "x", [], True), ("not_in", None, ["a"], False), ("not_in", 1, ["1"], True),
    ("contains_any", "Invest BONUS now", ["bonus"], True), ("contains_any", "abc", [], False),
    ("contains_any", "abc", [""], True), ("contains_any", "", [""], True),
    ("contains_any", 123, ["1"], False), ("contains_any", "ক্যাশ আউট", ["ক্যাশ"], True),
    ("contains_any", "Café", ["CAFÉ"], True),
    ("is_missing", None, None, True), ("is_missing", 0, None, False), ("is_missing", "", None, False),
])
def test_leaf(op, fv, v, want):
    assert leaf(op, fv, v) is want


def test_groups_and_not_over_missing():
    get = {"a": 5}.get
    assert eval_cond({"all": []}, get) is True
    assert eval_cond({"any": []}, get) is False
    assert eval_cond({"not": {"fact": "zz", "op": "neq", "value": 1}}, get) is True


# ------------------------------------------------------- full scenarios
CUST = {"id": "C-1", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 3000,
        "last_active_days": 400, "avg_monthly_out": 20000, "home_geo": "Rajshahi"}
CUST_B = dict(CUST, id="C-2", segment="STUDENT")


def T(mm, ss=0):
    return f"2026-12-10T23:{mm:02d}:{ss:02d}+06:00"


def seed(text, compiled):
    rules.CACHE[rules._key(text)] = rules.normalise_rule(compiled)


def ruleset(*rs, default=("APPROVE", "NONE")):
    return {"version": "t", "default": {"decision": default[0], "reason": default[1]},
            "rules": [{"id": i, "priority": p, "enabled": en, "text": txt} for i, p, en, txt in rs]}


def start(rs, accounts=None):
    return {"session_id": "R", "seq": 1, "type": "SESSION_START", "ts": T(0), "received_at": T(0),
            "config": {"night_start": T(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 10, "gap_timeout_ms": 300,
                       "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                                {"account_id": "A-2", "customer_id": "C-2", "balance": 100000}],
                       "rules": rs}}


def base(seq, typ, mm, cust=CUST, **kw):
    e = {"session_id": "R", "seq": seq, "type": typ, "ts": T(mm), "received_at": T(mm), "customer": cust}
    e.update(kw)
    return e


def tr(seq, mm, amt, to="X-1", acc="A-1", cust=CUST, first_seen=None, memo=None, dev="D-1", geo="Dhaka"):
    return base(seq, "TRANSFER", mm, cust, account_id=acc, amount=amt, rail="NPSB", device_id=dev, geo=geo,
                counterparty={"account_id": to, "bank": "B", "name": "N", "first_seen": first_seen}, memo=memo)


def card(seq, mm, amt, card_id="K-1"):
    return base(seq, "CARD_TXN", mm, account_id="A-1", amount=amt, card_id=card_id,
                merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")


def cash(seq, mm, amt, agent):
    return base(seq, "MFS_CASHOUT", mm, account_id="A-1", amount=amt, agent_id=agent, geo="Dhaka", memo="cash")


def login(seq, mm, ok, dev="D-1", cust=CUST):
    return base(seq, "LOGIN", mm, cust, device_id=dev, geo="Dhaka", success=ok)


async def run(events):
    main.NIGHTS.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        out = []
        for e in events:
            r = await c.post("/decide", json=e)
            out.append((r.status_code, r.json()))
        return out


ALL_FACTS_TEXT = "probe-all-facts"


async def test_features_and_builtins():
    names = ["f.out_count_10m", "f.out_sum_30m_inc", "f.out_sum_30m", "f.card_30m", "f.agents_90m",
             "f.failed_logins_20m", "f.mins_since_fail", "f.mins_since_login", "f.devices_60m",
             "f.last_memo", "f.last_out_memo", "f.mins_since_out", "f.cash_max_45m", "f.tr_max_60m",
             "f.out_new_sum_90m", "f.senders_15m", "f.payers_60m", "f.dev_people_60m",
             "f.mins_since_sim_swap", "account.balance", "txn.hour", "txn.geo_is_home",
             "txn.amount_pct_of_monthly_avg", "counterparty.is_new", "counterparty.first_seen_days",
             "counterparty.confirmed_fraud", "counterparty.mins_since_beneficiary_add"]
    seed(ALL_FACTS_TEXT, {"when": {"any": [{"fact": n, "op": "is_missing", "value": None} for n in names]},
                          "then": {"decision": "APPROVE", "reason": "NONE"}, "stop": False})
    ev = [
        start(ruleset(("P", 1, True, ALL_FACTS_TEXT))),
        login(2, 0, False),
        login(3, 2, True, dev="D-2"),
        cash(4, 5, 3000, "AG-1"),
        cash(5, 6, 4000, "AG-2"),
        tr(6, 10, 1000, to="X-9", memo="rent"),
        tr(7, 11, 2000, to="X-9", acc="A-2", cust=CUST_B, dev="D-1"),
        base(8, "BENEFICIARY_ADD", 12, beneficiary={"account_id": "X-9", "bank": "B", "name": "N"}),
        tr(9, 20, 5000, to="X-9", first_seen="2026-12-01", geo="Rajshahi"),
    ]
    res = await run(ev)
    assert [r[0] for r in res] == [200] * 9
    f = res[-1][1]["facts"]
    want = {"f.out_count_10m": 1, "f.out_sum_30m": 8000, "f.out_sum_30m_inc": 13000, "f.card_30m": None,
            "f.agents_90m": 2, "f.failed_logins_20m": 1, "f.mins_since_fail": 20, "f.mins_since_login": 18,
            "f.devices_60m": 2, "f.last_memo": "rent", "f.last_out_memo": "rent", "f.mins_since_out": 10,
            "f.cash_max_45m": 4000, "f.tr_max_60m": 1000, "f.out_new_sum_90m": 1000, "f.senders_15m": 2,
            "f.payers_60m": 2, "f.dev_people_60m": 2, "f.mins_since_sim_swap": None,
            "account.balance": 92000, "txn.hour": 23, "txn.geo_is_home": True,
            "txn.amount_pct_of_monthly_avg": 25, "counterparty.is_new": False,
            "counterparty.first_seen_days": 9, "counterparty.confirmed_fraud": False,
            "counterparty.mins_since_beneficiary_add": 8}
    assert f == want
    assert res[-1][1]["balance_after"] == 87000


def _r(when, dec, reason, stop, freeze=False):
    return {"when": when, "then": {"decision": dec, "reason": reason, "freeze": freeze}, "stop": stop}


async def test_combination_stop_priority_freeze_disabled():
    big = {"fact": "event.amount", "op": "gte", "value": 10000}
    memo = {"fact": "event.memo", "op": "contains_any", "value": ["BONUS"]}
    seed("t-hold-big", _r(big, "HOLD", "MULE_ACTIVITY", False))
    seed("t-decl-memo", _r(memo, "DECLINE", "SOCIAL_ENGINEERING_SCAM", True, True))
    seed("t-approve-any", _r({"all": []}, "APPROVE", "NONE", False))
    seed("t-disabled", _r({"fact": "f.tr_max_60m", "op": "gte", "value": 1}, "DECLINE", "CARD_TESTING", True))
    rs = ruleset(("B", 20, True, "t-decl-memo"), ("A", 20, True, "t-hold-big"),
                 ("Z", 5, True, "t-approve-any"), ("D", 1, False, "t-disabled"),
                 default=("HOLD", "DORMANT_REACTIVATION"))
    res = await run([start(rs), tr(2, 1, 20000, memo="invest bonus"), tr(3, 2, 20000), tr(4, 3, 5)])
    b = res[1][1]
    # order: Z(5), A(20), B(20) ; most severe wins, reasons in order without NONE, stop after B
    assert b["matched_rules"] == ["Z", "A", "B"]
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM"]
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert "f.tr_max_60m" not in b["facts"]          # disabled rule's facts not echoed
    assert res[2][1]["reason_codes"] == ["ACCOUNT_FROZEN"]


async def test_default_when_nothing_matches():
    seed("t-never", _r({"any": []}, "DECLINE", "CARD_TESTING", True))
    res = await run([start(ruleset(("A", 1, True, "t-never"), default=("HOLD", "DORMANT_REACTIVATION"))),
                     tr(2, 1, 100)])
    b = res[1][1]
    assert (b["decision"], b["reason_codes"], b["matched_rules"]) == ("HOLD", ["DORMANT_REACTIVATION"], [])
    assert b["balance_after"] == 99900


async def test_failed_session_start_uses_default(monkeypatch):
    async def boom(raw):
        raise rules.CompileError("x")
    from app import session
    monkeypatch.setattr(session, "compile_ruleset", boom)
    res = await run([start(ruleset(("A", 1, True, "anything"), default=("HOLD", "NONE"))), tr(2, 1, 100)])
    assert res[0] == (422, {"error": "COMPILATION_FAILED"})
    assert res[1][1]["decision"] == "HOLD" and res[1][1]["matched_rules"] == []


async def test_llm_path_dedupes_and_parses(monkeypatch):
    calls = []
    out = {"rules": [{"id": "Q1", "when": {"fact": "event.amount", "op": "gt", "value": 5},
                      "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"}, "stop": False}]}

    async def fake_llm(user, timeout, model=None):
        calls.append(user)
        import asyncio as a
        await a.sleep(0.05)
        return "```json\n" + json.dumps(out) + "\n```"
    monkeypatch.setattr(rules, "_call_llm", fake_llm)
    import asyncio as a
    raw = ruleset(("Q1", 1, True, "brand new text never seen"))
    r1, r2 = await a.gather(rules.compile_ruleset(raw), rules.compile_ruleset(raw))
    assert len(calls) == 1 and r1.rules[0]["then"]["decision"] == "HOLD"


async def test_llm_failure_gives_never_matching_rule(monkeypatch):
    async def bad(user, timeout, model=None):
        return "not json"
    monkeypatch.setattr(rules, "_call_llm", bad)
    rs = await rules.compile_ruleset(ruleset(("Q", 1, True, "another unseen text")), budget_s=1.5)
    assert rs.rules[0]["when"] == {"any": []}
    assert rules._key("another unseen text") not in rules.CACHE     # retried next time


async def test_partial_compile_keeps_good_rules(monkeypatch):
    out = {"rules": [
        {"id": "G", "when": {"fact": "event.amount", "op": "gte", "value": 1},
         "then": {"decision": "DECLINE", "reason": "CARD_TESTING"}, "stop": False},
        {"id": "B", "when": {"fact": "x", "op": "nonsense_op", "value": 1},
         "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False}]}

    async def half(user, timeout, model=None):
        return json.dumps(out)
    monkeypatch.setattr(rules, "_call_llm", half)
    rs = await rules.compile_ruleset(ruleset(("G", 1, True, "good unseen"), ("B", 2, True, "bad unseen")),
                                     budget_s=1.5)
    by = {r["id"]: r for r in rs.rules}
    assert by["G"]["then"]["decision"] == "DECLINE" and by["B"]["when"] == {"any": []}


async def test_hard_timeout_on_hung_llm(monkeypatch):
    import asyncio as a
    import time as tm

    async def hang(user, timeout, model=None):
        await a.sleep(30)
    monkeypatch.setattr(rules, "_call_llm", hang)
    t0 = tm.monotonic()
    await rules.compile_ruleset(ruleset(("H", 1, True, "hang unseen")), budget_s=1.0)
    assert tm.monotonic() - t0 < 2.0


async def test_model_fallback_on_overload(monkeypatch):
    seen = []
    good = {"rules": [{"id": "M", "when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE"},
                       "stop": False}]}

    async def flaky(user, timeout, model=None):
        seen.append(model)
        if model == "gemini-flash-latest":
            raise RuntimeError("503 Service Unavailable")
        return json.dumps(good)
    monkeypatch.setattr(rules, "_call_llm", flaky)
    monkeypatch.setenv("LLM_API_KEY", "AQ.test")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    await rules.compile_ruleset(ruleset(("M", 1, True, "fallback text unseen")))
    assert seen == ["gemini-flash-latest", "gemini-2.5-flash"]
