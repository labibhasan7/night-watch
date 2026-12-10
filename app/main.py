import asyncio
import json
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import Night
from .validation import VErr, validate_against_session, validate_shape

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Night Watch")
NIGHTS: dict[str, Night] = {}
IDLE_EVICT_S = 3 * 3600


def err(code, status=400):
    return JSONResponse({"error": code}, status_code=status)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return err("MALFORMED_JSON")
    try:
        validate_shape(ev)
    except VErr as e:
        return err(e.code, e.status)

    sid = ev["session_id"]
    night = NIGHTS.get(sid)
    if night is None:
        if ev["type"] != "SESSION_START":
            return err("UNKNOWN_SESSION")
        night = Night(sid, ev["config"])
        NIGHTS[sid] = night
    try:
        validate_against_session(ev, night.accounts)
    except VErr as e:
        return err(e.code, e.status)

    status, body = await night.submit(ev)
    return JSONResponse(body, status_code=status)


async def _evict_loop():
    while True:
        await asyncio.sleep(600)
        now = time.monotonic()
        for sid in [s for s, n in NIGHTS.items()
                    if now - n.last_touch > IDLE_EVICT_S and not n.pending]:
            NIGHTS.pop(sid, None)


@app.on_event("startup")
async def _startup():
    asyncio.create_task(_evict_loop())


_LAST_SELFTEST = None


@app.get("/selftest")
async def selftest():
    """Phone-friendly check: (1) can the LLM translate the Night 0 rules exactly?
    (2) does the full pipeline reproduce Night 0? Open it in a browser."""
    import pathlib, uuid
    from . import rules as R
    global _LAST_SELFTEST
    if _LAST_SELFTEST and time.monotonic() - _LAST_SELFTEST[0] < 120:
        return {**_LAST_SELFTEST[1], "cached": True}
    report = {"llm_key_set": bool(R.api_key()), "provider": R.provider_name(),
 "translation": [], "night0": None}
    seed = json.loads((pathlib.Path(R.__file__).parent / "seed_rules.json").read_text())
    for i, (text, want) in enumerate(seed.items()):
        t0 = time.monotonic()
        try:
            got = (await R._llm_compile([(f"T{i}", text)], 7.5))[f"T{i}"]
            ok = got == R.normalise_rule(want)
            report["translation"].append({"ok": ok, "secs": round(time.monotonic() - t0, 1),
                                          "model": R.LAST_MODEL["name"],
                                          **({} if ok else {"got": got, "want": R.normalise_rule(want)})})
        except Exception as e:
            report["translation"].append({"ok": False, "error": R.redact(repr(e))[:300]})
    # Night 0 through the real pipeline, fresh session id
    night = json.loads((pathlib.Path(__file__).parents[1] / "tests/data/Night_Watch_Night_0.json").read_text())
    sid = "SELFTEST-" + uuid.uuid4().hex[:6]
    n, bad = None, []
    for d in night["deliveries"]:
        ev = dict(d["event"], session_id=sid)
        if n is None:
            n = Night(sid, ev["config"]); NIGHTS[sid] = n
        st, body = await n.submit(ev)
        diffs = [k for k in d["body"] if k != "explanation" and body.get(k) != d["body"][k]]
        if st != d["status"] or diffs:
            bad.append({"seq": ev["seq"], "diffs": diffs, "got": body})
    NIGHTS.pop(sid, None)
    report["night0"] = "ALL MATCH" if not bad else bad
    report["models"] = dict(R.MODEL_DIAG)
    report["ALL_GOOD"] = all(t["ok"] for t in report["translation"]) and not bad
    _LAST_SELFTEST = (time.monotonic(), report)
    return report
