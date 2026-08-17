from __future__ import annotations

import json
import re
from solders.address_lookup_table_account import AddressLookupTableAccount
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from rpc import SolanaRpc
from titan import SwapQuote

# Address lookup table metadata is 56 bytes; addresses follow as 32-byte pubkeys.
_ALT_META = 56


def parse_secret(raw: str) -> Keypair:
    text = (raw or "").strip()
    if not text:
        raise ValueError("empty key")

    if text.startswith("["):
        arr = json.loads(text)
        if not isinstance(arr, list) or not arr:
            raise ValueError("invalid JSON secret key")
        return Keypair.from_bytes(bytes(int(x) & 0xFF for x in arr))

    hexish = re.sub(r"^0x", "", text, flags=re.I)
    if re.fullmatch(r"[0-9a-fA-F]+", hexish) and len(hexish) in (64, 128):
        data = bytes.fromhex(hexish)
        if len(data) == 32:
            return Keypair.from_seed(data)
        return Keypair.from_bytes(data)

    # Base58: 32-byte seed or 64-byte secret key.
    try:
        return Keypair.from_base58_string(text)
    except Exception:
        pass
    try:
        raw_bytes = _b58decode(text)
    except Exception as exc:
        raise ValueError("could not read that wallet key") from exc
    if len(raw_bytes) == 32:
        return Keypair.from_seed(raw_bytes)
    if len(raw_bytes) == 64:
        return Keypair.from_bytes(raw_bytes)
    raise ValueError("wallet key must be base58, hex, or a JSON byte array")


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    pad = 0
    for ch in s:
        if ch == "1":
            pad += 1
        else:
            break
    return b"\x00" * pad + raw


def keypair_from_secret(secret: bytes) -> Keypair:
    if len(secret) == 32:
        return Keypair.from_seed(secret)
    return Keypair.from_bytes(secret)


def secret_bytes(kp: Keypair) -> bytes:
    return bytes(kp)


def _ix(raw: dict) -> Instruction:
    accounts = [
        AccountMeta(
            pubkey=Pubkey.from_string(a["pubkey"]),
            is_signer=bool(a.get("isSigner") or a.get("is_signer")),
            is_writable=bool(a.get("isWritable") or a.get("is_writable")),
        )
        for a in (raw.get("accounts") or [])
    ]
    import base64

    return Instruction(
        Pubkey.from_string(raw["programId"]),
        base64.b64decode(raw["data"]),
        accounts,
    )


def _parse_alt(key: Pubkey, data: bytes) -> AddressLookupTableAccount:
    addrs: list[Pubkey] = []
    off = _ALT_META
    while off + 32 <= len(data):
        addrs.append(Pubkey.from_bytes(data[off : off + 32]))
        off += 32
    return AddressLookupTableAccount(key, addrs)


async def build_and_sign(
    rpc: SolanaRpc,
    kp: Keypair,
    quote: SwapQuote,
) -> VersionedTransaction:
    ixs = [_ix(raw) for raw in quote.instructions]
    alts: list[AddressLookupTableAccount] = []
    for key in quote.address_lookup_tables:
        blob = await rpc.account_data(key)
        if blob:
            alts.append(_parse_alt(Pubkey.from_string(key), blob))

    blockhash = Hash.from_string(await rpc.latest_blockhash())
    try:
        msg = MessageV0.try_compile(kp.pubkey(), ixs, alts, blockhash)
    except Exception:
        msg = MessageV0.try_compile(kp.pubkey(), ixs, [], blockhash)
    return VersionedTransaction(msg, [kp])


def short_sig(sig: str) -> str:
    if not sig:
        return "—"
    return f"{sig[:8]}…{sig[-6:]}"
