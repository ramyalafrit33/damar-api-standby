#!/usr/bin/env python3
"""Probe a candidate host against gate 2 of docs/host-admission.md.

    python scripts/probe_host.py https://candidate.example
    python scripts/probe_host.py https://candidate.example --token "$TOKEN" --wait-minutes 65

Prints one PASS/FAIL line per check and a final verdict, and exits 0 only when every
check that can be run passed. Nothing is written anywhere; the output is the record.

--wait-minutes re-checks health after that long, which is how the "does it stay up"
question gets an answer instead of an assumption: a host whose free tier destroys the
container after an hour fails the second check.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

TIMEOUT = 25


def get(base: str, path: str, token: str | None = None) -> tuple[int, str]:
    request = urllib.request.Request(base.rstrip("/") + path, method="GET")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - any network failure is a failed check
        return 0, f"{type(exc).__name__}: {exc}"


def check(label: str, ok: bool, detail: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="base URL of the candidate, e.g. https://host.example")
    parser.add_argument("--token", default=None, help="access token for the authenticated check")
    parser.add_argument("--wait-minutes", type=float, default=0.0,
                        help="re-check health after this long (use >60 to catch a free tier that expires)")
    args = parser.parse_args()

    print(f"probing {args.base} at {time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    results: list[bool] = []

    status, body = get(args.base, "/healthz")
    ok = status == 200 and '"status":"ok"' in body.replace(" ", "")
    results.append(check("health", ok, f"HTTP {status} {body[:160]}"))

    status, body = get(args.base, "/readyz")
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        payload = {}
    ok = status == 200 and payload.get("database") == "ok"
    results.append(check("database (readyz)", ok, f"HTTP {status} database={payload.get('database')!r}"))

    status, body = get(args.base, "/api/v1/plans")
    ok = status == 200 and body.strip().startswith(("[", "{"))
    results.append(check("api routes (/api/v1/plans)", ok, f"HTTP {status} {body[:120]}"))

    if args.token:
        status, body = get(args.base, "/api/v1/users/me", args.token)
        results.append(check("authenticated call", status == 200, f"HTTP {status} {body[:120]}"))
    else:
        print("SKIP  authenticated call: pass --token to run it; a host is not admitted without it")

    if args.wait_minutes > 0:
        print(f"waiting {args.wait_minutes} minutes before the persistence re-check ...")
        time.sleep(args.wait_minutes * 60)
        status, body = get(args.base, "/healthz")
        ok = status == 200 and '"status":"ok"' in body.replace(" ", "")
        results.append(check(f"still up after {args.wait_minutes:g} min", ok, f"HTTP {status} {body[:160]}"))
    else:
        print("SKIP  persistence: pass --wait-minutes 65 to prove the host survives past an hour")

    passed = all(results)
    print()
    print("VERDICT: " + ("PASS gate 2" if passed else "FAIL gate 2"))
    if passed:
        print("gate 1 (genuinely free) is still a human check: docs/host-admission.md")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
