"""Durable fragment assembly and Cashu mint settlement on the gateway."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidTag

from .protocol import Frame, GatewayKeys, missing_status

PART_TTL = 30 * 60
UNSETTLED_TTL = 48 * 3600
ACTIVE_LIMIT = 128
REPLY_INTERVAL = 8


class Gateway:
    def __init__(self, state: Path, allowed_mints: list[str], backend: Path, max_sats: int):
        self.keys = GatewayKeys(state / "keys.json")
        self.ledger = state / "payments.sqlite3"
        self.allowed_mints = allowed_mints
        self.backend = backend
        self.max_sats = max_sats
        self.initialize_ledger()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.ledger)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete = ON")
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def initialize_ledger(self):
        with closing(self.connect()) as db:
            self.ledger.chmod(0o600)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS transfers (
                    id TEXT PRIMARY KEY,
                    total INTEGER NOT NULL,
                    created INTEGER NOT NULL,
                    last_reply INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'collecting',
                    preview TEXT,
                    order_id TEXT,
                    amount INTEGER,
                    cashu_token TEXT,
                    receipt TEXT
                );
                CREATE TABLE IF NOT EXISTS parts (
                    transfer TEXT NOT NULL REFERENCES transfers(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    chunk TEXT NOT NULL,
                    PRIMARY KEY (transfer, position)
                );
            """)

    def collect(self, frame: Frame) -> bool:
        """Record a part. Return true when it can prompt a reply (complete, final part, or poll)."""
        now = int(time.time())
        with closing(self.connect()) as db, db:
            db.execute(
                """DELETE FROM transfers WHERE (state = 'collecting' AND created < ?)
                    OR (state IN ('queued', 'closed') AND amount IS NULL AND created < ?)""",
                (now - PART_TTL, now - UNSETTLED_TTL),
            )
            row = db.execute("SELECT * FROM transfers WHERE id = ?", (frame.transfer,)).fetchone()
            if frame.index is None:
                return row is not None
            if row is None:
                active = db.execute(
                    "SELECT count(*) FROM transfers WHERE state IN ('collecting', 'queued')"
                ).fetchone()[0]
                if active >= ACTIVE_LIMIT:
                    return False
                db.execute(
                    "INSERT OR IGNORE INTO transfers(id, total, created) VALUES (?, ?, ?)",
                    (frame.transfer, frame.total, now),
                )
                row = db.execute("SELECT * FROM transfers WHERE id = ?", (frame.transfer,)).fetchone()
            if row["state"] != "collecting":
                return frame.index == frame.total
            if row["total"] != frame.total:
                return False
            db.execute(
                "INSERT OR IGNORE INTO parts(transfer, position, chunk) VALUES (?, ?, ?)",
                (frame.transfer, frame.index, frame.chunk),
            )
            count = db.execute("SELECT count(*) FROM parts WHERE transfer = ?", (frame.transfer,)).fetchone()[0]
            return count == frame.total or frame.index == frame.total

    def parts(self, transfer: str) -> tuple[sqlite3.Row | None, dict[int, str]]:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM transfers WHERE id = ?", (transfer,)).fetchone()
            chunks = db.execute("SELECT position, chunk FROM parts WHERE transfer = ?", (transfer,)).fetchall()
            return row, {item["position"]: item["chunk"] for item in chunks}

    def claim_reply(self, transfer: str) -> bool:
        now = int(time.time())
        with closing(self.connect()) as db, db:
            result = db.execute(
                "UPDATE transfers SET last_reply = ? WHERE id = ? AND last_reply <= ?",
                (now, transfer, now - REPLY_INTERVAL),
            )
            return result.rowcount == 1

    def result(self, transfer: str, status: str, token: str | None = None, amount: int | None = None) -> str:
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT order_id FROM transfers WHERE id = ?", (transfer,)).fetchone()
            receipt = self.keys.reply(transfer, status, row["order_id"])
            db.execute(
                """UPDATE transfers SET state = 'closed', preview = NULL, cashu_token = ?, amount = ?, receipt = ?
                    WHERE id = ? AND receipt IS NULL""",
                (token, amount, receipt, transfer),
            )
            db.execute("DELETE FROM parts WHERE transfer = ?", (transfer,))
            return db.execute("SELECT receipt FROM transfers WHERE id = ?", (transfer,)).fetchone()[0]

    async def call_mint(self, operation: str, **data) -> dict:
        request = json.dumps({"operation": operation, "allowedMints": self.allowed_mints, **data}).encode()
        try:
            sub = await asyncio.create_subprocess_exec(
                "node",
                str(self.backend),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return {"status": "pending"}
        try:
            output, _ = await asyncio.wait_for(sub.communicate(request), timeout=45)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if sub.returncode is None:
                try:
                    sub.kill()
                except ProcessLookupError:
                    pass
            await sub.wait()
            raise
        try:
            return json.loads(output) if sub.returncode == 0 else {"status": "pending"}
        except ValueError:
            return {"status": "pending"}

    async def response(self, transfer: str) -> tuple[str | None, bool]:
        """Return reply and whether it was generated by a settlement attempt."""
        row, chunks = self.parts(transfer)
        if row is None:
            return None, False
        if row["receipt"]:
            return row["receipt"], False
        recover = row["preview"] is not None
        if recover:
            preview = json.loads(row["preview"])
        else:
            missing = set(range(1, row["total"] + 1)) - chunks.keys()
            if missing:
                return self.keys.reply(transfer, missing_status(missing)), False
            envelope = "".join(chunks[index] for index in range(1, row["total"] + 1))
            try:
                payment = self.keys.open_payment(transfer, envelope)
            except (InvalidTag, ValueError, TypeError, KeyError, AttributeError):
                # Clear corrupt/injected parts so the complete sender batch can be resent.
                with closing(self.connect()) as db, db:
                    db.execute("DELETE FROM transfers WHERE id = ? AND state = 'collecting'", (transfer,))
                return None, False
            now = int(time.time())
            if not now < payment.expires <= now + 48 * 3600 or payment.amount > self.max_sats:
                return self.result(transfer, "x"), True
            with closing(self.connect()) as db, db:
                db.execute(
                    "UPDATE transfers SET state = 'queued', order_id = ? WHERE id = ? AND state = 'collecting'",
                    (payment.order, transfer),
                )
            prepared = await self.call_mint("prepare", token=payment.token, amount=payment.amount, limit=self.max_sats)
            status = prepared.pop("status")
            if status in ("invalid", "spent"):
                return self.result(transfer, "x"), True
            if status != "ok":
                return self.keys.reply(transfer, "w"), True
            # Persist the exact blinded outputs before sending the irreversible swap.
            with closing(self.connect()) as db, db:
                db.execute(
                    """UPDATE transfers SET state = 'prepared', preview = ?
                        WHERE id = ? AND state = 'queued'""",
                    (json.dumps(prepared), transfer),
                )
                saved = db.execute("SELECT preview, receipt FROM transfers WHERE id = ?", (transfer,)).fetchone()
                if saved["receipt"]:
                    return saved["receipt"], False
                preview = json.loads(saved["preview"])
                recover = preview != prepared
                db.execute("DELETE FROM parts WHERE transfer = ?", (transfer,))

        result = await self.call_mint("complete", preview=preview, recover=recover)
        if result["status"] == "ok":
            return self.result(transfer, f"p{result['amount']}", result["token"], result["amount"]), True
        if result["status"] == "spent":
            # The backend already checked its exact outputs after the mint rejected the swap.
            return self.result(transfer, "x"), True
        return self.keys.reply(transfer, "w"), True
