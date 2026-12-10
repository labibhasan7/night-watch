"""Check that your LLM key works and translates the Night 0 rules exactly.
Usage:  LLM_PROVIDER=gemini LLM_API_KEY=... python scripts/check_llm.py
"""
import asyncio, json, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from app import rules

seed = json.loads((pathlib.Path(rules.__file__).parent / "seed_rules.json").read_text())


async def main():
    rules.CACHE.clear()                      # force the LLM path
    ok = True
    for i, (text, want) in enumerate(seed.items()):
        t0 = time.monotonic()
        rs = await rules.compile_ruleset({"default": {"decision": "APPROVE", "reason": "NONE"},
                                          "rules": [{"id": f"T{i}", "priority": 1, "enabled": True, "text": text}]})
        got = {k: v for k, v in rs.rules[0].items() if k not in ("id", "priority")}
        same = got == rules.normalise_rule(want)
        ok &= same
        print(f"[{'OK ' if same else 'BAD'}] {time.monotonic()-t0:.1f}s  {text[:70]}...")
        if not same:
            print("   got :", json.dumps(got)); print("   want:", json.dumps(rules.normalise_rule(want)))
    print("ALL GOOD" if ok else "MISMATCH - see above")

asyncio.run(main())
