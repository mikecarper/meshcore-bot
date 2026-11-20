"""Manage the gateway identity and retrieve redeemed ecash locally."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .protocol import WIRE_ID, GatewayKeys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("data/meshpay"))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create the gateway keys if missing and print its public card")
    init.add_argument("--contact", required=True, help="MeshCore gateway contact name")
    init.add_argument("--live", action="store_true", help="Mark this card for a real-funds gateway")
    commands.add_parser("list", help="List payment states and received amounts")
    export = commands.add_parser("export", help="Save a redeemed payment as a Cashu token")
    export.add_argument("transfer", help="Transfer ID from the phone")
    export.add_argument("destination", type=Path, help="A new file with mode 0600")
    args = parser.parse_args()
    state = args.state_dir.expanduser()

    if args.command == "init":
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = state / "keys.json"
        try:
            keys = GatewayKeys(path)
        except FileNotFoundError:
            keys = GatewayKeys.create(path)
        print(keys.card(args.contact, not args.live))
        return

    ledger = state / "payments.sqlite3"
    if not ledger.is_file():
        parser.error("The bot has not initialized this payment ledger yet")
    with closing(sqlite3.connect(ledger)) as db:
        if args.command == "list":
            for transfer, order, status, amount in db.execute(
                """SELECT id, order_id, state, amount FROM transfers
                    WHERE state != 'collecting' ORDER BY created DESC"""
            ):
                label = "paid" if amount is not None else ("rejected" if status == "closed" else "pending")
                print(transfer, order or "-", label, amount if amount is not None else "-")
            return
        if not WIRE_ID.fullmatch(args.transfer):
            parser.error("Invalid transfer ID")
        row = db.execute("SELECT cashu_token FROM transfers WHERE id = ?", (args.transfer,)).fetchone()
        if row is None or row[0] is None:
            parser.error("No redeemed token for this transfer")
        with os.fdopen(
            os.open(args.destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii"
        ) as stream:
            stream.write(row[0] + "\n")
        print("Saved Cashu token to", args.destination)


if __name__ == "__main__":
    main()
