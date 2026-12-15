"""Command line: python -m kuralpulse serve | token | load-sample"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import Config

ROOT = Path(__file__).resolve().parent.parent


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import build

    overrides = {}
    if args.host:
        overrides["host"] = args.host
    if args.port:
        overrides["port"] = args.port
    cfg = Config.load(**overrides)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server, svc, scheduler = build(cfg)
    scheduler.start()
    host, port = server.server_address[:2]
    print(f"\nKuralPulse is running ({cfg.provider} provider)")
    print(f"  Dashboard : http://{host}:{port}/")
    print(f"  Phone line: http://{host}:{port}/line   (answers calls in the browser)")
    print(f"  Admin token: {cfg.admin_token}" + ("  (generated and saved to data/admin_token)" if cfg.token_generated else ""))
    if cfg.provider == "twilio":
        print(f"  Twilio webhooks base: {cfg.public_url}  (voice: /twilio/voice, whatsapp: /twilio/whatsapp)")
    print("  Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        scheduler.stop()
        server.shutdown()
        server.server_close()
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    cfg = Config.load()
    print(cfg.admin_token)
    return 0


def cmd_load_sample(args: argparse.Namespace) -> int:
    """Create the bundled sample survey + respondent list through the normal service layer."""
    from .db import Database
    from .service import Service

    cfg = Config.load()
    if cfg.provider == "twilio" and not args.force:
        print("Refusing to load placeholder phone numbers while KURAL_PROVIDER=twilio: launching would dial them.\n"
              "Edit samples/respondents.csv with your own consenting test numbers, then re-run with --force.")
        return 2
    svc = Service(cfg, Database(cfg.db_path))
    survey = json.loads((ROOT / "samples" / "survey_tamil_csat.json").read_text(encoding="utf-8"))
    created = svc.create_survey(survey)
    camp = svc.create_campaign({"survey_id": created["id"], "name": args.name, "max_attempts": 3, "retry_gap_minutes": 120})
    result = svc.import_respondents(camp["id"], (ROOT / "samples" / "respondents.csv").read_text(encoding="utf-8"))
    print(f"Survey {created['id']} and campaign {camp['id']} created; {result['added']} respondents imported "
          f"({result['error_count']} rows rejected). Open the dashboard and press Launch.")
    for w in created["warnings"]:
        print("warning:", w)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="kuralpulse", description="KuralPulse voice-first survey platform")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="start the server")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(fn=cmd_serve)
    t = sub.add_parser("token", help="print the admin token")
    t.set_defaults(fn=cmd_token)
    l = sub.add_parser("load-sample", help="import the sample Tamil/Tanglish survey and respondent list")
    l.add_argument("--name", default="Customer satisfaction pilot")
    l.add_argument("--force", action="store_true", help="allow with the twilio provider (numbers must be yours)")
    l.set_defaults(fn=cmd_load_sample)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
