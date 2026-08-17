from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config
from titan import TitanClient


async def main() -> int:
    print("Titan SOL/USDC bot — setup check")
    print(f"  pair        {config.PAIR}")
    print(f"  titan       {config.TITAN_BASE}")
    print(f"  rpc         {config.SOLANA_RPC}")
    token = bool(config.TELEGRAM_BOT_TOKEN)
    print(f"  bot token   {'set' if token else 'MISSING — put TELEGRAM_BOT_TOKEN in .env'}")
    print(
        f"  allow list  {', '.join(map(str, sorted(config.ALLOWED_USER_IDS))) or 'empty (first /start becomes owner)'}"
    )
    client = TitanClient()
    try:
        ok = await client.health()
        print(f"  titan ping  {'ok' if ok else 'FAILED'}")
    except Exception as exc:  # noqa: BLE001
        print(f"  titan ping  FAILED ({exc})")
        ok = False
    finally:
        await client.close()
    return 0 if token and ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
