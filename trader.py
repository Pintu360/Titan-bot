from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

import config
import store
from rpc import RpcError, SolanaRpc
from titan import TitanClient, TitanError
from wallet import build_and_sign, keypair_from_secret

log = logging.getLogger("trader")

Notify = Callable[[int, str], Awaitable[None]]


class SkipQuote(Exception):
    """Quote exists but fails the fee / profit gate. Not a hard error."""


class TradeEngine:
    def __init__(self, rpc: SolanaRpc, titan: TitanClient, notify: Notify) -> None:
        self.rpc = rpc
        self.titan = titan
        self.notify = notify
        self.tasks: dict[int, asyncio.Task[None]] = {}

    def is_running(self, uid: int) -> bool:
        t = self.tasks.get(uid)
        return bool(t and not t.done())

    def start(self, uid: int) -> bool:
        if self.is_running(uid):
            return False
        store.update(
            uid,
            running=True,
            started_at=time.time(),
            last_error="",
            last_skip="",
            skipped=0,
            need_snapshot=True,
        )
        self.tasks[uid] = asyncio.create_task(self._run(uid), name=f"trade-{uid}")
        return True

    def stop(self, uid: int) -> None:
        store.update(uid, running=False)
        t = self.tasks.get(uid)
        if t and not t.done():
            t.cancel()

    async def _run(self, uid: int) -> None:
        try:
            while True:
                user = store.get(uid)
                if not user.running:
                    break
                if user.target_volume <= 0:
                    await self.notify(uid, "Set a target volume before starting.")
                    break
                if user.volume_done >= user.target_volume:
                    await self.notify(
                        uid,
                        f"Target reached.\n"
                        f"Volume done: ${user.volume_done:,.2f} / ${user.target_volume:,.2f}\n"
                        f"Realized PnL: ${user.realized_pnl:+,.4f}",
                    )
                    break
                try:
                    await self._one_swap(uid)
                except asyncio.CancelledError:
                    raise
                except SkipQuote as exc:
                    user = store.get(uid)
                    skipped = user.skipped + 1
                    store.update(uid, skipped=skipped, last_skip=str(exc)[:200])
                    log.info("user %s skip #%s: %s", uid, skipped, exc)
                    if skipped % 10 == 0:
                        await self.notify(
                            uid,
                            f"Waiting for a cheaper / greener quote ({skipped} skips).\n{exc}",
                        )
                    await asyncio.sleep(max(1.2, store.get(uid).delay_sec))
                    continue
                except (TitanError, RpcError, ValueError) as exc:
                    log.warning("user %s trade error: %s", uid, exc)
                    store.update(uid, last_error=str(exc)[:240])
                    await self.notify(uid, f"Trade error: {exc}")
                    await asyncio.sleep(max(3.0, store.get(uid).delay_sec))
                except Exception as exc:  # noqa: BLE001
                    log.exception("user %s unexpected", uid)
                    store.update(uid, last_error=str(exc)[:240])
                    await self.notify(uid, f"Unexpected error: {exc}")
                    await asyncio.sleep(5.0)

                user = store.get(uid)
                await asyncio.sleep(max(1.2, user.delay_sec))
        except asyncio.CancelledError:
            log.info("user %s stopped", uid)
        finally:
            store.update(uid, running=False)

    async def _one_swap(self, uid: int) -> None:
        user = store.get(uid)
        if not user.has_wallet():
            raise ValueError("no wallet saved")

        kp = keypair_from_secret(store.secret_bytes(user))
        owner = str(kp.pubkey())
        sol = await self.rpc.get_balance_sol(owner)
        usdc = await self.rpc.get_usdc(owner)
        spendable_sol = max(0.0, sol - config.GAS_RESERVE_SOL)
        mid = await self._spot_price() or user.last_price or user.session_price

        if user.need_snapshot:
            basis = user.cost_basis if user.cost_basis > 0 else mid
            inv = user.inventory_sol if user.inventory_sol > 0 else spendable_sol
            store.update(
                uid,
                need_snapshot=False,
                session_sol=sol,
                session_usdc=usdc,
                session_price=mid,
                cost_basis=basis if inv > 0 else user.cost_basis,
                inventory_sol=inv if user.inventory_sol <= 0 and spendable_sol > 0 else user.inventory_sol,
            )
            user = store.get(uid)

        side, in_mint, out_mint, raw_amount, notional = self._pick_side(
            user, spendable_sol, usdc, mid
        )
        if raw_amount <= 0 or notional < config.MIN_TRADE_USDC:
            raise ValueError(
                f"Not enough balance to trade. SOL={sol:.4f} (keep "
                f"{config.GAS_RESERVE_SOL} for fees) USDC={usdc:.2f}"
            )

        quote = await self.titan.quote(
            in_mint,
            out_mint,
            raw_amount,
            owner,
            user.slippage_bps,
            user.compute_unit_price,
        )
        if quote.output_amount <= 0:
            raise TitanError("Titan returned a zero output quote")

        fill = self._fill_from_quote(side, quote, mid)
        self._gate_side(user, side, fill, mid)

        tx = await build_and_sign(self.rpc, kp, quote)
        sig = await self.rpc.send_tx(bytes(tx))
        await self.rpc.confirm(sig)

        user = store.add_fill(uid, fill["usdc"], side, sig, fill["price"], fill["sol"])
        left = max(0.0, user.target_volume - user.volume_done)
        label = "BUY SOL" if side == "buy" else "SELL SOL"
        pnl_line = ""
        if side == "sell":
            last = (user.volume_history or [{}])[-1]
            pnl_line = f"\nThis close  ${float(last.get('pnl') or 0):+,.4f}"
        await self.notify(
            uid,
            f"{label}  ${fill['usdc']:,.2f}  @ ${fill['price']:,.2f}\n"
            f"Impact  {fill['impact_bps']:+.1f} bps vs mid  ·  Titan ~{config.TITAN_FEE_BPS} bps\n"
            f"Volume  ${user.volume_done:,.2f} / ${user.target_volume:,.2f}  "
            f"({user.progress_pct():.1f}%)\n"
            f"Left  ${left:,.2f}   Realized PnL  ${user.realized_pnl:+,.4f}"
            f"{pnl_line}\n"
            f"{config.EXPLORER}{sig}",
        )

    def _fill_from_quote(self, side: str, quote, mid: float) -> dict[str, float]:
        if side == "buy":
            usdc = quote.input_amount / 10**config.USDC_DECIMALS
            sol_qty = quote.output_amount / 10**config.SOL_DECIMALS
            price = usdc / sol_qty if sol_qty else 0.0
            impact = ((price / mid) - 1.0) * 10_000 if mid and price else 0.0
        else:
            sol_qty = quote.input_amount / 10**config.SOL_DECIMALS
            usdc = quote.output_amount / 10**config.USDC_DECIMALS
            price = usdc / sol_qty if sol_qty else 0.0
            impact = (1.0 - (price / mid)) * 10_000 if mid and price else 0.0
        return {"usdc": usdc, "sol": sol_qty, "price": price, "impact_bps": impact}

    def _gate_side(
        self, user: store.UserState, side: str, fill: dict[str, float], mid: float
    ) -> None:
        impact = fill["impact_bps"]
        price = fill["price"]
        mode = user.mode if user.mode in config.MODES else "profit"
        relaxed = user.skipped >= config.RELAX_AFTER_SKIPS
        max_impact = user.max_impact_bps + (6 if relaxed else 0)

        if impact > max_impact:
            raise SkipQuote(
                f"impact {impact:.1f} bps > max {max_impact} bps — cheaper route only"
            )

        if mode == "volume":
            return

        edge = max(0, user.min_edge_bps - (3 if relaxed else 0))
        profit = max(0, user.min_profit_bps - (2 if relaxed else 0))
        fee_pad = config.TITAN_FEE_BPS + 1

        if side == "buy":
            # Pay below mid by `edge` bps so the book already owes us a cushion.
            ceiling = mid * (1.0 - edge / 10_000) if mid else price
            if mode == "balanced":
                # Don't pay more than 2 bps above mid.
                ceiling = mid * (1.0 + 2 / 10_000) if mid else price
            if price > ceiling + 1e-9:
                need = (price / mid - 1.0) * 10_000 if mid else 0.0
                raise SkipQuote(
                    f"buy ${price:.2f} is {need:+.1f} bps vs mid ${mid:.2f} "
                    f"(want ≤ {edge if mode == 'profit' else 2} bps)"
                )
            return

        # Sell: close inventory green when we have a cost basis.
        if user.cost_basis > 0 and user.inventory_sol > 0:
            floor = user.cost_basis * (1.0 + (profit + fee_pad) / 10_000)
            if mode == "balanced":
                floor = user.cost_basis * (1.0 + fee_pad / 10_000)
            if price + 1e-9 < floor:
                gap = (floor / price - 1.0) * 10_000 if price else 0.0
                raise SkipQuote(
                    f"sell ${price:.2f} < basis ${user.cost_basis:.2f} "
                    f"(need ${floor:.2f}, {gap:.1f} bps short)"
                )
            return

        # No basis (selling seed SOL): require a premium vs mid.
        floor = mid * (1.0 + edge / 10_000) if mid else price
        if mode == "balanced":
            floor = mid * (1.0 - 2 / 10_000) if mid else price
        if price + 1e-9 < floor:
            raise SkipQuote(
                f"sell ${price:.2f} vs mid ${mid:.2f} — waiting for a better bid"
            )

    def _pick_side(
        self, user: store.UserState, spendable_sol: float, usdc: float, price: float
    ) -> tuple[str, str, str, int, float]:
        size = max(config.MIN_TRADE_USDC, float(user.trade_size))
        remaining = max(0.0, user.target_volume - user.volume_done)
        size = min(size, remaining) if remaining else size
        sol_for_size = (size / price) if price > 0 else 0.0

        can_buy = usdc >= config.MIN_TRADE_USDC
        can_sell = (
            spendable_sol * price >= config.MIN_TRADE_USDC if price else spendable_sol > 0
        )

        # Prefer closing a green inventory when we already bought.
        inv_usdc = user.inventory_sol * price if price else 0.0
        prefer_sell = user.last_side == "buy" or inv_usdc >= size * 0.8

        if prefer_sell and can_sell:
            side = "sell"
        elif can_buy and not prefer_sell:
            side = "buy"
        elif can_buy:
            side = "buy"
        elif can_sell:
            side = "sell"
        else:
            return "", "", "", 0, 0.0

        if side == "buy":
            pay = min(size, usdc)
            raw = int(pay * 10**config.USDC_DECIMALS)
            return "buy", config.USDC_MINT, config.SOL_MINT, raw, pay

        pay_sol = min(sol_for_size, spendable_sol) if sol_for_size else spendable_sol
        raw = int(pay_sol * 10**config.SOL_DECIMALS)
        return "sell", config.SOL_MINT, config.USDC_MINT, raw, pay_sol * price

    async def _spot_price(self) -> float:
        try:
            r = await self.rpc.http.get(
                "https://lite-api.jup.ag/price/v3",
                params={"ids": config.SOL_MINT},
                timeout=10.0,
            )
            data = r.json()
            node = data.get(config.SOL_MINT) or {}
            px = node.get("usdPrice") or node.get("price")
            if px:
                return float(px)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            pass
        return 0.0

    async def balances(self, uid: int) -> dict[str, Any]:
        user = store.get(uid)
        if not user.pubkey:
            return {"sol": 0.0, "usdc": 0.0, "mid": 0.0, "equity": 0.0}
        sol = await self.rpc.get_balance_sol(user.pubkey)
        usdc = await self.rpc.get_usdc(user.pubkey)
        mid = await self._spot_price() or user.last_price
        return {"sol": sol, "usdc": usdc, "mid": mid, "equity": usdc + sol * mid}
