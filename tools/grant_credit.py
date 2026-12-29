"""Operator-only comp. Run with python -m tools.grant_credit. Dry run unless --apply."""

import argparse
import re
from decimal import Decimal

from tortoise.credit_ledger import Ledger


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("org-id", "amount-usd", "reason", "idempotency-key"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--period-key")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,6})?", args.amount_usd):
        parser.error("expected positive USD with at most six decimal places")
    amount = int(Decimal(args.amount_usd) * 1_000_000)
    if not 0 < amount < 2**63 or not all(
        x.strip() for x in (args.org_id, args.reason, args.idempotency_key)
    ):
        parser.error("invalid grant")
    if not args.apply:
        print(f"dry-run: comped_internal +{amount} micro-USD")
        return
    Ledger.hosted().post(
        args.org_id,
        "comped_internal",
        amount,
        "comp:" + args.idempotency_key,
        args.reason,
        period=args.period_key,
    )
    print("grant confirmed")


if __name__ == "__main__":
    main()
