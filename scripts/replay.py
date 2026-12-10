"""Replay Night 0 against a running service and compare with the expected answers.
Usage:  python scripts/replay.py https://your-service.onrender.com
"""
import asyncio, json, pathlib, sys, uuid
import httpx

BASE = sys.argv[1].rstrip("/")
night = json.loads((pathlib.Path(__file__).resolve().parents[1] / "tests/data/Night_Watch_Night_0.json").read_text())
sid = "S-" + uuid.uuid4().hex[:8]          # fresh session id every run


async def main():
    async with httpx.AsyncClient(timeout=10) as c:
        print("health:", (await c.get(BASE + "/health")).json())
        dels, i, bad = night["deliveries"], 0, 0
        while i < len(dels):
            j = i + 1
            if dels[i]["wave"] != "seq":
                while j < len(dels) and dels[j]["wave"] == dels[i]["wave"]:
                    j += 1
            tasks = []
            for k in range(i, j):
                ev = dict(dels[k]["event"], session_id=sid)
                tasks.append(asyncio.create_task(c.post(BASE + "/decide", json=ev)))
                await asyncio.sleep(0.02)
            for k, t in zip(range(i, j), tasks):
                r = await t
                exp, got = dels[k]["body"], r.json()
                diffs = [key for key in exp if key != "explanation" and got.get(key) != exp[key]]
                if r.status_code != dels[k]["status"] or diffs:
                    bad += 1
                    print(f"seq {dels[k]['event']['seq']}: MISMATCH {diffs}\n  got {got}\n  exp {exp}")
                else:
                    print(f"seq {dels[k]['event']['seq']}: ok  {got['decision']}")
            i = j
        print("ALL MATCH" if not bad else f"{bad} mismatches")

asyncio.run(main())
