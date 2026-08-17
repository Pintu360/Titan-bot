from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()

# Comma-separated Telegram user IDs. Empty = lock to the first person who /start.
ALLOWED_USER_IDS: set[int] = set()
for part in (os.getenv("ALLOWED_USER_IDS") or "").split(","):
    part = part.strip()
    if part.isdigit():
        ALLOWED_USER_IDS.add(int(part))

SOLANA_RPC = (os.getenv("SOLANA_RPC") or "https://api.mainnet-beta.solana.com").strip()
TITAN_BASE = (os.getenv("TITAN_BASE") or "https://api.titan.exchange/dart").rstrip("/")
TITAN_API_KEY = (os.getenv("TITAN_API_KEY") or "").strip()
WALLET_SECRET = (os.getenv("WALLET_SECRET") or "").strip()

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_DECIMALS = 9
USDC_DECIMALS = 6

# Leave this much SOL for fees / rent.
GAS_RESERVE_SOL = float(os.getenv("GAS_RESERVE_SOL") or "0.02")
DEFAULT_TRADE_SIZE_USDC = float(os.getenv("DEFAULT_TRADE_SIZE_USDC") or "10")
DEFAULT_SLIPPAGE_BPS = int(os.getenv("DEFAULT_SLIPPAGE_BPS") or "25")
DEFAULT_DELAY_SEC = float(os.getenv("DEFAULT_DELAY_SEC") or "2")
DEFAULT_MODE = (os.getenv("DEFAULT_MODE") or "profit").strip().lower()
DEFAULT_MIN_EDGE_BPS = int(os.getenv("DEFAULT_MIN_EDGE_BPS") or "6")
DEFAULT_MIN_PROFIT_BPS = int(os.getenv("DEFAULT_MIN_PROFIT_BPS") or "4")
DEFAULT_MAX_IMPACT_BPS = int(os.getenv("DEFAULT_MAX_IMPACT_BPS") or "12")
DEFAULT_CU_PRICE = int(os.getenv("DEFAULT_CU_PRICE") or "4000")
TITAN_FEE_BPS = 1
MIN_TRADE_USDC = 0.5
RELAX_AFTER_SKIPS = 25
PAIR = "SOL/USDC"
EXPLORER = "https://solscan.io/tx/"

MODES = ("profit", "balanced", "volume")
MODE_LABEL = {
    "profit": "Profit — wait for an edge, then close green",
    "balanced": "Balanced — cheap fills, never close at a loss",
    "volume": "Volume — cheapest Titan quote, still skip fat ones",
}
