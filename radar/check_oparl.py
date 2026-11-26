"""Check whether Cologne's OParl / council-system endpoints are reachable.

Usage: python3 radar/check_oparl.py
"""

import json
import urllib.request

ENDPOINTS = [
    "https://buergerinfo.stadt-koeln.de/oparl/system",
    "https://ratsinformation.stadt-koeln.de/oparl/system",
    "https://buergerinfo.stadt-koeln.de/",
    "https://ratsinformation.stadt-koeln.de/",
]

for url in ENDPOINTS:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
        status = f"HTTP {r.status}, {len(body)} bytes"
        try:
            data = json.loads(body)
            status += f", oparlVersion={data.get('oparlVersion')}, body={data.get('body')}"
        except ValueError:
            pass
    except Exception as e:  # report every failure mode, this is a diagnostic
        status = f"UNREACHABLE: {e}"
    print(f"{url}\n  -> {status}")
