"""Keyword table (Rule Language §2): event fields, built-in facts, features."""
from datetime import date, datetime

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_OUT = set(OUT4)

EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out", "event.customer.home_geo",
    "event.geo", "event.device_id", "event.rail", "event.memo", "event.counterparty.account_id",
    "event.counterparty.bank", "event.counterparty.name", "event.counterparty.first_seen",
    "event.agent_id", "event.card_id", "event.merchant.id", "event.merchant.category",
    "event.merchant.country", "event.entry_mode", "event.biller_category", "event.source",
    "event.source_country", "event.success", "event.old_device_id", "event.new_device_id",
    "event.method", "event.beneficiary.account_id", "event.beneficiary.bank",
    "event.beneficiary.name", "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

KEYS = {"account": "account_id", "customer": "customer.id", "card": "card_id",
        "device": "device_id", "payee": "counterparty.account_id"}

_FAILED = lambda e: e.get("success") is False                       # noqa: E731
_OKLOGIN = lambda e: e.get("success") is True                       # noqa: E731

# name -> (kind, types, key, window_min, include_current, filter, field)
F = {}


def _f(name, kind, types, key, win=None, inc=False, flt=None, field=None):
    F[name] = (kind, tuple(types), KEYS[key], win, inc, flt, field)


_f("f.agents_90m", "distinct", ["MFS_CASHOUT"], "account", 90, True, field="agent_id")
_f("f.bills_20m", "count", ["BILL_PAY"], "account", 20)
_f("f.card_30m", "count", ["CARD_TXN"], "card", 30)
_f("f.card_cnt_5m", "count", ["CARD_TXN"], "card", 5)
_f("f.card_count_10m", "count", ["CARD_TXN"], "card", 10)
_f("f.card_max_120m", "max", ["CARD_TXN"], "card", 120, True, field="amount")
_f("f.card_max_30m", "max", ["CARD_TXN"], "card", 30, field="amount")
_f("f.card_txn_15m", "count", ["CARD_TXN"], "card", 15)
_f("f.cash_count_60m", "count", ["MFS_CASHOUT"], "customer", 60)
_f("f.cash_max_45m", "max", ["MFS_CASHOUT"], "account", 45, field="amount")
_f("f.cashouts_10m", "count", ["MFS_CASHOUT"], "account", 10)
_f("f.cp_senders_30m", "distinct", ["TRANSFER"], "payee", 30, True, field="account_id")
_f("f.cust_amt_60m", "sum", ["TRANSFER", "LOGIN"], "customer", 60, field="amount")
_f("f.dev_big_60m", "count", ["TRANSFER", "MFS_CASHOUT"], "device", 60,
   flt=lambda e: _num(e.get("amount")) and e["amount"] >= 10000)
_f("f.dev_fail_30m", "count", ["LOGIN"], "device", 30, flt=_FAILED)
_f("f.dev_people_60m", "distinct", ["LOGIN", "TRANSFER"], "device", 60, field="customer.id")
_f("f.devices_60m", "distinct", ["LOGIN"], "customer", 60, field="device_id")
_f("f.failed_25m", "count", ["LOGIN"], "customer", 25, flt=_FAILED)
for n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{n}m", "count", ["LOGIN"], "customer", n, flt=_FAILED)
_f("f.last_memo", "latest", ["TRANSFER"], "account", field="memo")
_f("f.last_out_memo", "latest", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo")
_f("f.last_reset_method", "latest", ["PASSWORD_RESET"], "customer", field="method")
_f("f.mins_since_device_change", "since", ["DEVICE_CHANGE"], "customer")
_f("f.mins_since_fail", "since", ["LOGIN"], "customer", flt=_FAILED)
_f("f.mins_since_login", "since", ["LOGIN"], "customer", flt=_OKLOGIN)
_f("f.mins_since_out", "since", OUT4, "account")
_f("f.mins_since_reset", "since", ["PASSWORD_RESET"], "customer")
_f("f.mins_since_sim_swap", "since", ["SIM_SWAP"], "customer")
_f("f.new_device", "latest", ["DEVICE_CHANGE"], "customer", field="new_device_id")
_f("f.out_cnt_60m", "count", OUT4, "account", 60)
for n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{n}m", "count", OUT4, "account", n)
_f("f.out_new_sum_90m", "sum", ["TRANSFER"], "account", 90, field="amount",
   flt=lambda e: (e.get("counterparty") or {}).get("first_seen") is None)
_f("f.out_sum_30m_inc", "sum", OUT4, "account", 30, True, field="amount")
for n in (15, 30, 60, 90):
    _f(f"f.out_sum_{n}m", "sum", OUT4, "account", n, field="amount")
_f("f.payers_60m", "distinct", ["TRANSFER"], "payee", 60, field="account_id")
_f("f.senders_15m", "distinct", ["TRANSFER"], "payee", 15, True, field="account_id")
_f("f.senders_to_cp_60m", "distinct", ["TRANSFER"], "payee", 60, True, field="account_id")
_f("f.small_card_10m", "count", ["CARD_TXN"], "card", 10,
   flt=lambda e: _num(e.get("amount")) and e["amount"] <= 100)
_f("f.tr_max_60m", "max", ["TRANSFER"], "account", 60, field="amount")

KEYWORDS = EVENT_FIELDS | BUILTINS | set(F)


def _num(v):
    return isinstance(v, int) and not isinstance(v, bool)


def get_path(ev, path):
    cur = ev
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _t(ev):
    return datetime.fromisoformat(ev["ts"])


def _tagged(v):
    # "values of different types differ": keep the JSON type with the value
    return (type(v).__name__ if not isinstance(v, bool) else "bool", v)


def compute_feature(name, night, ev):
    kind, types, key, win, inc, flt, field = F[name]
    kv = get_path(ev, key)
    if kv is None:
        return None
    now = _t(ev)
    cands = [h["ev"] for h in night.history]
    if inc:
        cands = cands + [ev]

    def qualifies(e):
        if e["type"] not in types:
            return False
        v = get_path(e, key)
        if v is None or v != kv or type(v) is not type(kv):
            return False
        if flt is not None and not flt(e):
            return False
        return True

    if kind in ("latest", "since"):
        last = None
        for e in cands:  # history is in seq order
            if qualifies(e):
                last = e
        if last is None:
            return None
        if kind == "latest":
            return get_path(last, field)
        return int((now - _t(last)).total_seconds() // 60)

    lo = win * 60
    sel = [e for e in cands if qualifies(e) and 0 <= (now - _t(e)).total_seconds() <= lo]
    if kind == "count":
        return len(sel)
    vals = [get_path(e, field) for e in sel]
    if kind == "distinct":
        return len({_tagged(v) for v in vals if v is not None})
    nums = [v for v in vals if _num(v)]
    if kind == "sum":
        return sum(nums)
    if kind == "max":
        return max(nums) if nums else None
    raise ValueError(kind)


def compute_builtin(name, night, ev):
    t = ev["type"]
    out = t in MONEY_OUT
    if name == "account.balance":
        return night.balance.get(ev["account_id"]) if out else None
    if name == "txn.hour":
        return _t(ev).hour if out else None
    if name == "txn.geo_is_home":
        if not out or ev.get("geo") is None:
            return None
        return ev["geo"] == (ev.get("customer") or {}).get("home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return None
        avg = (ev.get("customer") or {}).get("avg_monthly_out") or 0
        return (ev["amount"] * 100) // max(1, avg)
    if t != "TRANSFER":
        return None
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        return (_t(ev).date() - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in night.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        cust = ev["customer"]["id"]
        last = None
        for h in night.history:
            e = h["ev"]
            if (e["type"] == "BENEFICIARY_ADD" and e["customer"]["id"] == cust
                    and e["beneficiary"]["account_id"] == cp.get("account_id")):
                last = e
        if last is None:
            return None
        return int((_t(ev) - _t(last)).total_seconds() // 60)
    return None


def fact_value(name, night, ev):
    if name in EVENT_FIELDS:
        return get_path(ev, name[len("event."):])
    if name in BUILTINS:
        return compute_builtin(name, night, ev)
    if name in F:
        return compute_feature(name, night, ev)
    return None
