from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx

import config


class TitanError(RuntimeError):
    pass


@dataclass
class SwapQuote:
    input_amount: int
    output_amount: int
    slippage_bps: int
    provider: str
    instructions: list[dict[str, Any]]
    address_lookup_tables: list[str]


class TitanClient:
    def __init__(self) -> None:
        headers = {"Content-Type": "application/json"}
        if config.TITAN_API_KEY:
            headers["Authorization"] = f"Bearer {config.TITAN_API_KEY}"
            headers["X-API-Key"] = config.TITAN_API_KEY
        self.http = httpx.AsyncClient(timeout=30.0, headers=headers)
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def close(self) -> None:
        await self.http.aclose()

    async def _pace(self) -> None:
        # Public DART endpoint is 1 request/sec.
        async with self._lock:
            wait = 1.15 - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    async def health(self) -> bool:
        await self._pace()
        r = await self.http.get(f"{config.TITAN_BASE}/health")
        return r.status_code == 200 and r.json().get("status") == "ok"

    async def quote(
        self,
        input_mint: str,
        output_mint: str,
        amount: int,
        user_pubkey: str,
        slippage_bps: int,
        compute_unit_price: int | None = None,
    ) -> SwapQuote:
        await self._pace()
        body = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(int(amount)),
            "userPublicKey": user_pubkey,
            "slippageBps": int(slippage_bps),
            "computeUnitPrice": int(
                compute_unit_price
                if compute_unit_price is not None
                else config.DEFAULT_CU_PRICE
            ),
        }
        r = await self.http.post(f"{config.TITAN_BASE}/swap", json=body)
        if r.status_code == 429:
            await asyncio.sleep(2.0)
            await self._pace()
            r = await self.http.post(f"{config.TITAN_BASE}/swap", json=body)
        if r.status_code == 404:
            raise TitanError("Titan found no SOL/USDC route right now")
        if r.status_code >= 400:
            raise TitanError(f"Titan {r.status_code}: {r.text[:240]}")
        data = r.json()
        return SwapQuote(
            input_amount=int(data.get("inputAmount") or amount),
            output_amount=int(data.get("outputAmount") or 0),
            slippage_bps=int(data.get("slippageBps") or slippage_bps),
            provider=str(data.get("provider") or "Titan-DART"),
            instructions=list(data.get("instructions") or []),
            address_lookup_tables=list(data.get("addressLookupTables") or []),
        )
