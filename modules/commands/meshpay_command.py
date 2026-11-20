"""Receive encrypted Cashu payments by MeshCore DM or #meshpay flood."""

import asyncio
from pathlib import Path

from ..meshpay.gateway import Gateway
from ..meshpay.protocol import MAX_AMOUNT, TEST_MINT, is_meshpay_frame, parse_request
from ..models import MeshMessage
from .base_command import BaseCommand

SECTION = "MeshPay_Command"
CHANNEL = "#meshpay"
BATCH_WAIT = 5
MAX_JOBS = 16


class MeshPayCommand(BaseCommand):
    name = "meshpay"
    description = "Receive encrypted MeshPay frames by DM or #meshpay"
    enabled_attr = "enabled"

    def __init__(self, bot):
        super().__init__(bot)
        self.enabled = bot.config.getboolean(SECTION, "enabled", fallback=False)
        self.jobs: dict[str, asyncio.Task] = {}
        self.workers = asyncio.Semaphore(2)
        if not self.enabled:
            return
        try:
            state = Path(bot.config.get(SECTION, "state_dir", fallback="data/meshpay")).expanduser()
            backend_default = Path(__file__).resolve().parents[2] / "meshpay" / "mint" / "backend.mjs"
            backend = Path(bot.config.get(SECTION, "mint_backend", fallback=str(backend_default))).expanduser()
            allowed = bot.config.get(SECTION, "allowed_mints", fallback=TEST_MINT)
            allowed_mints = [item.strip() for item in allowed.split(",") if item.strip()]
            max_sats = bot.config.getint(SECTION, "max_sats", fallback=10_000)
            if not allowed_mints or not 0 < max_sats <= MAX_AMOUNT or not backend.is_file():
                raise ValueError("Invalid mint, payment limit, or backend path")
            self.gateway = Gateway(state, allowed_mints, backend.resolve(), max_sats)
        except (OSError, ValueError, KeyError) as exc:
            self.enabled = False
            self.logger.error("MeshPay startup failed: %s", type(exc).__name__)

    def is_channel_allowed(self, message: MeshMessage) -> bool:
        return self.enabled and (message.is_dm or (message.channel or "").casefold() == CHANNEL)

    async def execute(self, message: MeshMessage) -> bool:
        """Consume only protocol frames. The router passes these before chat logging."""
        if not self.is_channel_allowed(message) or message.capture_sink is not None:
            return False
        text = message.content.strip()
        if not is_meshpay_frame(text):
            return False
        frame = parse_request(text, self.gateway.keys.gateway)
        if frame is None:
            return True
        if self.gateway.collect(frame) and frame.transfer not in self.jobs and len(self.jobs) < MAX_JOBS:
            self.jobs[frame.transfer] = asyncio.create_task(
                self.reply_to_transfer(frame.transfer, message, BATCH_WAIT if frame.index else 0)
            )
        return True

    async def reply_to_transfer(self, transfer: str, message: MeshMessage, delay: int):
        try:
            if delay:
                await asyncio.sleep(delay)
            async with self.workers:
                try:
                    reply, settled = await self.gateway.response(transfer)
                except asyncio.TimeoutError:
                    reply, settled = self.gateway.keys.reply(transfer, "w"), True
            if reply and (settled or self.gateway.claim_reply(transfer)):
                if len(reply) <= self.get_max_message_length(message):
                    await self.send_response(message, reply)
                else:
                    self.logger.warning("MeshPay reply exceeds the radio body limit; shorten the gateway radio name")
        except Exception as exc:
            self.logger.error("MeshPay transfer failed: %s", type(exc).__name__)
        finally:
            self.jobs.pop(transfer, None)
