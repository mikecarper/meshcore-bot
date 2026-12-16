"""Version 1 wire format shared with the offline phone app."""

import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAX_PARTS = 48
PART_SIZE = 84
MAX_AMOUNT = 1_000_000_000
TEST_MINT = "https://testnut.cashu.space"
ORDER = re.compile(r"[A-Za-z0-9_-]{1,40}")
TOKEN = re.compile(r"cashu[AB][A-Za-z0-9_+/=-]+")
WIRE_ID = re.compile(r"[A-Za-z0-9_-]{16}")
WIRE_CHUNK = re.compile(rf"[A-Za-z0-9_-]{{1,{PART_SIZE}}}")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


@dataclass(frozen=True)
class Payment:
    order: str
    amount: int
    token: str
    expires: int


@dataclass(frozen=True)
class Frame:
    transfer: str
    index: int | None = None
    total: int | None = None
    chunk: str | None = None


def is_meshpay_frame(text: str) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(("mp1 p ", "mp1 q ", "mp1 r "))


def parse_request(text: str, gateway: str) -> Frame | None:
    fields = text.strip().split()
    if len(fields) < 4 or fields[0] != "mp1" or fields[2] != gateway or not WIRE_ID.fullmatch(fields[3]):
        return None
    if len(fields) == 4 and fields[1] == "q":
        return Frame(fields[3])
    if len(fields) != 6 or fields[1] != "p" or not WIRE_CHUNK.fullmatch(fields[5]):
        return None
    numbers = re.fullmatch(r"([1-9][0-9]?)/([1-9][0-9]?)", fields[4])
    if not numbers:
        return None
    index, total = map(int, numbers.groups())
    if not 1 <= index <= total <= MAX_PARTS or (index < total and len(fields[5]) != PART_SIZE):
        return None
    return Frame(fields[3], index, total, fields[5])


class GatewayKeys:
    def __init__(self, path: Path):
        keys = json.loads(path.read_text(encoding="ascii"))
        self.exchange = ec.derive_private_key(int(keys["exchange"], 16), ec.SECP256R1())
        self.receipts = ec.derive_private_key(int(keys["receipts"], 16), ec.SECP256R1())
        self.exchange_public = public_bytes(self.exchange)
        self.receipt_public = public_bytes(self.receipts)
        self.gateway = b64(hashlib.sha256(self.exchange_public + self.receipt_public).digest()[:6])

    @classmethod
    def create(cls, path: Path) -> "GatewayKeys":
        keys = {
            name: format(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value, "064x")
            for name in ("exchange", "receipts")
        }
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as stream:
            json.dump(keys, stream)
            stream.flush()
            os.fsync(stream.fileno())
        return cls(path)

    def card(self, contact: str, is_test: bool) -> str:
        return "meshpay1:" + b64(
            json.dumps(
                {
                    "gateway": self.gateway,
                    "contact": contact,
                    "exchange": b64(self.exchange_public),
                    "receipts": b64(self.receipt_public),
                    "test": is_test,
                },
                separators=(",", ":"),
            ).encode()
        )

    def open_payment(self, transfer: str, envelope: str) -> Payment:
        raw = unb64(envelope)
        ephemeral = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw[:65])
        shared = self.exchange.exchange(ec.ECDH(), ephemeral)
        aad = f"meshpay-v1 {self.gateway} {transfer}".encode("ascii")
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=unb64(transfer), info=aad).derive(shared)
        payload = json.loads(AESGCM(key).decrypt(raw[65:77], raw[77:], aad))
        amount = payload["amount"]
        order = payload["order"]
        token = payload["token"]
        expires = payload["expires"]
        if (
            type(amount) is not int
            or not 0 < amount <= MAX_AMOUNT
            or not isinstance(order, str)
            or not ORDER.fullmatch(order)
            or not isinstance(token, str)
            or not TOKEN.fullmatch(token)
            or type(expires) is not int
        ):
            raise ValueError("Invalid payment")
        return Payment(order, amount, token, expires)

    def reply(self, transfer: str, status: str, order: str | None = None) -> str:
        body = f"mp1 r {transfer} {status}"
        if status.startswith("p") and not order:
            raise ValueError("A paid receipt must bind the order ID")
        signed = f"{body} {order}" if status.startswith("p") else body
        signature = self.receipts.sign(signed.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(signature)
        return f"{body} {b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def missing_status(missing: set[int]) -> str:
    mask = bytearray(MAX_PARTS // 8)
    for index in missing:
        mask[(index - 1) // 8] |= 1 << ((index - 1) % 8)
    return "m" + b64(bytes(mask))
