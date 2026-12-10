"""Replay the official practice night P-03 exactly as the grader sends it."""
import asyncio
import json
import pathlib

import httpx

from app import main

NIGHT = json.loads((pathlib.Path(__file__).parent / "data/Night_Watch_Night_0.json").read_text())


async def replay(night):
    main.NIGHTS.clear()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        async def send(ev):
            r = await c.post("/decide", json=ev)
            return r.status_code, r.json()

        dels = night["deliveries"]
        results = [None] * len(dels)
        i = 0
        while i < len(dels):
            if dels[i]["wave"] == "seq":
                results[i] = await send(dels[i]["event"]); i += 1
                continue
            j = i
            while j < len(dels) and dels[j]["wave"] == dels[i]["wave"]:
                j += 1
            tasks = []
            for k in range(i, j):           # wave: fired together in listed order
                tasks.append(asyncio.create_task(send(dels[k]["event"])))
                await asyncio.sleep(0.02)
            for k, t in zip(range(i, j), tasks):
                results[k] = await t
            i = j
        return results


def check(expected_status, expected, got_status, got):
    assert got_status == expected_status
    for k, v in expected.items():
        if k == "explanation":
            continue
        if k == "facts":
            for fk, fv in v.items():
                assert got["facts"].get(fk, None) == fv, (fk, got["facts"])
            continue
        assert got.get(k) == v, (k, got)


async def test_night0_exact():
    res = await replay(NIGHT)
    for d, (st, body) in zip(NIGHT["deliveries"], res):
        check(d["status"], d["body"], st, body)
