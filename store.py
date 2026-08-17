from __future__ import annotations

import base64
import hashlib
import json
import threading
from dataclasses import asdict, dataclass, field
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

import config

STATE_PATH = config.DATA_DIR / "state.json"
SECRET_PATH = config.DATA_DIR / ".secret"

_lock = threading.Lock()


def _fernet() -> Fernet:
    raw = config.WALLET_SECRET
    if raw:
        try:
            return Fernet(raw.encode() if isinstance(raw, str) else raw)
        except (ValueError, InvalidToken):
            digest = hashlib.sha256(raw.encode()).digest()
            return Fernet(base64.urlsafe_b64encode(digest))
    if SECRET_PATH.exists():
        return Fernet(SECRET_PATH.read_bytes().strip())
    key = Fernet.generate_key()
    SECRET_PATH.write_bytes(key)
    try:
        SECRET_PATH.chmod(0o600)
    except OSError:
        pass
    return Fernet(key)


FERNET = _fernet()


def encrypt_secret(secret: bytes) -> str:
    return FERNET.encrypt(secret).decode()


def decrypt_secret(token: str) -> bytes:
    return FERNET.decrypt(token.encode())


@dataclass
class UserState:
    user_id: int
    pubkey: str = ""
    enc_secret: str = ""
    target_volume: float = 0.0
    volume_done: float = 0.0
    trade_size: float = config.DEFAULT_TRADE_SIZE_USDC
    slippage_bps: int = config.DEFAULT_SLIPPAGE_BPS
    delay_sec: float = config.DEFAULT_DELAY_SEC
    mode: str = config.DEFAULT_MODE
    min_edge_bps: int = config.DEFAULT_MIN_EDGE_BPS
    min_profit_bps: int = config.DEFAULT_MIN_PROFIT_BPS
    max_impact_bps: int = config.DEFAULT_MAX_IMPACT_BPS
    compute_unit_price: int = config.DEFAULT_CU_PRICE
    running: bool = False
    trades: int = 0
    buys: int = 0
    sells: int = 0
    skipped: int = 0
    last_side: str = ""
    last_sig: str = ""
    last_error: str = ""
    last_skip: str = ""
    last_price: float = 0.0
    cost_basis: float = 0.0
    inventory_sol: float = 0.0
    realized_pnl: float = 0.0
    session_sol: float = 0.0
    session_usdc: float = 0.0
    session_price: float = 0.0
    need_snapshot: bool = False
    started_at: float = 0.0
    awaiting: str = ""
    volume_history: list[dict[str, Any]] = field(default_factory=list)

    def mode_label(self) -> str:
        return config.MODE_LABEL.get(self.mode, self.mode)

    def has_wallet(self) -> bool:
        return bool(self.enc_secret and self.pubkey)

    def progress_pct(self) -> float:
        if self.target_volume <= 0:
            return 0.0
        return min(100.0, self.volume_done / self.target_volume * 100.0)

    def short_wallet(self) -> str:
        if not self.pubkey:
            return "not set"
        return f"{self.pubkey[:4]}…{self.pubkey[-4:]}"


_state: dict[str, Any] = {"owner_id": None, "users": {}}


def _load() -> None:
    global _state
    if not STATE_PATH.exists():
        return
    try:
        _state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        _state.setdefault("owner_id", None)
        _state.setdefault("users", {})
    except (OSError, json.JSONDecodeError):
        _state = {"owner_id": None, "users": {}}


def _save() -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


_load()


def owner_id() -> int | None:
    return _state.get("owner_id")


def claim_owner(uid: int) -> int:
    with _lock:
        if _state.get("owner_id") is None:
            _state["owner_id"] = uid
            _save()
        return int(_state["owner_id"])


def get(uid: int) -> UserState:
    with _lock:
        raw = _state["users"].get(str(uid)) or {}
        raw["user_id"] = uid
        raw.setdefault("volume_history", [])
        return UserState(**{k: v for k, v in raw.items() if k in UserState.__dataclass_fields__})


def save(user: UserState) -> None:
    with _lock:
        data = asdict(user)
        # Keep last 40 fills only.
        data["volume_history"] = (data.get("volume_history") or [])[-40:]
        _state["users"][str(user.user_id)] = data
        _save()


def update(uid: int, **fields: Any) -> UserState:
    user = get(uid)
    for k, v in fields.items():
        setattr(user, k, v)
    save(user)
    return user


def add_fill(
    uid: int,
    usdc: float,
    side: str,
    sig: str,
    price: float,
    sol_qty: float,
) -> UserState:
    user = get(uid)
    user.volume_done = round(user.volume_done + max(0.0, usdc), 6)
    user.trades += 1
    pnl = 0.0
    if side == "buy":
        user.buys += 1
        old = user.inventory_sol * user.cost_basis
        user.inventory_sol = max(0.0, user.inventory_sol) + max(0.0, sol_qty)
        if user.inventory_sol > 0:
            user.cost_basis = (old + usdc) / user.inventory_sol
    else:
        user.sells += 1
        sold = min(sol_qty, user.inventory_sol) if user.inventory_sol > 0 else sol_qty
        if user.cost_basis > 0 and sold > 0:
            pnl = usdc - user.cost_basis * sold
            user.realized_pnl = round(user.realized_pnl + pnl, 6)
        user.inventory_sol = max(0.0, user.inventory_sol - sol_qty)
        if user.inventory_sol < 1e-8:
            user.inventory_sol = 0.0
    user.last_side = side
    user.last_sig = sig
    user.last_error = ""
    user.last_skip = ""
    user.skipped = 0
    if price > 0:
        user.last_price = price
    user.volume_history.append(
        {
            "side": side,
            "usdc": round(usdc, 6),
            "sol": round(sol_qty, 9),
            "sig": sig,
            "price": price,
            "pnl": round(pnl, 6),
        }
    )
    save(user)
    return user


def set_wallet(uid: int, pubkey: str, secret: bytes) -> UserState:
    return update(uid, pubkey=pubkey, enc_secret=encrypt_secret(secret), last_error="")


def clear_wallet(uid: int) -> UserState:
    user = update(uid, pubkey="", enc_secret="", running=False, awaiting="")
    return user


def secret_bytes(user: UserState) -> bytes:
    if not user.enc_secret:
        raise ValueError("no wallet saved")
    return decrypt_secret(user.enc_secret)


def clear_running() -> None:
    with _lock:
        for raw in _state["users"].values():
            raw["running"] = False
        _save()
