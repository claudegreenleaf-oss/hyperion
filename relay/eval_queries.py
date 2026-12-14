"""Run the ten evaluation queries through a client and print size, latency and the top three results.

    HYPERION_RELAY=http://127.0.0.1:18790 uv run --with "mcp>=2,<3" --with httpx --with zstandard \
        python eval_queries.py mcp_client.py results.json

Works with the old synchronous client and the current async one (compare commits). The queries
mix news, a niche project, a niche fact, a product, an academic topic, a natural-language
question, two programming questions and an old paper. Judge relevance by reading the top three.
"""
import asyncio
import importlib.util
import inspect
import json
import re
import sys
import time

mod_path, out_path = sys.argv[1], sys.argv[2]
QUERIES = [
 "latest Supreme Court decision December 2026",
 "vimium c exclusion rules passKeys syntax",
 "Fisher-Price Chatter Telephone designer",
 "best noise cancelling headphones under $200",
 "mixture of experts routing collapse load balancing loss",
 "how many people live in Texas",
 "python asyncio TaskGroup ExceptionGroup handling",
 "Federal Reserve interest rate decision December 2026",
 "Rust error E0502 cannot borrow as mutable because it is also borrowed as immutable",
 "Hodgkin Huxley 1952 original paper squid giant axon",
]
spec = importlib.util.spec_from_file_location("client", mod_path)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
fn = m.web_search
async def run():
    res = []
    for q in QUERIES:
        t = time.monotonic()
        try:
            o = fn(q)
            if inspect.isawaitable(o): o = await o
        except Exception as e:
            o = f"EXC {type(e).__name__}: {e}"
        res.append({"q": q, "ms": round((time.monotonic() - t) * 1000), "chars": len(o), "out": o})
        print(f'{res[-1]["ms"]:6d} ms {len(o):6d} chars  {q[:60]}', flush=True)
    json.dump(res, open(out_path, "w"), indent=1)
async def main():
    await run()
asyncio.run(main())

for r in json.load(open(out_path)):
    lines = r["out"].split("\n")
    print("##", r["q"])
    for l in lines:
        m = re.match(r"^([123])\. (.*)", l)
        if m:
            print("  ", m.group(1), m.group(2)[:100])
