# Titan SOL/USDC Telegram bot

Telegram bot that auto **buys and sells SOL/USDC** on [Titan Exchange](https://titan.exchange) (DART router) until a target volume is reached.

## What it does

1. You paste a Solana wallet key in the bot.
2. You set the total volume you want (in USDC).
3. Start. The bot quotes Titan DART (~1 bps, lowest public fee), then:
   - **BUY** — USDC → SOL only when the quote is *below* mid by your min edge
   - **SELL** — SOL → USDC only when the close beats your cost basis + Titan fee + min profit
   - Fat quotes (high impact vs mid) are skipped — volume still prints, just cheaper
4. **Status** shows volume done, realized PnL, open PnL, and last tx.
5. Every screen has a **Back** button.

Pair is **SOL/USDC** only (not USDT).

## Setup

1. Open Telegram, talk to [@BotFather](https://t.me/BotFather), create a bot, copy the token.
2. Get your numeric Telegram ID from [@userinfobot](https://t.me/userinfobot).
3. Copy `.env.example` to `.env` and fill:

```
TELEGRAM_BOT_TOKEN=123456:ABC...
ALLOWED_USER_IDS=your_numeric_id
SOLANA_RPC=https://api.mainnet-beta.solana.com
```

A paid Solana RPC is strongly recommended for live swaps.

4. Double-click `START-BOT.bat`, or:

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

5. In Telegram, open your bot and tap `/start`.

## Wallet in the bot

The bot accepts:

- Phantom / Solflare **base58** private key
- JSON secret key `[12, 34, …]`
- hex seed (32 bytes) or hex secret (64 bytes)

The key is **encrypted on this PC** (`data/state.json` + `data/.secret`). It is never printed back.

Telegram cannot delete your private-key message in a private chat. **Delete that message yourself** after it is accepted.

Use a **dedicated trading wallet**. Do not import a seed that holds funds you cannot afford to lose.

## Volume

- Target volume is counted in **USDC notional** of each fill.
- Each completed Titan swap adds that fill to **volume done**.
- The bot stops when `done >= target`.
- Settings → **Reset volume done** starts the counter at $0 again.

Keep at least `0.02 SOL` in the wallet for fees. That reserve is never swapped.

## Low fee + profit

Default mode is **profit**. Settings → **Mode** cycles:

| Mode | Behavior |
|---|---|
| `profit` | Buy dips vs mid. Sell only when the round-trip is green after Titan’s ~1 bps + your min profit. |
| `balanced` | Take cheap quotes. Never close inventory below cost + fee. |
| `volume` | Fastest volume. Still rejects quotes worse than **max impact**. |

Other knobs:

- **Min edge** — how many bps below/above mid before a buy/sell is allowed
- **Min profit** — extra bps over cost basis required to sell
- **Max impact** — skip any Titan route fatter than this vs mid
- Priority fee is set low (`computeUnitPrice` 4000) so gas stays small

After 25 skipped quotes the gates relax slightly so volume does not stall forever.

This **tries** to make money. It cannot guarantee profit. Spread, failed txs, and a move against inventory can still lose.

## Titan API

Uses the public DART endpoint (no key required):

`POST https://api.titan.exchange/dart/swap`

Rate limit is **1 request per second**. Optional `TITAN_API_KEY` raises that if you have partner access.

## Commands

| Command | Action |
|---|---|
| `/start` `/menu` | Main screen |
| `/status` | Volume, balances, last tx |
| `/stop` | Stop auto trading |

## Security

- Set `ALLOWED_USER_IDS`. Otherwise the first person who `/start` owns the bot.
- Do not commit `.env` or `data/`.
- Anyone with the Telegram account + this machine can trade that wallet.
- Swaps are **live mainnet**. Size the target and trade size before you press Start.
