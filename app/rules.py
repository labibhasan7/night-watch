"""Rule compiler (English -> exact rule, via an LLM) and evaluator (Rule Language §1)."""
import asyncio
import hashlib
import json
import logging
import os
import pathlib
import time
import unicodedata
from dataclasses import dataclass, field

import httpx

from .features import BUILTINS, F, KEYWORDS, fact_value

log = logging.getLogger("nightwatch.rules")
HERE = pathlib.Path(__file__).parent

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE")
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


class CompileError(Exception):
    pass


@dataclass
class RuleResult:
    decision: str
    reason_codes: list
    matched_rules: list
    freeze: bool
    facts: dict = field(default_factory=dict)


# ----------------------------------------------------------- evaluation
def _is_num(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _same_type(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if _is_num(a) or _is_num(b) or isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float))
    return type(a) is type(b)


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(op, fv, v):
    if op == "is_missing":
        return fv is None
    if fv is None:
        return False
    if op in ("eq", "neq"):
        if not _same_type(fv, v):
            return False
        return (fv == v) if op == "eq" else (fv != v)
    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_num(fv) or isinstance(fv, float)) or not (_is_num(v) or isinstance(v, float)):
            return False
        return {"gt": fv > v, "gte": fv >= v, "lt": fv < v, "lte": fv <= v}[op]
    if op in ("in", "not_in"):
        if not isinstance(v, list):
            return False
        hit = any(_same_type(fv, x) and fv == x for x in v)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(v, list):
            return False
        f = _norm(fv)
        return any(isinstance(x, str) and _norm(x) in f for x in v)
    return False


def eval_cond(c, get):
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return leaf(c.get("op"), get(c.get("fact")), c.get("value"))


def facts_in(c, out):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any", [])):
            facts_in(x, out)
    elif "not" in c:
        facts_in(c["not"], out)
    else:
        f = c.get("fact")
        if isinstance(f, str) and f not in out:
            out.append(f)


class Ruleset:
    def __init__(self, raw, compiled):
        d = raw.get("default") or {}
        self.default_decision = d.get("decision", "APPROVE")
        self.default_reason = d.get("reason", "NONE")
        self.rules = compiled  # sorted, enabled only
        names = []
        for r in self.rules:
            facts_in(r["when"], names)
        # graded facts: built-ins and features only (no event.*, nothing undefined)
        self.fact_names = [n for n in names if n in BUILTINS or n in F]

    def evaluate(self, night, ev) -> RuleResult:
        cache = {}

        def get(name):
            if name not in KEYWORDS:
                return None
            if name not in cache:
                cache[name] = fact_value(name, night, ev)
            return cache[name]

        facts = {n: get(n) for n in self.fact_names}
        matched, reasons, decision, freeze = [], [], None, False
        for r in self.rules:
            if not eval_cond(r["when"], get):
                continue
            matched.append(r["id"])
            th = r["then"]
            if decision is None or SEVERITY[th["decision"]] > SEVERITY[decision]:
                decision = th["decision"]
            if th["reason"] != "NONE" and th["reason"] not in reasons:
                reasons.append(th["reason"])
            if th["decision"] == "DECLINE" and th.get("freeze"):
                freeze = True
            if r["stop"]:
                break
        if not matched:
            return RuleResult(self.default_decision, [self.default_reason], [], False, facts)
        return RuleResult(decision, reasons or ["NONE"], matched, freeze, facts)


# ------------------------------------------------------- normalisation
def _check_cond(c, depth=0):
    if not isinstance(c, dict) or depth > 12:
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        return {k: [_check_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _check_cond(c["not"], depth + 1)}
    if c.get("op") not in OPS or not isinstance(c.get("fact"), str):
        raise CompileError(f"bad leaf {c}")
    return {"fact": c["fact"], "op": c["op"], "value": c.get("value")}


def normalise_rule(r):
    th = r.get("then") or {}
    if th.get("decision") not in DECISIONS or th.get("reason") not in REASONS:
        raise CompileError("bad outcome")
    if not isinstance(r.get("stop"), bool):
        raise CompileError("bad stop")
    return {
        "when": _check_cond(r.get("when")),
        "then": {"decision": th["decision"], "reason": th["reason"],
                 "freeze": bool(th.get("freeze")) and th["decision"] == "DECLINE"},
        "stop": r["stop"],
    }


# ------------------------------------------------------------ the cache
def _key(text):
    return hashlib.sha256(text.encode()).hexdigest()


CACHE = {}
try:
    for t, r in json.loads((HERE / "seed_rules.json").read_text()).items():
        CACHE[_key(t)] = normalise_rule(r)
except FileNotFoundError:
    pass


# ----------------------------------------------------------------- LLM
SPEC = (HERE / "spec.txt").read_text()

SYSTEM = """You are the compiler of the Night Watch fraud rule language. You receive rules spoken in
English by a bank risk desk and must rebuild each one EXACTLY as a compiled rule:
  {"id": string, "when": condition, "then": {"decision": D, "reason": R, "freeze": bool}, "stop": bool}
condition = {"fact": keyword, "op": operator, "value": value} | {"all":[...]} | {"any":[...]} | {"not": condition}

Hard rules:
1. Use ONLY keywords from the keyword table below, spelled exactly (e.g. "f.out_count_10m",
   "counterparty.is_new", "event.amount"). Pick the ONE keyword whose meaning fits every detail the text
   gives: what is counted/measured, which event types, the key shared with the current event (same
   account / customer / card / device / payee account), the window in minutes, whether the current event
   also counts, and any filter. If the text mentions something the table does not define (a score, a
   window the table does not have, etc.), still write the leaf but use "fact": "UNDEFINED".
2. Translate every part of the condition and nothing else. Never add checks of your own. If a phrase
   is exactly the meaning of one keyword (e.g. "a transfer to a payee they have never paid before" is
   counterparty.is_new = true), use that one leaf; add an event.type leaf only when the text separately
   states which kind of event it is.
3. Boundaries: "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt;
   "less than X" = lt. "is not equal to"/"is something other than" = neq. "it is not the case that ..." =
   {"not": ...} over exactly the group it covers. "is missing or null" = is_missing (value null).
   "is one of" = in, "is none of" = not_in (value is a JSON array). "contains any of these, ignoring
   case" = contains_any (array of strings). Empty lists/groups stay empty ([]).
4. Values keep their JSON type: numbers are integers written exactly as said; true/false are booleans;
   null is null; "the number 1" is 1; "the string \\"7000\\"" is "7000". Quoted text values are copied
   exactly, keeping case, spacing and Bangla. Plain-word enum values map to the exact enum: "sent by
   RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or
   more" -> event.customer.age_band eq "60+"; verdicts FRAUD/LEGIT; entry modes ONLINE/POS; segments
   STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL; age bands 18-25, 26-35, 36-45, 46-59, 60+;
   event types use their keyword (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, ...).
5. Outcome: approve/hold/decline -> APPROVE/HOLD/DECLINE. Reason: "account takeover" ACCOUNT_TAKEOVER,
   "mule activity" MULE_ACTIVITY, "social engineering scam" SOCIAL_ENGINEERING_SCAM, "card testing"
   CARD_TESTING, "dormant reactivation" DORMANT_REACTIVATION, "no fraud reason" NONE. "freeze the
   account" -> freeze true, otherwise false. "don't check any further rules" -> stop true; "keep
   checking the rest" -> stop false.
6. "Both ... and ..." / "all of these" -> all; "either ... or ..." / "any one of these" -> any.
7. {"not": ...} ONLY for "it is not the case that ...". "is not equal to" is neq, "is none of" is
   not_in - never rewrite them as not(eq)/not(in): they differ when the fact is missing.
8. Keep empty things exactly, never drop them: "one of an empty list of values, which is never true"
   -> {"fact": F, "op": "in", "value": []}; "none of an empty list" -> not_in with []; "all of an empty
   list of conditions, which is always true" -> {"all": []}; "any of an empty list ..." -> {"any": []}.
9. Never pick the "nearest" keyword. If no keyword matches every detail (e.g. a window the table does
   not list for that feature, a different key, different event kinds), write "fact": "UNDEFINED".
   "Outgoing payments" always means the four kinds together (transfers, MFS cash-outs, card payments,
   bill payments).

Answer with JSON only: {"rules": [compiled rule, ...]} in the same order and with the same ids as given.

=== THE RULE LANGUAGE SPECIFICATION AND KEYWORD TABLE ===
""" + SPEC


def api_key():
    """Accepts a bare key, or tolerates a pasted curl command / header line."""
    import re
    v = os.environ.get("LLM_API_KEY", "")
    m = re.search(r"(?i)(?:x-goog-api-key|x-api-key|authorization)\s*:\s*(?:bearer\s+)?([^\s'\"]+)", v)
    if m:
        v = m.group(1)
    return v.strip().strip("'\"").strip()


def provider_name():
    p = os.environ.get("LLM_PROVIDER", "").lower().strip().strip("'\"")
    for name in ("gemini", "anthropic", "openai"):
        if name in p:
            return name
    k = api_key()
    if k.startswith(("AIza", "AQ.")):
        return "gemini"
    if k.startswith("sk-ant"):
        return "anthropic"
    return "openai" if k.startswith("sk-") or os.environ.get("LLM_BASE_URL") else "gemini"


def redact(msg):
    k = api_key()
    msg = str(msg)
    if k:
        msg = msg.replace(k, "***")
    return msg


async def _call_llm(user, timeout, model=None):
    key = api_key()
    provider = provider_name()
    async with httpx.AsyncClient(timeout=timeout) as c:
        if provider == "gemini":
            model = model or "gemini-flash-latest"
            gen = {"temperature": 0, "responseMimeType": "application/json"}
            budget = os.environ.get("LLM_THINKING_BUDGET")
            if budget is not None:
                gen["thinkingConfig"] = {"thinkingBudget": int(budget)}
            r = await c.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key},
                json={"systemInstruction": {"parts": [{"text": SYSTEM}]},
                      "contents": [{"role": "user", "parts": [{"text": user}]}],
                      "generationConfig": gen})
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if provider == "anthropic":
            r = await c.post("https://api.anthropic.com/v1/messages",
                             headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                             json={"model": model or "claude-haiku-4-5",
                                   "max_tokens": 4000, "temperature": 0, "system": SYSTEM,
                                   "messages": [{"role": "user", "content": user}]})
            r.raise_for_status()
            return "".join(b.get("text", "") for b in r.json()["content"])
        # openai or any OpenAI-compatible endpoint (Groq, OpenRouter, ...)
        base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        r = await c.post(f"{base}/chat/completions",
                         headers={"Authorization": f"Bearer {key}"},
                         json={"model": model or "gpt-4.1-mini",
                               "temperature": 0, "response_format": {"type": "json_object"},
                               "messages": [{"role": "system", "content": SYSTEM},
                                            {"role": "user", "content": user}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


def _parse_json(s):
    s = s.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1].rsplit("```", 1)[0]
    i, j = s.find("{"), s.rfind("}")
    return json.loads(s[i:j + 1])


GEMINI_MODELS = ["gemini-flash-latest", "gemini-2.5-flash", "gemini-flash-lite-latest",
                 "gemini-2.5-flash-lite"]
LAST_MODEL = {"name": None}
DEAD_MODELS = set()     # 404 for this key: never try again
MODEL_DIAG = {}         # model -> last outcome, shown on /selftest


def _models():
    env = [m.strip() for m in os.environ.get("LLM_MODEL", "").split(",") if m.strip()]
    if env:
        return env
    return GEMINI_MODELS if provider_name() == "gemini" else [None]


async def _llm_compile(items, budget_s):
    """items: list of (id, text). Returns {id: normalised rule}.
    Tries each model in turn on overload/timeouts, within the time budget."""
    user = "Compile these rules:\n" + json.dumps(
        [{"id": i, "text": t} for i, t in items], ensure_ascii=False, indent=1)
    deadline = time.monotonic() + budget_s
    want, got = {i for i, _ in items}, {}
    last = None
    attempt = 0
    while True:
        models = [m for m in _models() if m not in DEAD_MODELS] or _models()
        model = models[attempt % len(models)]
        attempt += 1
        left = deadline - time.monotonic()
        if left < 0.8:
            break
        try:
            out = _parse_json(await asyncio.wait_for(_call_llm(user, left, model), left))
            for r in out.get("rules", []):
                try:
                    if r.get("id") in want and r["id"] not in got:
                        got[r["id"]] = normalise_rule(r)
                except Exception as e:
                    log.warning("rule %s unusable: %r", r.get("id"), e)
            LAST_MODEL["name"] = model
            MODEL_DIAG[model] = "ok"
            if all(i in got for i, _ in items):
                return got
            last = "missing ids"
            user = "Compile these rules:\n" + json.dumps(
                [{"id": i, "text": t} for i, t in items if i not in got], ensure_ascii=False, indent=1)
        except Exception as e:  # network, overload, JSON, shape
            last = e
            code = getattr(getattr(e, "response", None), "status_code", None)
            MODEL_DIAG[model] = f"{code or type(e).__name__}"
            if code == 404:
                DEAD_MODELS.add(model)
            if attempt >= len(models):
                await asyncio.sleep(min(0.3, max(0.0, deadline - time.monotonic() - 0.8)))
            log.warning("LLM compile with %s failed: %s", model, redact(repr(e))[:300])
    if got:
        return got          # partial: caller treats the rest as never-matching
    raise CompileError(redact(str(last)))


NEVER = {"when": {"any": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
         "stop": False}
INFLIGHT = {}   # text key -> Future, so many nights starting at once share one LLM call


async def compile_ruleset(raw, budget_s=6.8):
    rules = raw.get("rules") or []
    enabled = [r for r in rules if r.get("enabled") is True]
    waits, todo = [], []
    for r in enabled:
        k = _key(r["text"])
        if k in CACHE:
            continue
        if k in INFLIGHT:
            waits.append(INFLIGHT[k])
        elif all(_key(t) != k for _, t in todo):
            todo.append((r["id"], r["text"]))
    failed = set()
    if todo:
        loop = asyncio.get_running_loop()
        futs = {_key(t): loop.create_future() for _, t in todo}
        INFLIGHT.update(futs)
        try:
            try:
                got = await _llm_compile(todo, budget_s)
            except CompileError as e:
                log.warning("whole compile failed: %s", e)
                got = {}
            for rid, text in todo:
                if rid in got:
                    CACHE[_key(text)] = got[rid]
                    log.info("compiled %s: %s", rid, json.dumps(got[rid], ensure_ascii=False))
                else:
                    failed.add(_key(text))
                futs[_key(text)].set_result(True)
        finally:
            for k in futs:
                INFLIGHT.pop(k, None)
    for w in waits:
        try:
            await asyncio.wait_for(asyncio.shield(w), budget_s)
        except Exception:
            pass
    compiled = []
    for r in enabled:
        k = _key(r["text"])
        if k in CACHE:
            compiled.append(dict(CACHE[k], id=r["id"], priority=r["priority"]))
        else:   # could not translate: answer ACK, this rule simply never matches
            log.warning("rule %s left untranslated; it will never match", r["id"])
            compiled.append(dict(NEVER, id=r["id"], priority=r["priority"]))
    compiled.sort(key=lambda r: (r["priority"], r["id"]))
    return Ruleset(raw, compiled)
