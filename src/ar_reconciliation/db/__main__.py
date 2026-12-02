"""``python -m ar_reconciliation.db {upgrade,downgrade,current} [--schema ar]`` (DSN from AR_PG_DSN)."""

from __future__ import annotations

import argparse
import os
import sys

from ar_reconciliation.db.migrate import current_revision, downgrade, upgrade


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ar_reconciliation.db")
    parser.add_argument("command", choices=["upgrade", "downgrade", "current"])
    parser.add_argument("--schema", default=os.environ.get("AR_PG_SCHEMA", "ar"))
    parser.add_argument("--revision", default=None)
    args = parser.parse_args(argv)
    dsn = os.environ.get("AR_PG_DSN", "").strip()
    if not dsn:
        print("Set AR_PG_DSN (it is read from the environment and never printed).", file=sys.stderr)
        return 2
    if args.command == "upgrade":
        upgrade(dsn, args.schema, args.revision or "head")
    elif args.command == "downgrade":
        if not args.revision:
            print("downgrade needs an explicit --revision (for example: base).", file=sys.stderr)
            return 2
        downgrade(dsn, args.schema, args.revision)
    print(f"schema {args.schema}: {current_revision(dsn, args.schema) or 'not migrated'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
