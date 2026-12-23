"""Live smoke check: pool verification + a real stream resolution."""

import json
import sys
import time

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:7000"

print("waiting for verified proxy pool ...")
for _ in range(30):
    try:
        h = requests.get(BASE + "/health", timeout=5).json()
    except Exception as exc:
        print("  ", type(exc).__name__, exc)
        time.sleep(3)
        continue
    p = h["pool"]
    print(f"  healthy={p['healthy_exits']} stream_verified={p['stream_verified_exits']} "
          f"tokens={p['tokens_minted_through_proxies']} mode={p['mode']}")
    if p["stream_verified_exits"] >= 1:
        break
    time.sleep(3)

m = requests.get(BASE + "/manifest.json", timeout=10).json()
print("manifest:", m["id"], "resources:", m["resources"])

for path in ["/stream/movie/tt1160419.json", "/stream/series/tt37196475:1:1.json"]:
    t0 = time.time()
    r = requests.get(BASE + path, timeout=45)
    d = r.json()
    print(path, "->", len(d.get("streams", [])), "streams in",
          round(time.time() - t0, 2), "s")
    for s in d.get("streams", [])[:3]:
        print("   ", s["name"], "|", s["title"], "|", s["url"][:90] + "...")
