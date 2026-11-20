import json
import shutil
import subprocess
from pathlib import Path

import pytest

from modules.meshpay.gateway import Gateway
from modules.meshpay.protocol import TEST_MINT, Frame, GatewayKeys, parse_request

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "meshpay" / "mint" / "backend.mjs"
TEST_TOKEN = "cashuB" + "A" * 250

NODE = shutil.which("node")
NODE_VERSION = subprocess.run([NODE, "-v"], capture_output=True, text=True, check=True).stdout if NODE else "v0.0.0"
pytestmark = pytest.mark.skipif(
    tuple(map(int, NODE_VERSION.strip().lstrip("v").split(".")[:2])) < (22, 4),
    reason="The MeshPay browser protocol test requires Node.js 22.4 or later",
)


def phone(script, data):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, json.dumps(data)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def packets_for(keys):
    return phone(
        """
        import { preparePayment, readCard } from './meshpay/web/protocol.js';
        const [card, token] = JSON.parse(process.argv[1]);
        const draft = await preparePayment(await readCard(card), 'sale-7', 42, token, 'flood');
        console.log(JSON.stringify(draft));
        """,
        [keys.card("MeshPay", True), TEST_TOKEN],
    )


def check_reply(keys, draft, response):
    return phone(
        """
        import { verifyReply, readCard } from './meshpay/web/protocol.js';
        const [card, draft, reply] = JSON.parse(process.argv[1]);
        try {
          console.log(JSON.stringify(await verifyReply(await readCard(card), draft, 'MeshPay: ' + reply)));
        } catch (error) {
          console.log(JSON.stringify({ error: error.message }));
        }
        """,
        [keys.card("MeshPay", True), draft, response],
    )


async def test_encrypted_parts_missing_recovery_and_receipt(tmp_path, monkeypatch):
    keys = GatewayKeys.create(tmp_path / "keys.json")
    draft = packets_for(keys)
    frames = [parse_request(packet, keys.gateway) for packet in draft["packets"]]
    assert len(frames) >= 3
    assert all(frame is not None for frame in frames)
    assert all(len(packet) <= 123 and "cashuB" not in packet for packet in draft["packets"])

    transfer = draft["id"]
    gateway = Gateway(tmp_path, [TEST_MINT], BACKEND, 1000)

    for index, frame in reversed(list(enumerate(frames))):
        if index != 1:
            gateway.collect(frame)
    assert gateway.collect(Frame(transfer))
    reply, settled = await gateway.response(transfer)
    assert not settled
    assert check_reply(keys, draft, reply)["missing"] == [1]
    assert gateway.collect(frames[1])

    calls = []

    async def mint(operation, **data):
        calls.append(operation)
        if operation == "prepare":
            assert data == {"token": TEST_TOKEN, "amount": 42, "limit": 1000}
            return {"status": "ok", "mint": TEST_MINT, "swap": {}, "net": 42}
        assert not data["recover"]
        assert gateway.parts(transfer)[0]["preview"]
        return {"status": "pending"}

    monkeypatch.setattr(gateway, "call_mint", mint)
    reply, attempted = await gateway.response(transfer)
    assert attempted
    assert check_reply(keys, draft, reply)["state"] == "pending"

    restarted = Gateway(tmp_path, [TEST_MINT], BACKEND, 1000)

    async def restore(operation, **data):
        calls.append(operation)
        assert operation == "complete"
        assert data["recover"]
        return {"status": "ok", "token": "cashuBtest", "amount": 42}

    monkeypatch.setattr(restarted, "call_mint", restore)
    reply, settled = await restarted.response(transfer)
    assert settled
    assert check_reply(keys, draft, reply)["state"] == "paid"
    assert "signature" in check_reply(keys, {**draft, "order": "different-order"}, reply)["error"]
    assert "signature" in check_reply(keys, draft, reply.replace(" p42 ", " p43 "))["error"]
    assert restarted.parts(transfer)[0]["cashu_token"] == "cashuBtest"
    assert await restarted.response(transfer) == (reply, False)
    assert calls == ["prepare", "complete", "complete"]


async def test_corrupt_batch_is_cleared_for_resend(tmp_path):
    keys = GatewayKeys.create(tmp_path / "keys.json")
    draft = packets_for(keys)
    gateway = Gateway(tmp_path, [TEST_MINT], BACKEND, 1000)
    for packet in draft["packets"][:-1]:
        gateway.collect(parse_request(packet, keys.gateway))
    last = parse_request(draft["packets"][-1], keys.gateway)
    changed = ("A" if last.chunk[0] != "A" else "B") + last.chunk[1:]
    assert gateway.collect(Frame(last.transfer, last.index, last.total, changed))
    assert await gateway.response(draft["id"]) == (None, False)
    assert not gateway.collect(Frame(draft["id"]))


async def test_gateway_routes_dm_and_flood_replies(tmp_path, monkeypatch):
    from configparser import ConfigParser
    from logging import getLogger
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from modules.commands import meshpay_command
    from modules.models import MeshMessage

    keys = GatewayKeys.create(tmp_path / "keys.json")
    config = ConfigParser()
    config["MeshPay_Command"] = {"enabled": "true", "state_dir": str(tmp_path)}
    send_response = AsyncMock(return_value=True)
    bot = SimpleNamespace(
        config=config, logger=getLogger("MeshPayTest"), command_manager=SimpleNamespace(send_response=send_response)
    )
    monkeypatch.setattr(meshpay_command, "BATCH_WAIT", 0)
    command = meshpay_command.MeshPayCommand(bot)
    assert command.enabled
    draft = packets_for(keys)
    frames = draft["packets"]
    target = MeshMessage(frames[0], channel="#unrelated")
    assert not await command.execute(target)
    assert not command.gateway.collect(Frame(draft["id"]))

    async def mint(operation, **data):
        if operation == "prepare":
            return {"status": "ok", "mint": TEST_MINT, "swap": {}, "net": 42}
        return {"status": "ok", "token": "cashuBtest", "amount": 42}

    monkeypatch.setattr(command.gateway, "call_mint", mint)
    for frame in frames[:-1]:
        await command.execute(MeshMessage(frame, is_dm=True, sender_pubkey="11" * 32))
    assert not command.jobs
    flood = MeshMessage(frames[-1], channel="#meshpay", reply_scope="#west")
    assert await command.execute(flood)
    await command.jobs[draft["id"]]
    destination, receipt = send_response.await_args.args
    assert destination is flood
    assert check_reply(keys, draft, receipt)["amount"] == 42

    dm = MeshMessage(f"mp1 q {keys.gateway} {draft['id']}", is_dm=True, sender_pubkey="11" * 32)
    assert await command.execute(dm)
    await command.jobs[draft["id"]]
    assert send_response.await_args.args == (dm, receipt)
