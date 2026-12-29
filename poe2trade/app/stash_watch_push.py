"""Push notification sender for Sold! events (Android FCM + iOS APNs direct).

Keys are read value-blind from the runtime vault (Ledger Lite / Bitwarden /
OS credential store) and kept strictly in memory. No secret material is ever
persisted to disk, written to logs, or echoed in exceptions.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from urllib.parse import quote

import requests

from poe2trade.app.stash_watch_results import SALE_EVENT, price_text


log = logging.getLogger(__name__)

SOLD_TITLE = "Sold!"
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_FCM_TOKEN_URI = "https://oauth2.googleapis.com/token"
APNS_PROD_HOST = "api.push.apple.com"
APNS_SANDBOX_HOST = "api.sandbox.push.apple.com"


class _RedactedSecret:
    """Wrap secret material so repr/str/formatting can never leak its contents."""

    __slots__ = ("_value",)

    def __init__(self, value):
        self._value = value

    def reveal(self):
        return self._value

    def __repr__(self) -> str:
        return "<RedactedSecret>"

    def __str__(self) -> str:
        return "<redacted>"


class PushDeliveryError(RuntimeError):
    """Sanitized push failure carrying zero credential or token material."""


@dataclass(frozen=True)
class SalePushPayload:
    title: str
    item: str
    price: int | float | None
    currency: str
    body: str


@dataclass(frozen=True)
class ArmPushPayload:
    title: str
    listing_type: str
    body: str


def build_arm_payload(listing_type: str) -> ArmPushPayload:
    if listing_type not in ("merchant", "all"):
        raise ValueError("listing_type must be merchant or all")
    scope_label = "Merchant" if listing_type == "merchant" else "Public"
    return ArmPushPayload(
        title=SOLD_TITLE,
        listing_type=listing_type,
        body=f"{SOLD_TITLE} is on - {scope_label}",
    )


def build_sale_payload(sale: dict) -> SalePushPayload:
    """Project a committed listing_sold event onto the minimal push payload.

    Only the hit itself (title "Sold!", item name, price, currency) may leave
    the desktop through the platform push pipe — never account, league, or stash
    metadata.
    """
    if not isinstance(sale, dict) or sale.get("type") != SALE_EVENT:
        raise ValueError("Push notifications are only sent for listing_sold events")
    before = sale.get("before") or {}
    item = str(before.get("item") or sale.get("listing_id") or "Item").strip() or "Item"
    price = before.get("price")
    currency = str(before.get("currency") or "").strip()
    formatted_price = price_text(price, currency)
    return SalePushPayload(
        title=SOLD_TITLE,
        item=item,
        price=price,
        currency=currency,
        body=f"{item} · {formatted_price}",
    )


def fcm_message_body(push_token: str, payload: SalePushPayload | ArmPushPayload) -> dict:
    if isinstance(payload, ArmPushPayload):
        return {
            "message": {
                "token": push_token,
                "notification": {
                    "title": payload.title,
                    "body": payload.body,
                },
                "data": {
                    "title": payload.title,
                    "body": payload.body,
                    "listing_type": payload.listing_type,
                },
                "android": {
                    "priority": "high",
                },
            }
        }
    price_str = "" if payload.price is None else f"{payload.price:g}" if isinstance(payload.price, float) else str(payload.price)
    return {
        "message": {
            "token": push_token,
            "notification": {
                "title": payload.title,
                "body": payload.body,
            },
            "data": {
                "title": payload.title,
                "item": payload.item,
                "price": price_str,
                "currency": payload.currency,
            },
            "android": {
                "priority": "high",
            },
        }
    }


def apns_message_body(payload: SalePushPayload | ArmPushPayload) -> dict:
    if isinstance(payload, ArmPushPayload):
        return {
            "aps": {
                "alert": {
                    "title": payload.title,
                    "body": payload.body,
                },
                "sound": "default",
            },
            "sold": {
                "title": payload.title,
                "body": payload.body,
                "listing_type": payload.listing_type,
            },
        }
    return {
        "aps": {
            "alert": {
                "title": payload.title,
                "body": payload.body,
            },
            "sound": "default",
        },
        "sold": {
            "title": payload.title,
            "item": payload.item,
            "price": payload.price,
            "currency": payload.currency,
        },
    }


# ---------------------------------------------------------------------------
# Value-blind runtime vault reader (Ledger Lite / Bitwarden / OS keyring)
# ---------------------------------------------------------------------------

def _run_vault_cli(args: list[str], *, env: dict[str, str] | None = None, timeout: float = 5.0) -> str:
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


class VaultKeyReader:
    """Read FCM and APNs signing keys value-blind from the runtime vault.

    Supports Ledger Lite (local HTTP vault API or CLI), Bitwarden Secrets
    Manager (`bws`), Bitwarden Vault CLI (`bw`), and the OS native credential
    store (`keyring`), without ever persisting or logging secret values.
    """

    SERVICE_NAME = "StashSagePush"
    DEFAULT_ITEMS = {
        "fcm": "stashsage-fcm-service-account",
        "apns": "stashsage-apns-key",
        "apns_p8": "stashsage-apns-p8",
        "apns_key_id": "stashsage-apns-key-id",
        "apns_team_id": "stashsage-apns-team-id",
        "apns_topic": "stashsage-apns-topic",
    }

    def __init__(self, *, session: requests.Session | None = None):
        self._session = session

    def _item_name(self, logical_key: str) -> str:
        env_key = f"STASHSAGE_VAULT_{logical_key.upper()}_ITEM"
        return os.environ.get(env_key, "").strip() or self.DEFAULT_ITEMS[logical_key]

    def _read_from_ledger_lite(self, item_name: str) -> str:
        base_url = os.environ.get("LEDGER_LITE_URL", "").strip().rstrip("/")
        token = os.environ.get("LEDGER_LITE_TOKEN", "").strip()
        if base_url and token:
            http = self._session or requests
            try:
                resp = http.get(
                    f"{base_url}/secrets/{quote(item_name, safe='')}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    ctype = resp.headers.get("Content-Type", "")
                    if "json" in ctype.lower():
                        body = resp.json()
                        if isinstance(body, dict):
                            for field in ("value", "secret", "notes", "data"):
                                val = body.get(field)
                                if isinstance(val, str) and val.strip():
                                    return val.strip()
                                if isinstance(val, dict):
                                    return json.dumps(val)
                    elif resp.text.strip():
                        return resp.text.strip()
            except Exception:
                pass
        cli = os.environ.get("LEDGER_LITE_CLI", "").strip() or shutil.which("ledger-lite")
        if cli:
            raw = _run_vault_cli([cli, "get", item_name])
            if raw:
                return raw
        return ""

    def _read_from_bitwarden(self, logical_key: str, item_name: str) -> str:
        bws_token = os.environ.get("BWS_ACCESS_TOKEN", "").strip()
        bws_id = os.environ.get(f"STASHSAGE_{logical_key.upper()}_BWS_ID", "").strip()
        bws_bin = shutil.which("bws")
        if bws_token and bws_id and bws_bin:
            raw = _run_vault_cli([bws_bin, "secret", "get", bws_id, "--output", "json"])
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and isinstance(parsed.get("value"), str):
                        return parsed["value"].strip()
                except ValueError:
                    pass
        bw_session = os.environ.get("BW_SESSION", "").strip()
        bw_bin = shutil.which("bw")
        if bw_session and bw_bin:
            raw = _run_vault_cli([bw_bin, "get", "notes", item_name, "--session", bw_session])
            if raw:
                return raw
        return ""

    def _read_from_os_keyring(self, logical_key: str, item_name: str) -> str:
        try:
            import keyring

            backend = keyring.get_keyring()
            if type(backend).__module__ not in {
                "keyring.backends.Windows",
                "keyring.backends.macOS",
                "keyring.backends.SecretService",
            }:
                return ""
            for key_name in (item_name, logical_key):
                val = backend.get_password(self.SERVICE_NAME, key_name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except Exception:
            return ""
        return ""

    def _read_raw(self, logical_key: str) -> str:
        item_name = self._item_name(logical_key)
        for reader in (
            lambda: self._read_from_ledger_lite(item_name),
            lambda: self._read_from_bitwarden(logical_key, item_name),
            lambda: self._read_from_os_keyring(logical_key, item_name),
        ):
            value = reader()
            if value:
                return value
        return ""

    def __call__(self, target: str) -> _RedactedSecret | None:
        if target == "fcm":
            raw = self._read_raw("fcm")
            if not raw:
                return None
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise PushDeliveryError("Invalid FCM service-account JSON in vault") from exc
            if not isinstance(parsed, dict):
                raise PushDeliveryError("Invalid FCM service-account record in vault")
            return _RedactedSecret(parsed)
        if target == "apns":
            raw = self._read_raw("apns")
            if raw:
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    raise PushDeliveryError("Invalid APNs key metadata in vault") from exc
                if not isinstance(parsed, dict):
                    raise PushDeliveryError("Invalid APNs key record in vault")
                return _RedactedSecret(parsed)
            p8 = self._read_raw("apns_p8")
            key_id = self._read_raw("apns_key_id")
            team_id = self._read_raw("apns_team_id")
            topic = self._read_raw("apns_topic")
            if p8 and key_id and team_id and topic:
                return _RedactedSecret({
                    "private_key": p8,
                    "key_id": key_id,
                    "team_id": team_id,
                    "topic": topic,
                })
            return None
        raise ValueError(f"Unsupported push target: {target}")


# ---------------------------------------------------------------------------
# Pure-Python JWT signing (RS256 for FCM, ES256 for APNs .p8)
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _pem_to_der(pem_text: str) -> bytes:
    lines = [
        line.strip()
        for line in pem_text.strip().splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    if not lines:
        raise PushDeliveryError("Empty key material")
    try:
        return base64.b64decode("".join(lines), validate=True)
    except Exception as exc:
        raise PushDeliveryError("Malformed key encoding") from exc


def _der_read(buf: bytes, offset: int = 0) -> tuple[int, bytes, int]:
    if offset + 2 > len(buf):
        raise PushDeliveryError("Truncated ASN.1 key structure")
    tag = buf[offset]
    length = buf[offset + 1]
    pos = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or pos + count > len(buf):
            raise PushDeliveryError("Invalid ASN.1 length")
        length = int.from_bytes(buf[pos:pos + count], "big")
        pos += count
    end = pos + length
    if end > len(buf):
        raise PushDeliveryError("Truncated ASN.1 element")
    return tag, buf[pos:end], end


def _der_children(seq_bytes: bytes) -> list[tuple[int, bytes]]:
    items: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(seq_bytes):
        tag, body, pos = _der_read(seq_bytes, pos)
        items.append((tag, body))
    return items


def _parse_rsa_private_numbers(key_material) -> tuple[int, int]:
    if isinstance(key_material, dict) and isinstance(key_material.get("n"), int) and isinstance(key_material.get("d"), int):
        return key_material["n"], key_material["d"]
    if not isinstance(key_material, str):
        raise PushDeliveryError("Unsupported RSA key format")
    der = _pem_to_der(key_material)
    tag, body, _ = _der_read(der, 0)
    if tag != 0x30:
        raise PushDeliveryError("Invalid RSA private key container")
    parts = _der_children(body)
    # PKCS#8 PrivateKeyInfo: SEQUENCE(version, AlgorithmIdentifier, OCTET STRING(RSAPrivateKey))
    if len(parts) >= 3 and parts[0][0] == 0x02 and parts[1][0] == 0x30 and parts[2][0] == 0x04:
        inner_tag, inner_body, _ = _der_read(parts[2][1], 0)
        if inner_tag != 0x30:
            raise PushDeliveryError("Invalid PKCS#8 inner RSA key")
        parts = _der_children(inner_body)
    # PKCS#1 RSAPrivateKey: SEQUENCE(version, n, e, d, p, q, dP, dQ, qInv)
    if len(parts) < 4 or any(parts[i][0] != 0x02 for i in range(4)):
        raise PushDeliveryError("Invalid RSA private key fields")
    n = int.from_bytes(parts[1][1], "big")
    d = int.from_bytes(parts[3][1], "big")
    if n <= 0 or d <= 0:
        raise PushDeliveryError("Invalid RSA key parameters")
    return n, d


_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def sign_rs256_jwt(header: dict, claims: dict, private_key) -> str:
    n, d = _parse_rsa_private_numbers(private_key)
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    )
    digest_info = _SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(signing_input.encode("ascii")).digest()
    k = (n.bit_length() + 7) // 8
    pad_len = k - len(digest_info) - 3
    if pad_len < 8:
        raise PushDeliveryError("RSA modulus too short for RS256")
    em = b"\x00\x01" + (b"\xff" * pad_len) + b"\x00" + digest_info
    sig_int = pow(int.from_bytes(em, "big"), d, n)
    return f"{signing_input}.{_b64url(sig_int.to_bytes(k, 'big'))}"


# NIST P-256 (secp256r1) parameters for APNs ES256 JWT signing
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P256_P == 0:
            return None
        lam = ((3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P)) % _P256_P
    else:
        lam = ((y2 - y1) * pow((x2 - x1) % _P256_P, -1, _P256_P)) % _P256_P
    x3 = (lam * lam - x1 - x2) % _P256_P
    y3 = (lam * (x1 - x3) - y1) % _P256_P
    return x3, y3


def _p256_mul(scalar: int, point=_P256_G):
    result = None
    addend = point
    k = scalar
    while k:
        if k & 1:
            result = _p256_add(result, addend)
        addend = _p256_add(addend, addend)
        k >>= 1
    return result


def _parse_p256_private_scalar(key_material) -> int:
    if isinstance(key_material, int):
        d = key_material
    elif isinstance(key_material, dict) and isinstance(key_material.get("d"), int):
        d = key_material["d"]
    elif isinstance(key_material, str):
        der = _pem_to_der(key_material)
        tag, body, _ = _der_read(der, 0)
        if tag != 0x30:
            raise PushDeliveryError("Invalid EC private key container")
        parts = _der_children(body)
        # PKCS#8 PrivateKeyInfo (.p8): SEQUENCE(version, AlgorithmIdentifier, OCTET STRING(ECPrivateKey))
        if len(parts) >= 3 and parts[0][0] == 0x02 and parts[1][0] == 0x30 and parts[2][0] == 0x04:
            inner_tag, inner_body, _ = _der_read(parts[2][1], 0)
            if inner_tag != 0x30:
                raise PushDeliveryError("Invalid PKCS#8 inner EC key")
            parts = _der_children(inner_body)
        # SEC1 ECPrivateKey: SEQUENCE(version=1, OCTET STRING(privateKey), ...)
        if len(parts) < 2 or parts[0][0] != 0x02 or parts[1][0] != 0x04:
            raise PushDeliveryError("Invalid EC private key fields")
        d = int.from_bytes(parts[1][1], "big")
    else:
        raise PushDeliveryError("Unsupported EC key format")
    if not 1 <= d < _P256_N:
        raise PushDeliveryError("EC private scalar out of range")
    return d


def _rfc6979_p256_k(d: int, h1: bytes) -> int:
    x = d.to_bytes(32, "big")
    z = (int.from_bytes(h1, "big") % _P256_N).to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + z, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + z, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < _P256_N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign_es256_jwt(header: dict, claims: dict, private_key) -> str:
    d = _parse_p256_private_scalar(private_key)
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    )
    h1 = hashlib.sha256(signing_input.encode("ascii")).digest()
    z = int.from_bytes(h1, "big") % _P256_N
    nonce = _rfc6979_p256_k(d, h1)
    point = _p256_mul(nonce)
    if point is None:
        raise PushDeliveryError("Invalid ECDSA nonce")
    r = point[0] % _P256_N
    s = (pow(nonce, -1, _P256_N) * (z + r * d)) % _P256_N
    if r == 0 or s == 0:
        raise PushDeliveryError("Invalid ECDSA signature components")
    if s > _P256_N // 2:
        s = _P256_N - s
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{_b64url(raw_sig)}"


# ---------------------------------------------------------------------------
# Minimal HTTP/2 client for APNs direct (/3/device/<token>)
# ---------------------------------------------------------------------------

_H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
_HPACK_STATIC_STATUS = {
    8: 200,
    9: 204,
    10: 206,
    11: 304,
    12: 400,
    13: 404,
    14: 500,
}


def _hpack_encode_int(value: int, prefix_bits: int, high_bits: int) -> bytes:
    limit = (1 << prefix_bits) - 1
    if value < limit:
        return bytes([high_bits | value])
    out = bytearray([high_bits | limit])
    rem = value - limit
    while rem >= 128:
        out.append((rem & 0x7F) | 0x80)
        rem >>= 7
    out.append(rem)
    return bytes(out)


def _hpack_encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _hpack_encode_int(len(raw), 7, 0x00) + raw


def _hpack_encode_headers(headers: list[tuple[str, str]]) -> bytes:
    # Literal Header Field Never Indexed (0x10): preserves sensitive bearer
    # headers without mutating dynamic HPACK table state.
    buf = bytearray()
    for name, value in headers:
        buf.append(0x10)
        buf.extend(_hpack_encode_str(name))
        buf.extend(_hpack_encode_str(value))
    return bytes(buf)


def _hpack_decode_int(block: bytes, pos: int, prefix_bits: int) -> tuple[int, int]:
    limit = (1 << prefix_bits) - 1
    value = block[pos] & limit
    pos += 1
    if value < limit:
        return value, pos
    shift = 0
    while pos < len(block):
        byte = block[pos]
        pos += 1
        value += (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
    raise PushDeliveryError("Truncated HPACK integer")


# RFC 7541 Appendix B Huffman codes for response header decoding (e.g. "200", "400", "410")
_HPACK_HUFFMAN_CODES: tuple[tuple[int, int], ...] = (
    (0x1FF8, 13), (0x7FFFD8, 23), (0xFFFFFE2, 28), (0xFFFFFE3, 28), (0xFFFFFE4, 28), (0xFFFFFE5, 28), (0xFFFFFE6, 28), (0xFFFFFE7, 28),
    (0xFFFFFE8, 28), (0xFFFFEA, 24), (0x3FFFFFFC, 30), (0xFFFFFE9, 28), (0xFFFFFEA, 28), (0x3FFFFFFD, 30), (0xFFFFFEB, 28), (0xFFFFFEC, 28),
    (0xFFFFFED, 28), (0xFFFFFEE, 28), (0xFFFFFEF, 28), (0xFFFFFF0, 28), (0xFFFFFF1, 28), (0xFFFFFF2, 28), (0x3FFFFFFE, 30), (0xFFFFFF3, 28),
    (0xFFFFFF4, 28), (0xFFFFFF5, 28), (0xFFFFFF6, 28), (0xFFFFFF7, 28), (0xFFFFFF8, 28), (0xFFFFFF9, 28), (0xFFFFFFA, 28), (0xFFFFFFB, 28),
    (0x14, 6), (0x3F8, 10), (0x3F9, 10), (0xFFA, 12), (0x1FF9, 13), (0x15, 6), (0xF8, 8), (0x7FA, 11),
    (0x3FA, 10), (0x3FB, 10), (0xF9, 8), (0x7FB, 11), (0xFA, 8), (0x16, 6), (0x17, 6), (0x18, 6),
    (0x0, 5), (0x1, 5), (0x2, 5), (0x19, 6), (0x1A, 6), (0x1B, 6), (0x1C, 6), (0x1D, 6),
    (0x1E, 6), (0x1F, 6), (0x5C, 7), (0xFB, 8), (0x7FFC, 15), (0x20, 6), (0xFFB, 12), (0x3FC, 10),
    (0x1FFA, 13), (0x21, 6), (0x5D, 7), (0x5E, 7), (0x5F, 7), (0x60, 7), (0x61, 7), (0x62, 7),
    (0x63, 7), (0x64, 7), (0x65, 7), (0x66, 7), (0x67, 7), (0x68, 7), (0x69, 7), (0x6A, 7),
    (0x6B, 7), (0x6C, 7), (0x6D, 7), (0x6E, 7), (0x6F, 7), (0x70, 7), (0x71, 7), (0x72, 7),
    (0xFC, 8), (0x73, 7), (0xFD, 8), (0x1FFB, 13), (0x7FFF0, 19), (0x1FFC, 13), (0x3FFC, 14), (0x22, 6),
    (0x7FFD, 15), (0x3, 5), (0x23, 6), (0x4, 5), (0x24, 6), (0x5, 5), (0x25, 6), (0x26, 6),
    (0x27, 6), (0x6, 5), (0x74, 7), (0x75, 7), (0x28, 6), (0x29, 6), (0x2A, 6), (0x7, 5),
    (0x2B, 6), (0x76, 7), (0x2C, 6), (0x8, 5), (0x9, 5), (0x2D, 6), (0x77, 7), (0x78, 7),
    (0x79, 7), (0x7A, 7), (0x7B, 7), (0x7FFE, 15), (0x7FC, 11), (0x3FFD, 14), (0x1FFD, 13), (0xFFFFFFC, 28),
    (0xFFFE6, 20), (0x3FFD2, 22), (0xFFFE7, 20), (0xFFFE8, 20), (0x3FFD3, 22), (0x3FFD4, 22), (0x3FFD5, 22), (0x7FFFD9, 23),
    (0x3FFD6, 22), (0x7FFFDA, 23), (0x7FFFDB, 23), (0x7FFFDC, 23), (0x7FFFDD, 23), (0x7FFFDE, 23), (0xFFFFEB, 24), (0x7FFFDF, 23),
    (0xFFFFEC, 24), (0xFFFFED, 24), (0x3FFD7, 22), (0x7FFFE0, 23), (0xFFFFEE, 24), (0x7FFFE1, 23), (0x7FFFE2, 23), (0x7FFFE3, 23),
    (0x7FFFE4, 23), (0x1FFFDC, 21), (0x3FFD8, 22), (0x7FFFE5, 23), (0x3FFD9, 22), (0x7FFFE6, 23), (0x7FFFE7, 23), (0xFFFFEF, 24),
    (0x3FFDA, 22), (0x1FFFDD, 21), (0xFFFE9, 20), (0x3FFDB, 22), (0x3FFDC, 22), (0x7FFFE8, 23), (0x7FFFE9, 23), (0x1FFFDE, 21),
    (0x7FFFEA, 23), (0x3FFDD, 22), (0x3FFDE, 22), (0xFFFFF0, 24), (0x1FFFDF, 21), (0x3FFDF, 22), (0x7FFFEB, 23), (0x7FFFEC, 23),
    (0x1FFFE0, 21), (0x1FFFE1, 21), (0x3FFE0, 22), (0x1FFFE2, 21), (0x7FFFED, 23), (0x3FFE1, 22), (0x7FFFEE, 23), (0x7FFFEF, 23),
    (0xFFFEA, 20), (0x3FFE2, 22), (0x3FFE3, 22), (0x3FFE4, 22), (0x7FFFF0, 23), (0x3FFE5, 22), (0x3FFE6, 22), (0x7FFFF1, 23),
    (0x3FFE7, 22), (0x7FFFF2, 23), (0x7FFFF3, 23), (0x3FFE8, 22), (0x1FFFE3, 21), (0x3FFE9, 22), (0x1FFFE4, 21), (0x1FFFE5, 21),
    (0x3FFEA, 22), (0x7FFFF4, 23), (0x3FFEB, 22), (0x7FFFF5, 23), (0x3FFEC, 22), (0x7FFFF6, 23), (0x7FFFF7, 23), (0x7FFFF8, 23),
    (0x3FFED, 22), (0x1FFFE6, 21), (0x3FFEE, 22), (0x1FFFE7, 21), (0x3FFEF, 22), (0x7FFFF9, 23), (0x1FFFE8, 21), (0x1FFFE9, 21),
    (0x1FFFEA, 21), (0x7FFFFA, 23), (0x3FFF0, 22), (0x3FFF1, 22), (0xFFFFF1, 24), (0x1FFFEB, 21), (0x3FFF2, 22), (0x1FFFEC, 21),
    (0x3FFF3, 22), (0x7FFFFB, 23), (0x7FFFFC, 23), (0x3FFF4, 22), (0x3FFF5, 22), (0x7FFFFD, 23), (0x7FFFFE, 23), (0xFFFFF2, 24),
    (0x3FFF6, 22), (0x3FFF7, 22), (0x3FFF8, 22), (0x3FFF9, 22), (0x1FFFED, 21), (0x3FFFA, 22), (0x1FFFEE, 21), (0x7FFFFF, 23),
    (0xFFFFF3, 24), (0x3FFFB, 22), (0x1FFFEF, 21), (0xFFFFF4, 24), (0x3FFFC, 22), (0x3FFFD, 22), (0xFFFFF5, 24), (0xFFFFF6, 24),
    (0x1FFFF0, 21), (0x3FFFE, 22), (0x1FFFF1, 21), (0x3FFFF, 22), (0x7FFFFE0, 27), (0xFFFFF7, 24), (0xFFFFF8, 24), (0xFFFFF9, 24),
    (0xFFFFFA, 24), (0x1FFFFE0, 25), (0xFFFFFB, 24), (0xFFFFFC, 24), (0xFFFFFD, 24), (0x1FFFFE1, 25), (0x1FFFFE2, 25), (0x1FFFFE3, 25),
    (0xFFFFFE, 24), (0x1FFFFE4, 25), (0x1FFFFE5, 25), (0x1FFFFE6, 25), (0x1FFFFE7, 25), (0x1FFFFE8, 25), (0x3FFFFE0, 26), (0x1FFFFE9, 25),
)
_HPACK_HUFFMAN_LOOKUP = {(code, bits): sym for sym, (code, bits) in enumerate(_HPACK_HUFFMAN_CODES)}


def _hpack_huffman_decode(data: bytes) -> bytes:
    out = bytearray()
    acc = 0
    bits = 0
    for byte in data:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 5:
            matched = False
            for length in range(5, min(bits, 30) + 1):
                prefix = (acc >> (bits - length)) & ((1 << length) - 1)
                sym = _HPACK_HUFFMAN_LOOKUP.get((prefix, length))
                if sym is not None:
                    out.append(sym)
                    bits -= length
                    acc &= (1 << bits) - 1
                    matched = True
                    break
            if not matched:
                break
    return bytes(out)


def _hpack_decode_str(block: bytes, pos: int) -> tuple[str, int]:
    huffman = bool(block[pos] & 0x80)
    length, pos = _hpack_decode_int(block, pos, 7)
    raw = block[pos:pos + length]
    pos += length
    if huffman:
        raw = _hpack_huffman_decode(raw)
    return raw.decode("utf-8", errors="replace"), pos


def _hpack_decode_status(block: bytes) -> int | None:
    pos = 0
    status: int | None = None
    while pos < len(block):
        first = block[pos]
        if first & 0x80:
            idx, pos = _hpack_decode_int(block, pos, 7)
            if idx in _HPACK_STATIC_STATUS:
                status = _HPACK_STATIC_STATUS[idx]
        elif first & 0x40:
            idx, pos = _hpack_decode_int(block, pos, 6)
            name = ":status" if 8 <= idx <= 14 else ""
            if idx == 0:
                name, pos = _hpack_decode_str(block, pos)
            val, pos = _hpack_decode_str(block, pos)
            if name == ":status" and val.isdigit():
                status = int(val)
        elif (first & 0xE0) == 0x20:
            _, pos = _hpack_decode_int(block, pos, 5)
        else:
            idx, pos = _hpack_decode_int(block, pos, 4)
            name = ":status" if 8 <= idx <= 14 else ""
            if idx == 0:
                name, pos = _hpack_decode_str(block, pos)
            val, pos = _hpack_decode_str(block, pos)
            if name == ":status" and val.isdigit():
                status = int(val)
    return status


def _h2_frame(frame_type: int, flags: int, stream_id: int, payload: bytes = b"") -> bytes:
    length = len(payload)
    header = bytes([(length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF, frame_type, flags]) + struct.pack(">I", stream_id & 0x7FFFFFFF)
    return header + payload


def _recv_exact(sock, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise PushDeliveryError("APNs HTTP/2 connection closed prematurely")
        chunks.extend(chunk)
    return bytes(chunks)


def _h2_exchange_over_socket(sock, host: str, path: str, headers: list[tuple[str, str]], body_bytes: bytes) -> tuple[int, str]:
    request_headers = [
        (":method", "POST"),
        (":scheme", "https"),
        (":path", path),
        (":authority", host),
        *[(k.lower(), v) for k, v in headers],
    ]
    encoded_headers = _hpack_encode_headers(request_headers)
    outbound = (
        _H2_PREFACE
        + _h2_frame(0x04, 0x00, 0)  # empty SETTINGS
        + _h2_frame(0x01, 0x04, 1, encoded_headers)  # HEADERS (END_HEADERS)
        + _h2_frame(0x00, 0x01, 1, body_bytes)  # DATA (END_STREAM)
    )
    sock.sendall(outbound)

    status_code: int | None = None
    header_fragments = bytearray()
    headers_done = False
    response_data = bytearray()

    for _ in range(64):
        hdr = _recv_exact(sock, 9)
        length = (hdr[0] << 16) | (hdr[1] << 8) | hdr[2]
        ftype = hdr[3]
        flags = hdr[4]
        stream_id = struct.unpack(">I", hdr[5:9])[0] & 0x7FFFFFFF
        payload = _recv_exact(sock, length) if length else b""

        if ftype == 0x04 and not (flags & 0x01):  # SETTINGS -> send ACK
            sock.sendall(_h2_frame(0x04, 0x01, 0))
        elif ftype == 0x06 and not (flags & 0x01):  # PING -> send ACK
            sock.sendall(_h2_frame(0x06, 0x01, 0, payload))
        elif stream_id == 1 and ftype == 0x01:  # HEADERS
            pos = 0
            pad_len = payload[0] if (flags & 0x08) else 0
            if flags & 0x08:
                pos += 1
            if flags & 0x20:  # PRIORITY
                pos += 5
            end = len(payload) - pad_len
            header_fragments.extend(payload[pos:max(pos, end)])
            if flags & 0x04:
                headers_done = True
                status_code = _hpack_decode_status(bytes(header_fragments))
            if flags & 0x01:
                break
        elif stream_id == 1 and ftype == 0x09:  # CONTINUATION
            header_fragments.extend(payload)
            if flags & 0x04:
                headers_done = True
                status_code = _hpack_decode_status(bytes(header_fragments))
        elif stream_id == 1 and ftype == 0x00:  # DATA
            pos = 1 if (flags & 0x08) else 0
            pad_len = payload[0] if (flags & 0x08) else 0
            response_data.extend(payload[pos:max(pos, len(payload) - pad_len)])
            if flags & 0x01:
                break
        elif ftype in (0x03, 0x07):  # RST_STREAM or GOAWAY
            if status_code is not None:
                break
            raise PushDeliveryError("APNs reset HTTP/2 stream")

    try:
        sock.sendall(_h2_frame(0x07, 0x00, 0, struct.pack(">II", 1, 0)))
    except OSError:
        pass
    if not headers_done or status_code is None:
        raise PushDeliveryError("APNs returned no HTTP/2 status")
    return status_code, response_data.decode("utf-8", errors="replace")


def apns_http2_post(host: str, path: str, headers: list[tuple[str, str]], body: dict, *, timeout: float = 10.0) -> tuple[int, str]:
    context = ssl.create_default_context()
    context.set_alpn_protocols(["h2"])
    body_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with socket.create_connection((host, 443), timeout=timeout) as raw_sock:
        with context.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            if tls_sock.selected_alpn_protocol() != "h2":
                raise PushDeliveryError("APNs endpoint did not negotiate HTTP/2")
            return _h2_exchange_over_socket(tls_sock, host, path, headers, body_bytes)


# ---------------------------------------------------------------------------
# Platform Senders + Deduplicating Sale Coordinator
# ---------------------------------------------------------------------------

class FcmSender:
    def __init__(self, vault_reader, *, session: requests.Session | None = None, jwt_signer=sign_rs256_jwt, clock=time.time):
        self.vault_reader = vault_reader
        self.session = session if session is not None else requests.Session()
        self.jwt_signer = jwt_signer
        self.clock = clock
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

    def _access_token(self, credentials: dict) -> str:
        now = int(self.clock())
        with self._lock:
            if self._cached_token and now + 60 < self._token_expires_at:
                return self._cached_token
            client_email = str(credentials.get("client_email") or "").strip()
            private_key = credentials.get("private_key")
            token_uri = str(credentials.get("token_uri") or DEFAULT_FCM_TOKEN_URI).strip()
            if not client_email or not private_key or not token_uri:
                raise PushDeliveryError("Incomplete FCM service-account credentials in vault")
            assertion = self.jwt_signer(
                {"alg": "RS256", "typ": "JWT"},
                {
                    "iss": client_email,
                    "scope": FCM_SCOPE,
                    "aud": token_uri,
                    "iat": now,
                    "exp": now + 3600,
                },
                private_key,
            )
            try:
                resp = self.session.post(
                    token_uri,
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": assertion,
                    },
                    timeout=10,
                )
            except requests.RequestException as exc:
                raise PushDeliveryError("FCM OAuth token exchange failed") from exc
            if resp.status_code != 200:
                raise PushDeliveryError(f"FCM OAuth token exchange returned HTTP {resp.status_code}")
            try:
                token_data = resp.json()
            except ValueError as exc:
                raise PushDeliveryError("FCM OAuth token response was not JSON") from exc
            access_token = str(token_data.get("access_token") or "").strip()
            if not access_token:
                raise PushDeliveryError("FCM OAuth token response omitted access_token")
            expires_in = token_data.get("expires_in", 3600)
            ttl = int(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else 3600
            self._cached_token = access_token
            self._token_expires_at = now + ttl
            return access_token

    def send(self, device: dict, payload: SalePushPayload | ArmPushPayload) -> None:
        secret = self.vault_reader("fcm")
        if secret is None:
            raise PushDeliveryError("FCM credentials unavailable in vault")
        credentials = secret.reveal() if isinstance(secret, _RedactedSecret) else secret
        if not isinstance(credentials, dict):
            raise PushDeliveryError("Invalid FCM credentials from vault")
        project_id = str(credentials.get("project_id") or "").strip()
        if not project_id:
            raise PushDeliveryError("FCM service-account credentials missing project_id")
        access_token = self._access_token(credentials)
        url = f"https://fcm.googleapis.com/v1/projects/{quote(project_id, safe='')}/messages:send"
        try:
            resp = self.session.post(
                url,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                json=fcm_message_body(device["push_token"], payload),
                timeout=10,
            )
        except requests.RequestException as exc:
            raise PushDeliveryError("FCM delivery request failed") from exc
        if not 200 <= resp.status_code < 300:
            raise PushDeliveryError(f"FCM returned HTTP {resp.status_code}")


class ApnsSender:
    def __init__(self, vault_reader, *, transport=apns_http2_post, jwt_signer=sign_es256_jwt, clock=time.time):
        self.vault_reader = vault_reader
        self.transport = transport
        self.jwt_signer = jwt_signer
        self.clock = clock
        self._lock = threading.Lock()
        self._cached_jwt: str | None = None
        self._jwt_issued_at: int = 0
        self._jwt_identity: tuple[str, str] | None = None

    def _provider_jwt(self, key_id: str, team_id: str, private_key) -> str:
        now = int(self.clock())
        identity = (key_id, team_id)
        with self._lock:
            # APNs requires reusing provider tokens for at least 20 minutes and
            # refreshing within 60 minutes.
            if self._cached_jwt and self._jwt_identity == identity and now - self._jwt_issued_at < 3000:
                return self._cached_jwt
            token = self.jwt_signer(
                {"alg": "ES256", "kid": key_id},
                {"iss": team_id, "iat": now},
                private_key,
            )
            self._cached_jwt = token
            self._jwt_issued_at = now
            self._jwt_identity = identity
            return token

    def send(self, device: dict, payload: SalePushPayload | ArmPushPayload) -> None:
        secret = self.vault_reader("apns")
        if secret is None:
            raise PushDeliveryError("APNs credentials unavailable in vault")
        credentials = secret.reveal() if isinstance(secret, _RedactedSecret) else secret
        if not isinstance(credentials, dict):
            raise PushDeliveryError("Invalid APNs credentials from vault")
        key_id = str(credentials.get("key_id") or "").strip()
        team_id = str(credentials.get("team_id") or "").strip()
        topic = str(credentials.get("topic") or credentials.get("bundle_id") or "").strip()
        private_key = credentials.get("private_key")
        if not key_id or not team_id or not topic or not private_key:
            raise PushDeliveryError("Incomplete APNs credentials in vault")
        use_sandbox = bool(device.get("sandbox") or credentials.get("sandbox"))
        host = APNS_SANDBOX_HOST if use_sandbox else APNS_PROD_HOST
        provider_jwt = self._provider_jwt(key_id, team_id, private_key)
        path = f"/3/device/{quote(device['push_token'], safe='')}"
        headers = [
            ("authorization", f"bearer {provider_jwt}"),
            ("apns-topic", topic),
            ("apns-push-type", "alert"),
            ("apns-priority", "10"),
            ("content-type", "application/json"),
        ]
        try:
            status_code, _ = self.transport(host, path, headers, apns_message_body(payload))
        except PushDeliveryError:
            raise
        except OSError as exc:
            raise PushDeliveryError("APNs HTTP/2 delivery failed") from exc
        if status_code != 200:
            raise PushDeliveryError(f"APNs returned HTTP {status_code}")


class PushSender:
    """Dispatch each committed listing_sold event once per active device."""

    def __init__(
        self,
        store,
        *,
        vault_reader=None,
        fcm_sender: FcmSender | None = None,
        apns_sender: ApnsSender | None = None,
        clock=time.time,
    ):
        self.store = store
        self.clock = clock
        reader = vault_reader if vault_reader is not None else VaultKeyReader()
        self.fcm = fcm_sender if fcm_sender is not None else FcmSender(reader, clock=clock)
        self.apns = apns_sender if apns_sender is not None else ApnsSender(reader, clock=clock)

    def _deliver(self, delivery_id: int, payload: SalePushPayload | ArmPushPayload) -> list[dict]:
        devices = self.store.active_push_targets()
        outcomes: list[dict] = []
        for device in devices:
            device_id = device["device_id"]
            if not self.store.claim_push_delivery(delivery_id, device_id, self.clock()):
                continue
            platform = device["platform"]
            try:
                if platform == "android":
                    self.fcm.send(device, payload)
                elif platform == "ios":
                    self.apns.send(device, payload)
                else:
                    raise PushDeliveryError(f"Unsupported platform {platform}")
                self.store.finish_push_delivery(delivery_id, device_id, "sent")
                outcomes.append({"device_id": device_id, "platform": platform, "status": "sent"})
            except PushDeliveryError as exc:
                self.store.finish_push_delivery(delivery_id, device_id, "failed", error=str(exc))
                log.warning("Sold! push delivery failed for device %s (%s): %s", device_id, platform, exc)
                outcomes.append({"device_id": device_id, "platform": platform, "status": "failed", "error": str(exc)})
            except Exception:
                self.store.finish_push_delivery(delivery_id, device_id, "failed", error="unexpected push error")
                log.warning("Sold! push delivery failed for device %s (%s)", device_id, platform)
                outcomes.append({"device_id": device_id, "platform": platform, "status": "failed", "error": "unexpected push error"})
        return outcomes

    def notify_sale(self, sale: dict) -> list[dict]:
        if not isinstance(sale, dict) or sale.get("type") != SALE_EVENT:
            return []
        event_id = sale.get("id")
        if isinstance(event_id, bool) or not isinstance(event_id, int):
            return []
        payload = build_sale_payload(sale)
        return self._deliver(event_id, payload)

    def notify_arm(self, watch: dict, *, listing_type: str | None = None) -> list[dict]:
        if not isinstance(watch, dict):
            return []
        session = watch.get("session")
        session_id = session.get("id") if isinstance(session, dict) else watch.get("session_id")
        if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
            return []
        scope = listing_type or (watch.get("settings") or {}).get("listing_type") or watch.get("listing_type")
        if scope not in ("merchant", "all"):
            return []
        payload = build_arm_payload(scope)
        # Negative session IDs stay disjoint from positive events.id rows in push_deliveries.
        return self._deliver(-session_id, payload)
