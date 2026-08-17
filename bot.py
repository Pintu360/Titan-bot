from __future__ import annotations

import logging
import re
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import store
from rpc import SolanaRpc
from titan import TitanClient
from trader import TradeEngine
from wallet import parse_secret, secret_bytes as kp_secret, short_sig

logging.basicConfig(
    format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")


def engine(ctx: ContextTypes.DEFAULT_TYPE) -> TradeEngine:
    return ctx.application.bot_data["engine"]


def allowed(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if config.ALLOWED_USER_IDS:
        return user.id in config.ALLOWED_USER_IDS
    owner = store.owner_id()
    if owner is None:
        store.claim_owner(user.id)
        return True
    return user.id == owner


async def deny(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else "?"
    log.warning("blocked user %s", uid)
    if update.effective_message:
        await update.effective_message.reply_text(
            f"This bot is private. Your Telegram ID ({uid}) is not allowed."
        )


def bar(pct: float, width: int = 16) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def home_text(user: store.UserState) -> str:
    pct = user.progress_pct()
    state = "RUNNING" if user.running else "IDLE"
    err = f"\nLast error: {escape(user.last_error)}" if user.last_error else ""
    skip = f"\nWaiting: {escape(user.last_skip)}" if user.last_skip and user.running else ""
    pnl = user.realized_pnl
    pnl_s = f"${pnl:+,.4f}"
    return (
        f"<b>Titan SOL/USDC bot</b>\n"
        f"Pair  <code>{config.PAIR}</code>  ·  Titan DART  ·  ~{config.TITAN_FEE_BPS} bps\n"
        f"Mode   {escape(user.mode_label())}\n\n"
        f"Wallet   <code>{escape(user.short_wallet())}</code>\n"
        f"Status   <b>{state}</b>\n\n"
        f"Volume   <code>{bar(pct)}</code>  {pct:.1f}%\n"
        f"Done     <b>${user.volume_done:,.2f}</b>  /  ${user.target_volume:,.2f}\n"
        f"PnL      <b>{pnl_s}</b>   trades {user.trades}  (b{user.buys}/s{user.sells})\n"
        f"Size     ${user.trade_size:,.2f}   slip {user.slippage_bps} bps   "
        f"edge {user.min_edge_bps} bps"
        f"{skip}{err}"
    )


def main_kb(user: store.UserState) -> InlineKeyboardMarkup:
    start_or_stop = (
        [InlineKeyboardButton("⏹ Stop", callback_data="stop")]
        if user.running
        else [InlineKeyboardButton("▶️ Start auto buy/sell", callback_data="start")]
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔑 Wallet", callback_data="wallet"),
                InlineKeyboardButton("💰 Set volume", callback_data="volume"),
            ],
            [InlineKeyboardButton("📊 Status", callback_data="status")],
            start_or_stop,
            [InlineKeyboardButton("⚙️ Settings", callback_data="settings")],
        ]
    )


def back_kb(*extra: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    rows = [row for row in extra if row]
    rows.append([InlineKeyboardButton("◀️ Back", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


async def send_or_edit(update: Update, text: str, kb: InlineKeyboardMarkup) -> None:
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
    if update.effective_message:
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )


async def show_menu(update: Update) -> None:
    user = store.update(update.effective_user.id, awaiting="")
    await send_or_edit(update, home_text(user), main_kb(user))


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    store.update(update.effective_user.id, awaiting="")
    await show_menu(update)


async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    await show_menu(update)


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    engine(ctx).stop(update.effective_user.id)
    await update.effective_message.reply_text("Stopped.")
    await show_menu(update)


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    await _status(update, ctx)


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    uid = update.effective_user.id

    if data == "menu":
        await show_menu(update)
    elif data == "wallet":
        await _wallet_screen(update)
    elif data == "wallet_clear":
        engine(ctx).stop(uid)
        store.clear_wallet(uid)
        await q.answer("Wallet removed", show_alert=False)
        await _wallet_screen(update)
    elif data == "volume":
        await _volume_screen(update)
    elif data == "status":
        await _status(update, ctx)
    elif data == "settings":
        await _settings(update)
    elif data == "set_size":
        store.update(uid, awaiting="trade_size")
        await send_or_edit(
            update,
            "Send the <b>trade size</b> in USDC for each buy/sell.\nExample: <code>10</code>",
            back_kb(),
        )
    elif data == "set_slip":
        store.update(uid, awaiting="slippage")
        await send_or_edit(
            update,
            "Send <b>slippage</b> in basis points.\n50 = 0.50%\nExample: <code>50</code>",
            back_kb(),
        )
    elif data == "set_delay":
        store.update(uid, awaiting="delay")
        await send_or_edit(
            update,
            "Send delay in seconds between swaps.\nMinimum 1.2 (Titan rate limit).\nExample: <code>2</code>",
            back_kb(),
        )
    elif data == "cycle_mode":
        user = store.get(uid)
        modes = list(config.MODES)
        nxt = modes[(modes.index(user.mode) + 1) % len(modes)] if user.mode in modes else "profit"
        store.update(uid, mode=nxt)
        await q.answer(f"Mode: {nxt}")
        await _settings(update)
    elif data == "set_edge":
        store.update(uid, awaiting="min_edge")
        await send_or_edit(
            update,
            "Send <b>min edge</b> in bps.\n"
            "Buy only this many bps <i>below</i> mid. Sell only this many bps <i>above</i> mid "
            "when you have no cost basis.\nExample: <code>6</code>",
            back_kb(),
        )
    elif data == "set_profit":
        store.update(uid, awaiting="min_profit")
        await send_or_edit(
            update,
            "Send <b>min profit</b> in bps on a close (sell vs your buy cost), "
            "on top of Titan’s ~1 bps fee.\nExample: <code>4</code>",
            back_kb(),
        )
    elif data == "set_impact":
        store.update(uid, awaiting="max_impact")
        await send_or_edit(
            update,
            "Send <b>max impact</b> in bps vs mid. Fatter Titan quotes are skipped.\n"
            "Example: <code>12</code>",
            back_kb(),
        )
    elif data == "reset_vol":
        store.update(
            uid,
            volume_done=0.0,
            trades=0,
            buys=0,
            sells=0,
            skipped=0,
            last_sig="",
            last_error="",
            last_skip="",
        )
        await q.answer("Volume reset")
        await show_menu(update)
    elif data == "reset_session":
        store.update(
            uid,
            volume_done=0.0,
            trades=0,
            buys=0,
            sells=0,
            skipped=0,
            realized_pnl=0.0,
            cost_basis=0.0,
            inventory_sol=0.0,
            last_sig="",
            last_error="",
            last_skip="",
            need_snapshot=True,
        )
        await q.answer("Session reset")
        await show_menu(update)
    elif data == "start":
        await _start_confirm(update)
    elif data == "confirm_start":
        await _do_start(update, ctx)
    elif data == "stop":
        engine(ctx).stop(uid)
        await q.answer("Stopped")
        await show_menu(update)


async def _wallet_screen(update: Update) -> None:
    uid = update.effective_user.id
    store.update(uid, awaiting="wallet_key")
    user = store.get(uid)
    extra = ""
    if user.pubkey:
        extra = (
            f"\nCurrent wallet: <code>{escape(user.pubkey)}</code>\n"
            "Sending a new key replaces it.\n"
        )
    await send_or_edit(
        update,
        "<b>Wallet</b>\n\n"
        "Send your Solana <b>private key</b> as:\n"
        "• base58 secret key (Phantom export)\n"
        "• JSON byte array <code>[12,34,…]</code>\n"
        "• hex seed / secret\n\n"
        "It is encrypted on this machine. Never share this chat.\n"
        "Delete your key message after sending."
        f"{extra}",
        back_kb(
            [InlineKeyboardButton("🗑 Remove wallet", callback_data="wallet_clear")]
            if user.has_wallet()
            else []
        ),
    )


async def _volume_screen(update: Update) -> None:
    uid = update.effective_user.id
    store.update(uid, awaiting="target_volume")
    user = store.get(uid)
    await send_or_edit(
        update,
        "<b>Target volume</b>\n\n"
        "How much total SOL/USDC volume do you want, in USDC?\n"
        "The bot buys and sells until this number is reached.\n\n"
        f"Current target: <b>${user.target_volume:,.2f}</b>\n"
        f"Already done: <b>${user.volume_done:,.2f}</b>\n\n"
        "Send a number. Example: <code>1000</code>",
        back_kb(),
    )


async def _settings(update: Update) -> None:
    store.update(update.effective_user.id, awaiting="")
    user = store.get(update.effective_user.id)
    await send_or_edit(
        update,
        "<b>Settings</b>\n\n"
        f"Mode         <b>{escape(user.mode)}</b>\n"
        f"{escape(user.mode_label())}\n\n"
        f"Trade size   <b>${user.trade_size:,.2f}</b> USDC\n"
        f"Slippage     <b>{user.slippage_bps}</b> bps  (tight = lower fee bleed)\n"
        f"Min edge     <b>{user.min_edge_bps}</b> bps vs mid\n"
        f"Min profit   <b>{user.min_profit_bps}</b> bps vs cost basis\n"
        f"Max impact   <b>{user.max_impact_bps}</b> bps (skip worse Titan quotes)\n"
        f"Delay        <b>{user.delay_sec:.1f}</b> s\n"
        f"Priority fee {user.compute_unit_price} µL  ·  Titan ~{config.TITAN_FEE_BPS} bps\n"
        f"Gas reserve  {config.GAS_RESERVE_SOL} SOL",
        back_kb(
            [InlineKeyboardButton(f"Mode: {user.mode} → next", callback_data="cycle_mode")],
            [
                InlineKeyboardButton("Trade size", callback_data="set_size"),
                InlineKeyboardButton("Slippage", callback_data="set_slip"),
            ],
            [
                InlineKeyboardButton("Min edge", callback_data="set_edge"),
                InlineKeyboardButton("Min profit", callback_data="set_profit"),
            ],
            [
                InlineKeyboardButton("Max impact", callback_data="set_impact"),
                InlineKeyboardButton("Delay", callback_data="set_delay"),
            ],
            [InlineKeyboardButton("Reset volume done", callback_data="reset_vol")],
            [InlineKeyboardButton("Reset session + PnL", callback_data="reset_session")],
        ),
    )


async def _status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    store.update(update.effective_user.id, awaiting="")
    user = store.get(update.effective_user.id)
    pct = user.progress_pct()
    bals = {"sol": 0.0, "usdc": 0.0, "mid": 0.0, "equity": 0.0}
    if user.pubkey:
        try:
            bals = await engine(ctx).balances(user.user_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("balance fetch: %s", exc)
    last = ""
    if user.last_sig:
        last = f'\nLast tx    <a href="{config.EXPLORER}{user.last_sig}">{escape(short_sig(user.last_sig))}</a>'
    err = f"\nError      {escape(user.last_error)}" if user.last_error else ""
    skip = f"\nWaiting    {escape(user.last_skip)}" if user.last_skip else ""
    mid = float(bals.get("mid") or user.last_price or 0)
    unreal = 0.0
    if user.inventory_sol > 0 and user.cost_basis > 0 and mid:
        unreal = user.inventory_sol * (mid - user.cost_basis)
    start_eq = 0.0
    if user.session_sol or user.session_usdc:
        start_eq = user.session_usdc + user.session_sol * (user.session_price or mid)
    mtm = (bals.get("equity") or 0) - start_eq if start_eq else 0.0
    await send_or_edit(
        update,
        "<b>Status</b>\n\n"
        f"Pair       <code>{config.PAIR}</code>  ·  {escape(user.mode)}\n"
        f"Wallet     <code>{escape(user.short_wallet())}</code>\n"
        f"Bot        <b>{'RUNNING' if user.running else 'IDLE'}</b>\n\n"
        f"<code>{bar(pct, 20)}</code>  {pct:.1f}%\n"
        f"Done       <b>${user.volume_done:,.2f}</b>\n"
        f"Target     ${user.target_volume:,.2f}\n"
        f"Left       ${max(0.0, user.target_volume - user.volume_done):,.2f}\n\n"
        f"SOL        {bals['sol']:.4f}\n"
        f"USDC       {bals['usdc']:.2f}\n"
        f"Mid        ${mid:,.2f}\n"
        f"Cost basis ${user.cost_basis:,.2f}   inv {user.inventory_sol:.4f} SOL\n"
        f"Realized   <b>${user.realized_pnl:+,.4f}</b>\n"
        f"Open PnL   ${unreal:+,.4f}\n"
        f"Session    ${mtm:+,.4f} mark-to-market\n"
        f"Trades     {user.trades}  (buy {user.buys} / sell {user.sells})   skips {user.skipped}\n"
        f"Last px    ${user.last_price:,.2f}"
        f"{last}{skip}{err}",
        back_kb([InlineKeyboardButton("🔄 Refresh", callback_data="status")]),
    )


async def _start_confirm(update: Update) -> None:
    user = store.get(update.effective_user.id)
    missing = []
    if not user.has_wallet():
        missing.append("wallet key")
    if user.target_volume <= 0:
        missing.append("target volume")
    if missing:
        await send_or_edit(
            update,
            "Cannot start. Set: " + ", ".join(missing) + ".",
            back_kb(
                [InlineKeyboardButton("🔑 Wallet", callback_data="wallet")]
                if "wallet key" in missing
                else [],
                [InlineKeyboardButton("💰 Set volume", callback_data="volume")]
                if "target volume" in missing
                else [],
            ),
        )
        return
    await send_or_edit(
        update,
        "<b>Start auto buy / sell?</b>\n\n"
        f"Pair      <code>{config.PAIR}</code> on Titan\n"
        f"Wallet    <code>{escape(user.short_wallet())}</code>\n"
        f"Target    <b>${user.target_volume:,.2f}</b>\n"
        f"Already   ${user.volume_done:,.2f}\n"
        f"Each leg  ${user.trade_size:,.2f} USDC\n\n"
        f"Mode      <b>{escape(user.mode)}</b>\n"
        f"{escape(user.mode_label())}\n\n"
        "It quotes Titan DART (≈1 bps), skips fat routes, buys dips, and only "
        "sells when the close covers Titan fees plus your min profit.\n"
        f"{config.GAS_RESERVE_SOL} SOL is kept for fees. Profit is not guaranteed.",
        back_kb([InlineKeyboardButton("✅ Confirm start", callback_data="confirm_start")]),
    )


async def _do_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    user = store.get(uid)
    if not user.has_wallet() or user.target_volume <= 0:
        await _start_confirm(update)
        return
    if engine(ctx).is_running(uid):
        await send_or_edit(update, "Already running.", main_kb(user))
        return
    ok = engine(ctx).start(uid)
    user = store.get(uid)
    if ok:
        await send_or_edit(
            update,
            home_text(user) + "\n\nAuto buy/sell started on Titan SOL/USDC.",
            main_kb(user),
        )
    else:
        await send_or_edit(update, "Could not start.", main_kb(user))


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        await deny(update)
        return
    uid = update.effective_user.id
    user = store.get(uid)
    text = (update.effective_message.text or "").strip()
    if not user.awaiting:
        await show_menu(update)
        return

    kind = user.awaiting
    try:
        if kind == "wallet_key":
            kp = parse_secret(text)
            store.set_wallet(uid, str(kp.pubkey()), kp_secret(kp))
            store.update(uid, awaiting="")
            try:
                await update.effective_message.delete()
            except BadRequest:
                pass
            await update.effective_message.chat.send_message(
                "Wallet saved.\n"
                f"<code>{escape(str(kp.pubkey()))}</code>\n\n"
                "Delete the message that contained your key if it is still visible.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "target_volume":
            val = _parse_money(text)
            if val <= 0:
                raise ValueError("volume must be greater than 0")
            store.update(uid, target_volume=val, awaiting="")
            await update.effective_message.reply_text(
                f"Target volume set to <b>${val:,.2f}</b> USDC.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "trade_size":
            val = _parse_money(text)
            if val < config.MIN_TRADE_USDC:
                raise ValueError(f"minimum trade size is ${config.MIN_TRADE_USDC}")
            store.update(uid, trade_size=val, awaiting="")
            await update.effective_message.reply_text(
                f"Trade size set to <b>${val:,.2f}</b> USDC.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "slippage":
            bps = int(float(text.replace("%", "").strip()))
            if not 1 <= bps <= 1000:
                raise ValueError("slippage must be 1–1000 bps")
            store.update(uid, slippage_bps=bps, awaiting="")
            await update.effective_message.reply_text(
                f"Slippage set to <b>{bps}</b> bps.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "delay":
            sec = float(text.replace("s", "").strip())
            if sec < 1.2:
                raise ValueError("delay must be at least 1.2 seconds")
            store.update(uid, delay_sec=sec, awaiting="")
            await update.effective_message.reply_text(
                f"Delay set to <b>{sec:.1f}</b> s.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "min_edge":
            bps = int(float(text.replace("%", "").strip()))
            if not 0 <= bps <= 200:
                raise ValueError("min edge must be 0–200 bps")
            store.update(uid, min_edge_bps=bps, awaiting="")
            await update.effective_message.reply_text(
                f"Min edge set to <b>{bps}</b> bps.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "min_profit":
            bps = int(float(text.replace("%", "").strip()))
            if not 0 <= bps <= 200:
                raise ValueError("min profit must be 0–200 bps")
            store.update(uid, min_profit_bps=bps, awaiting="")
            await update.effective_message.reply_text(
                f"Min profit set to <b>{bps}</b> bps.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return

        if kind == "max_impact":
            bps = int(float(text.replace("%", "").strip()))
            if not 2 <= bps <= 200:
                raise ValueError("max impact must be 2–200 bps")
            store.update(uid, max_impact_bps=bps, awaiting="")
            await update.effective_message.reply_text(
                f"Max impact set to <b>{bps}</b> bps.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_kb(store.get(uid)),
            )
            return
    except Exception as exc:  # noqa: BLE001
        await update.effective_message.reply_text(
            f"Could not use that: {escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=back_kb(),
        )
        return

    store.update(uid, awaiting="")
    await show_menu(update)


def _parse_money(text: str) -> float:
    cleaned = re.sub(r"[$,\s]", "", text)
    cleaned = re.sub(r"(usdc|usd|sol)$", "", cleaned, flags=re.I)
    return float(cleaned)


async def notify(app: Application, uid: int, text: str) -> None:
    try:
        await app.bot.send_message(
            uid,
            escape(text),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:  # noqa: BLE001
        log.exception("notify %s failed", uid)


async def post_init(app: Application) -> None:
    rpc = SolanaRpc()
    titan = TitanClient()
    app.bot_data["rpc"] = rpc
    app.bot_data["titan"] = titan

    async def _notify(uid: int, text: str) -> None:
        await notify(app, uid, text)

    store.clear_running()
    app.bot_data["engine"] = TradeEngine(rpc, titan, _notify)
    try:
        ok = await titan.health()
        log.info("Titan DART health: %s", ok)
    except Exception as exc:  # noqa: BLE001
        log.warning("Titan health check failed: %s", exc)
    await app.bot.set_my_commands(
        [
            ("start", "Open the bot menu"),
            ("status", "Volume and balances"),
            ("stop", "Stop auto trading"),
            ("menu", "Back to main menu"),
        ]
    )


async def post_shutdown(app: Application) -> None:
    eng: TradeEngine | None = app.bot_data.get("engine")
    if eng:
        for uid in list(eng.tasks):
            eng.stop(uid)
    titan: TitanClient | None = app.bot_data.get("titan")
    rpc: SolanaRpc | None = app.bot_data.get("rpc")
    if titan:
        await titan.close()
    if rpc:
        await rpc.close()


def main() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN is missing. Copy .env.example to .env and paste your BotFather token."
        )
    if not config.ALLOWED_USER_IDS:
        log.warning("ALLOWED_USER_IDS is empty — first user who /start becomes the only owner")

    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .rate_limiter(AIORateLimiter())
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Titan SOL/USDC bot starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
