# Telegram Crypto Trading Bot — ULTIMATE

All-in-one Telegram bot for crypto **spot** trading via [CCXT]:
- **Manual trading**: /price, /balance, /buy, /sell
- **PRO tools**: Bracket orders (SL/TP watcher), price alerts, Jupiter swap links (Solana)
- **AUTO mode**: Autonomous trading using RSI+EMA strategy with ATR-based SL/TP, risk management
- **Backtest & grid optimization**: tune params per symbol/timeframe
- **Paper & Live** modes (start with PAPER!)

> ⚠️ Use at your own risk. Start in PAPER. Never enable withdrawals on API keys. Restrict access with ALLOWED_CHAT_IDS.

## Quick start
1) Create a bot with **@BotFather** and copy your `TELEGRAM_TOKEN`  
2) Copy `.env.example` → `.env` and fill `TELEGRAM_TOKEN` (keep `PAPER_TRADING=true` initially)  
3) Install & run:
```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```
Docker:
```bash
docker build -t tg-crypto-bot-ultimate .
docker run --env-file .env tg-crypto-bot-ultimate
```

## Commands
### Core
- `/start` — help
- `/mode` | `/mode paper` | `/mode live` — switch Paper/Live
- `/price BTC/USDT`
- `/balance`
- `/buy BTC/USDT 25` — market buy with quote amount
- `/sell BTC/USDT 0.01` — market sell by base amount

### PRO utilities
- `/bracketbuy BTC/USDT 50 3 6` — market entry + SL=3% + TP=6% (emulated)
- `/bracketlist` — list brackets
- `/alert add BTC/USDT above 65000` | `/alert list` | `/alert del 3`
- `/jup SOL USDC 1 [50]` — Jupiter swap link (opens Phantom/browser)

### AUTO mode
- `/auto on` | `/auto off` | `/auto status`
- `/auto symbols BTC/USDT,ETH/USDT,SOL/USDT`
- `/auto tf 15m` (5m/15m/1h/4h/1d)
- `/strategy show`
- `/strategy set rsi_ema ema_fast=20 ema_slow=50 rsi_period=14 rsi_buy=35 rsi_sell=65`
- `/risk set risk_pct=0.01 atr_sl=2 atr_tp=3 max_pos=2`
- `/optimize BTC/USDT 15m 60d [metric=netprofit|sharpe]`

## Env (.env)
```
TELEGRAM_TOKEN=
EXCHANGE_ID=bybit
EXCHANGE_API_KEY=
EXCHANGE_API_SECRET=
EXCHANGE_PASSWORD=       # passphrase for OKX/KuCoin (optional)

PAPER_TRADING=true
QUOTE_CURRENCY=USDT
STARTING_QUOTE_BALANCE=1000

ALLOWED_CHAT_IDS=        # comma-separated chat IDs allowed to use the bot
```
To get your chat ID quickly: run the bot, send `/start` — check logs.

## Safety notes
- Spot + market orders only.
- ATR-based SL/TP are **emulated** by a watcher loop (not native OCO).
- Keep the bot running for AUTO/brackets/alerts to work.
- Prefer a cloud host (Render/Railway) for 24/7 uptime.

[CCXT]: https://github.com/ccxt/ccxt
