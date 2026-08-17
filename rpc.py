from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx

import config


class RpcError(RuntimeError):
    pass


class SolanaRpc:
    def __init__(self, url: str | None = None) -> None:
        self.url = url or config.SOLANA_RPC
        self._id = 0
        self.http = httpx.AsyncClient(timeout=40.0)

    async def close(self) -> None:
        await self.http.aclose()

    async def call(self, method: str, params: list[Any]) -> Any:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        r = await self.http.post(self.url, json=payload)
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            err = data["error"]
            raise RpcError(f"{err.get('code')}: {err.get('message')}")
        return data.get("result")

    async def get_balance_sol(self, pubkey: str) -> float:
        res = await self.call("getBalance", [pubkey, {"commitment": "confirmed"}])
        return int(res["value"]) / 1_000_000_000

    async def get_usdc(self, owner: str) -> float:
        res = await self.call(
            "getTokenAccountsByOwner",
            [owner, {"mint": config.USDC_MINT}, {"encoding": "jsonParsed"}],
        )
        total = 0.0
        for acc in res.get("value") or []:
            info = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(info.get("uiAmount") or 0)
        return total

    async def latest_blockhash(self) -> str:
        res = await self.call("getLatestBlockhash", [{"commitment": "confirmed"}])
        return res["value"]["blockhash"]

    async def account_data(self, pubkey: str) -> bytes | None:
        res = await self.call("getAccountInfo", [pubkey, {"encoding": "base64"}])
        value = res.get("value")
        if not value:
            return None
        blob, _enc = value["data"]
        return base64.b64decode(blob)

    async def send_tx(self, raw: bytes) -> str:
        b64 = base64.b64encode(raw).decode()
        return await self.call(
            "sendTransaction",
            [
                b64,
                {
                    "encoding": "base64",
                    "skipPreflight": False,
                    "preflightCommitment": "confirmed",
                    "maxRetries": 3,
                },
            ],
        )

    async def confirm(self, sig: str, timeout: float = 60.0) -> bool:
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            res = await self.call(
                "getSignatureStatuses",
                [[sig], {"searchTransactionHistory": True}],
            )
            st = (res.get("value") or [None])[0]
            if st:
                if st.get("err"):
                    raise RpcError(f"tx failed: {json.dumps(st['err'])}")
                conf = st.get("confirmationStatus")
                if conf in ("confirmed", "finalized"):
                    return True
            await asyncio.sleep(1.2)
        raise RpcError("transaction confirmation timed out")
