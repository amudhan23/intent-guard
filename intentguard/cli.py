"""Command line: `intentguard verify`, `intentguard ledger`, `intentguard serve`, `intentguard keygen`."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .receipts import verify_export


def cmd_verify(args: argparse.Namespace) -> int:
    with open(args.export, encoding="utf-8") as f:
        export = json.load(f)
    if args.head:
        with open(args.head, encoding="utf-8") as f:
            export["head"] = json.load(f)
            export["complete"] = export.get("complete", False) or args.complete
    res = verify_export(export)
    print(res.summary())
    return 0 if res.ok else 1


def _client(args: argparse.Namespace):
    import httpx
    key = args.api_key or os.environ.get("IG_API_KEY")
    if not key:
        sys.exit("set --api-key or IG_API_KEY")
    return httpx.Client(base_url=args.url, headers={"authorization": f"Bearer {key}"}, timeout=10)


def cmd_ledger(args: argparse.Namespace) -> int:
    c = _client(args)
    r = c.get(f"/v1/ledger/{args.agent_id}")
    r.raise_for_status()
    data = r.json()
    print(f"agent {data['agent_id']}  windows {data['windows']}")
    for w in ("daily", "weekly", "monthly"):
        a = data[w]
        print(f"  {w:8s} captured={a['captured']:>10} pending={a['pending']:>10} held={a['held']:>10} refunded={a['refunded']:>10} consumed={a['consumed']:>10}")
    r = c.get("/v1/approvals?status=open")
    opens = r.json().get("approvals", [])
    print(f"open holds: {len(opens)}")
    for ap in opens:
        print(f"  {ap['approval_id']} {ap['agent_id']} {ap['amount']} {ap['counterparty']} tier={ap['tier']} expires={ap['expires_at']}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    c = _client(args)
    r = c.get("/v1/receipts/export", params={"format": args.format})
    r.raise_for_status()
    if args.format == "csv":
        sys.stdout.write(r.text)
    else:
        json.dump(r.json(), sys.stdout, indent=2)
        print()
    return 0


def cmd_policy_diff(args: argparse.Namespace) -> int:
    c = _client(args)
    r = c.get(f"/v1/policies/{args.version}/diff", params={"against": args.against} if args.against else None)
    r.raise_for_status()
    d = r.json()
    print(f"policy v{d['from_version']} -> v{d['to_version']}: {d['summary']['total']} change(s)"
          + (f"; LOOSENS {', '.join(d['summary']['loosened'])}" if d['summary']['loosened'] else ""))
    print(d["text"])
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    from .api.app import create_app
    uvicorn.run(create_app(start_workers=True), host=args.host, port=args.port)
    return 0


def cmd_keygen(args: argparse.Namespace) -> int:
    from .crypto import generate_keypair
    kp = generate_keypair(args.key_id)
    print(json.dumps({"key_id": kp.key_id, "public_key": kp.public_b64, "private_key": kp.private_b64}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="intentguard")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="verify an exported receipt chain offline")
    v.add_argument("export")
    v.add_argument("--head", help="a separately stored chain head JSON to check against")
    v.add_argument("--complete", action="store_true", help="assert the export reaches the head")
    v.set_defaults(fn=cmd_verify)

    for name, fn in (("ledger", cmd_ledger), ("export", cmd_export)):
        sp = sub.add_parser(name)
        sp.add_argument("--url", default=os.environ.get("IG_URL", "http://localhost:8080"))
        sp.add_argument("--api-key")
        if name == "ledger":
            sp.add_argument("agent_id")
        else:
            sp.add_argument("--format", default="json", choices=["json", "csv"])
        sp.set_defaults(fn=fn)

    pd = sub.add_parser("policy-diff", help="show what a policy version changes against the previous, the active, or a given version")
    pd.add_argument("version", type=int)
    pd.add_argument("--against", help="a version number, 'active' or 'previous' (default)")
    pd.add_argument("--url", default=os.environ.get("IG_URL", "http://localhost:8080"))
    pd.add_argument("--api-key")
    pd.set_defaults(fn=cmd_policy_diff)

    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8080)
    sv.set_defaults(fn=cmd_serve)

    kg = sub.add_parser("keygen")
    kg.add_argument("--key-id", default="key-1")
    kg.set_defaults(fn=cmd_keygen)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
