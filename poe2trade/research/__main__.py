"""Explicit local preparation and cloud publication commands."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .common import read_json, token
from .snapshot import prepare_dataset, validate_bundle
from .storage import LocalStore, configured_store, publish_bundle


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish immutable research datasets without Git LFS")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--output-root", type=Path, required=True)
    prepare.add_argument("--dataset-id", required=True)
    prepare.add_argument("--league", required=True)
    prepare.add_argument("--categories", nargs="+", required=True)
    prepare.add_argument("--destination", type=Path, default=Path("output/research/datasets"))
    prepare.add_argument("--state-root", type=Path)
    prepare.add_argument("--features", action="store_true")
    verify = sub.add_parser("verify")
    verify.add_argument("bundle", type=Path)
    for name in ("upload", "ingest", "publish"):
        command = sub.add_parser(name)
        command.add_argument("bundle", type=Path)
        command.add_argument("--local-store", type=Path)
        command.add_argument("--outbox", type=Path, default=Path("output/research/uploads"))
    request = sub.add_parser("publish-request")
    request.add_argument("--request", type=Path, required=True)
    request.add_argument("--destination", type=Path, default=Path("output/research/datasets"))
    request.add_argument("--local-store", type=Path)
    request.add_argument("--outbox", type=Path, default=Path("output/research/uploads"))
    sub.add_parser("migrate")
    reader = sub.add_parser("grant-reader")
    reader.add_argument("role")
    withdraw = sub.add_parser("withdraw")
    withdraw.add_argument("build_id")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            path = prepare_dataset(args.output_root, args.destination, dataset_id=args.dataset_id,
                                   league=args.league, categories=args.categories,
                                   state_root=args.state_root, features=args.features)
            print(path)
            return 0
        if args.command == "verify":
            manifest = validate_bundle(args.bundle)
            print(json.dumps({"build_id": manifest["build_id"], "artifacts": len(manifest["artifacts"]), "valid": True}))
            return 0
        if args.command in {"migrate", "grant-reader", "withdraw"}:
            from . import postgres
            with postgres.connect() as connection:
                if args.command == "migrate":
                    postgres.migrate(connection)
                elif args.command == "grant-reader":
                    postgres.grant_reader(connection, args.role)
                else:
                    postgres.withdraw_dataset(connection, token(args.build_id))
            return 0
        if args.command == "publish-request":
            request = read_json(args.request)
            # Queue envelopes and standalone request files are both accepted.
            request = request.get("request", request)
            args.bundle = prepare_dataset(request["output_root"], args.destination,
                                          dataset_id=request["dataset_id"], league=request["league"],
                                          categories=request["categories"], run_ids=request.get("run_ids"),
                                          state_root=request.get("state_root"), features=request.get("features", True))
        store = LocalStore(args.local_store) if args.local_store else configured_store()
        receipt = publish_bundle(args.bundle, store, args.outbox)
        if args.command != "upload":
            from . import postgres
            with postgres.connect() as connection:
                build = postgres.ingest_bundle(connection, args.bundle, receipt, store)
                if args.command in {"publish", "publish-request"}:
                    postgres.publish_dataset(connection, build)
        print(json.dumps({"build_id": receipt["build_id"], "operation": args.command, "ok": True}))
        return 0
    except Exception as exc:
        # Provider/database exception text may embed credentials. Detailed
        # diagnostics belong in an operator-controlled debugger, not queue logs.
        print(json.dumps({"ok": False, "operation": args.command, "error_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
