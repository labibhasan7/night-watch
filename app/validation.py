"""Request validation (Problem Statement §7, §8.4).

Every check returns an error code string or None. Each invalid test event has
exactly one problem, so the order mostly matters only for envelope vs body.
"""
import re
from datetime import datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "CARD_TXN", "BILL_PAY", "MFS_CASHOUT"}
MONEY = MONEY_IN | MONEY_OUT

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class VErr(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


def parse_ts(s):
    return datetime.fromisoformat(s)


# ---- primitive checkers: raise VErr ------------------------------------
def _req(obj, key):
    if key not in obj or obj[key] is None:
        raise VErr("MISSING_FIELD")
    return obj[key]


def _str(obj, key, enum=None, optional=False):
    if optional:
        if obj.get(key) is None:
            return None
    v = _req(obj, key)
    if not isinstance(v, str):
        raise VErr("INVALID_FIELD")
    if enum is not None and v not in enum:
        raise VErr("INVALID_FIELD")
    return v


def _int(obj, key, minimum=None):
    v = _req(obj, key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise VErr("INVALID_FIELD")
    if minimum is not None and v < minimum:
        raise VErr("INVALID_FIELD")
    return v


def _bool(obj, key):
    v = _req(obj, key)
    if not isinstance(v, bool):
        raise VErr("INVALID_FIELD")
    return v


def _ts(obj, key):
    v = _str(obj, key)
    if not TS_RE.match(v):
        raise VErr("INVALID_FIELD")
    try:
        return parse_ts(v)
    except ValueError:
        raise VErr("INVALID_FIELD")


def _obj(obj, key):
    v = _req(obj, key)
    if not isinstance(v, dict):
        raise VErr("INVALID_FIELD")
    return v


def _customer(ev):
    c = _obj(ev, "customer")
    _str(c, "id")
    _str(c, "segment", SEGMENTS)
    _str(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _money(ev):
    _customer(ev)
    _str(ev, "account_id")
    _int(ev, "amount", 1)


def _ruleset(v):
    if not isinstance(v, dict):
        raise VErr("INVALID_FIELD")


# ---- per-type body checks ----------------------------------------------
def _check_body(t, ev):
    if t == "SESSION_START":
        cfg = _obj(ev, "config")
        _ts(cfg, "night_start")
        _ts(cfg, "night_end")
        _int(cfg, "hold_capacity_per_hour", 0)
        _int(cfg, "gap_timeout_ms", 0)
        accs = _req(cfg, "accounts")
        if not isinstance(accs, list):
            raise VErr("INVALID_FIELD")
        for a in accs:
            if not isinstance(a, dict):
                raise VErr("INVALID_FIELD")
            _str(a, "account_id")
            _str(a, "customer_id")
            _int(a, "balance", 0)
        _ruleset(_req(cfg, "rules"))
    elif t == "RULES_UPDATE":
        _ruleset(_req(ev, "rules"))
    elif t == "SESSION_END":
        pass
    elif t == "ANALYST_VERDICT":
        _int(ev, "ref_seq", 1)
        _str(ev, "verdict", VERDICTS)
    elif t == "BENEFICIARY_ADD":
        _customer(ev)
        b = _obj(ev, "beneficiary")
        _str(b, "account_id"); _str(b, "bank"); _str(b, "name")
    elif t == "BILL_PAY":
        _money(ev)
        _str(ev, "biller_category")
    elif t == "CARD_TXN":
        _money(ev)
        _str(ev, "card_id")
        m = _obj(ev, "merchant")
        _str(m, "id"); _str(m, "category"); _str(m, "country")
        _str(ev, "entry_mode", ENTRY_MODES)
    elif t == "DEVICE_CHANGE":
        _customer(ev)
        _str(ev, "old_device_id"); _str(ev, "new_device_id")
    elif t == "LOGIN":
        _customer(ev)
        _str(ev, "device_id"); _str(ev, "geo"); _bool(ev, "success")
    elif t == "MFS_CASHOUT":
        _money(ev)
        _str(ev, "agent_id"); _str(ev, "geo")
        _str(ev, "memo", optional=True)
    elif t == "PASSWORD_RESET":
        _customer(ev)
        _str(ev, "device_id"); _str(ev, "method")
    elif t == "REMITTANCE_IN":
        _money(ev)
        _str(ev, "source_country")
    elif t == "SALARY_CREDIT":
        _money(ev)
        _str(ev, "source")
    elif t == "SIM_SWAP":
        _customer(ev)
    elif t == "TRANSFER":
        _money(ev)
        _str(ev, "rail", RAILS)
        _str(ev, "device_id"); _str(ev, "geo")
        cp = _obj(ev, "counterparty")
        _str(cp, "account_id"); _str(cp, "bank"); _str(cp, "name")
        if "first_seen" not in cp:
            raise VErr("MISSING_FIELD")
        fs = cp["first_seen"]
        if fs is not None:
            if not isinstance(fs, str) or not DATE_RE.match(fs):
                raise VErr("INVALID_FIELD")
            try:
                datetime.strptime(fs, "%Y-%m-%d")
            except ValueError:
                raise VErr("INVALID_FIELD")
        _str(ev, "memo", optional=True)


EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}


def validate_shape(ev):
    """Session-independent checks. Raises VErr."""
    if not isinstance(ev, dict):
        raise VErr("MALFORMED_JSON")
    # envelope
    _str(ev, "session_id")
    _int(ev, "seq", 1)
    t = _str(ev, "type")
    ts = _ts(ev, "ts")
    ra = _ts(ev, "received_at")
    if t not in EVENT_TYPES:
        raise VErr("UNKNOWN_TYPE")
    if ra < ts:
        raise VErr("INVALID_FIELD")
    _check_body(t, ev)


def validate_against_session(ev, accounts):
    """Checks that need the session's config. Raises VErr."""
    t = ev["type"]
    if t in MONEY:
        if ev["account_id"] not in accounts:
            raise VErr("UNKNOWN_ACCOUNT")
        if t == "TRANSFER" and ev["rail"] == "INTERNAL":
            if ev["counterparty"]["account_id"] not in accounts:
                raise VErr("UNKNOWN_ACCOUNT")
