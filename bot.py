import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Dict, Any, List

import ccxt
import pandas as pd
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from strategy import StrategyParams, generate_signals, backtest_long

# -------------------- Setup --------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("tg-crypto-bot-ultimate")

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
EXCHANGE_ID = os.getenv("EXCHANGE_ID", "bybit")
EXCHANGE_API_KEY = os.getenv("EXCHANGE_API_KEY", "")
EXCHANGE_API_SECRET = os.getenv("EXCHANGE_API_SECRET", "")
EXCHANGE_PASSWORD = os.getenv("EXCHANGE_PASSWORD", "")

PAPER_TRADING = os.getenv("PAPER_TRADING", "true").lower() == "true"
QUOTE_CURRENCY = os.getenv("QUOTE_CURRENCY", "USDT")
STARTING_QUOTE_BALANCE = float(os.getenv("STARTING_QUOTE_BALANCE", "1000"))

ALLOWED_CHAT_IDS = [cid.strip() for cid in os.getenv("ALLOWED_CHAT_IDS", "").split(",") if cid.strip()]

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
LEDGER_PATH = DATA_DIR / "ledger.json"
BRACKETS_PATH = DATA_DIR / "brackets.json"
ALERTS_PATH = DATA_DIR / "alerts.json"
CONFIG_PATH = DATA_DIR / "config.json"
POSITIONS_PATH = DATA_DIR / "positions.json"

def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return default
    return default

def save_json(path: Path, data):
    path.write_text(json.dumps(data, indent=2))

default_config = {
    "auto": {"enabled": False, "symbols": ["BTC/USDT","ETH/USDT","SOL/USDT"], "timeframe": "15m"},
    "risk": {"risk_pct": 0.01, "atr_mult_sl": 2.0, "atr_mult_tp": 3.0, "max_positions": 2},
    "strategy": {"name": "rsi_ema", "params": {"ema_fast": 20, "ema_slow": 50, "rsi_period": 14, "rsi_buy": 35, "rsi_sell": 65}},
    "quote_currency": QUOTE_CURRENCY
}
config = load_json(CONFIG_PATH, default_config)
positions: List[Dict[str, Any]] = load_json(POSITIONS_PATH, [])
brackets: List[Dict[str, Any]] = load_json(BRACKETS_PATH, [])
alerts: List[Dict[str, Any]] = load_json(ALERTS_PATH, [])

# -------------------- Exchange & Paper --------------------
def create_exchange() -> ccxt.Exchange:
    klass = getattr(ccxt, EXCHANGE_ID, None)
    if klass is None:
        raise RuntimeError(f"Exchange '{EXCHANGE_ID}' is not supported by CCXT")
    exchange = klass({
        "apiKey": EXCHANGE_API_KEY,
        "secret": EXCHANGE_API_SECRET,
        "password": EXCHANGE_PASSWORD or None,
        "enableRateLimit": True,
        "options": {"defaultType": "spot"},
    })
    return exchange

class PaperBroker:
    def __init__(self, quote_currency: str = "USDT", starting_quote: float = 1000.0):
        self.quote = quote_currency
        self.state = {"balances": {self.quote: starting_quote}, "trades": []}
        if LEDGER_PATH.exists():
            try:
                self.state = json.loads(LEDGER_PATH.read_text())
            except Exception:
                pass
    def save(self):
        LEDGER_PATH.write_text(json.dumps(self.state, indent=2))
    def balance(self) -> Dict[str, float]:
        return {k: float(v) for k, v in self.state.get("balances", {}).items()}
    def _add_balance(self, asset: str, delta: float):
        bal = self.state["balances"].get(asset, 0.0)
        new_bal = float(bal) + float(delta)
        if abs(new_bal) < 1e-12:
            new_bal = 0.0
        self.state["balances"][asset] = new_bal
    def buy_market(self, symbol: str, price: float, quote_amount: float) -> Dict[str, Any]:
        base, quote = symbol.split("/")
        if quote != self.quote:
            raise ValueError(f"Paper mode expects quote currency {self.quote}, got {quote}")
        if self.state["balances"].get(self.quote, 0.0) < quote_amount:
            raise ValueError(f"Insufficient {self.quote} balance")
        base_amount = quote_amount / price
        self._add_balance(self.quote, -quote_amount)
        self._add_balance(base, base_amount)
        trade = {"side": "buy", "symbol": symbol, "price": price, "base_amount": base_amount, "quote_amount": quote_amount}
        self.state["trades"].append(trade)
        self.save()
        return trade
    def sell_market(self, symbol: str, price: float, base_amount: float) -> Dict[str, Any]:
        base, quote = symbol.split("/")
        if self.state["balances"].get(base, 0.0) < base_amount:
            raise ValueError(f"Insufficient {base} balance")
        quote_amount = base_amount * price
        self._add_balance(base, -base_amount)
        self._add_balance(quote, quote_amount)
        trade = {"side": "sell", "symbol": symbol, "price": price, "base_amount": base_amount, "quote_amount": quote_amount}
        self.state["trades"].append(trade)
        self.save()
        return trade

exchange = create_exchange()
paper = PaperBroker(QUOTE_CURRENCY, STARTING_QUOTE_BALANCE)

async def get_price(symbol: str) -> float:
    ticker = await asyncio.to_thread(exchange.fetch_ticker, symbol)
    price = float(ticker["last"] or ticker["close"] or ticker["ask"] or ticker["bid"])
    return price

async def fetch_ohlcv(symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
    raw = await asyncio.to_thread(exchange.fetch_ohlcv, symbol, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(raw, columns=["ts","open","high","low","close","volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms")
    return df

# -------------------- Access control --------------------
def allowed(update: Update) -> bool:
    if not ALLOWED_CHAT_IDS:
        return True
    chat_id = str(update.effective_chat.id) if update.effective_chat else ""
    return chat_id in ALLOWED_CHAT_IDS

def auth_required(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not allowed(update):
            await update.message.reply_text("Unauthorized user for this bot.")
            logger.warning("Unauthorized access attempt from chat_id=%s", update.effective_chat.id if update.effective_chat else None)
            return
        return await func(update, context)
    return wrapper

def next_id(arr):
    return (max((item["id"] for item in arr), default=0) + 1) if arr else 1

# -------------------- Core Commands --------------------
@auth_required
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat else None
    msg = [
        "🤖 ULTIMATE bot ready.",
        "Core: /price /balance /buy /sell /mode",
        "PRO: /bracketbuy /bracketlist /alert /jup",
        "AUTO: /auto /strategy /risk /optimize",
        f"State: {'PAPER' if PAPER_TRADING else 'LIVE'} | chat_id: <code>{chat_id}</code>"
    ]
    await update.message.reply_text("\n".join(msg), parse_mode=ParseMode.HTML)

@auth_required
async def mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global PAPER_TRADING
    if context.args:
        new_mode = context.args[0].lower()
        if new_mode in ["paper", "live"]:
            PAPER_TRADING = (new_mode == "paper")
            await update.message.reply_text(f"Mode: {new_mode.upper()}")
            return
    await update.message.reply_text(f"Current: {'PAPER' if PAPER_TRADING else 'LIVE'}")

@auth_required
async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /price SYMBOL")
        return
    symbol = context.args[0].upper()
    try:
        p = await get_price(symbol)
        await update.message.reply_text(f"📈 {symbol} = {p:.8f}")
    except Exception as e:
        await update.message.reply_text(f"Price error: {e}")

@auth_required
async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if PAPER_TRADING:
        bals = paper.balance()
    else:
        await asyncio.to_thread(exchange.load_markets)
        fetched = await asyncio.to_thread(exchange.fetch_balance)
        bals = {k: float(v) for k, v in fetched.get("total", {}).items() if float(v or 0) > 0}
    if not bals:
        await update.message.reply_text("No balances.")
        return
    lines = ["💰 Balances:"]
    for k, v in sorted(bals.items(), key=lambda x: (-x[1], x[0])):
        lines.append(f"- {k}: {v:.10g}")
    await update.message.reply_text("\n".join(lines))

@auth_required
async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.message.reply_text("Usage: /buy SYMBOL QUOTE_AMOUNT")
        return
    symbol = context.args[0].upper()
    quote_amount = float(context.args[1])
    try:
        p = await get_price(symbol)
        base, quote = symbol.split("/")
        if PAPER_TRADING:
            t = paper.buy_market(symbol, p, quote_amount)
            await update.message.reply_text(f"🟢 [PAPER] {symbol} @ {p:.8f} for {t['quote_amount']:.8f} {quote} → {t['base_amount']:.8f} {base}")
        else:
            base_amount = quote_amount / p
            await asyncio.to_thread(exchange.create_market_buy_order, symbol, base_amount)
            await update.message.reply_text(f"🟢 [LIVE] Buy {symbol} sent. ~{base_amount:.8f} {base}")
    except Exception as e:
        await update.message.reply_text(f"Buy error: {e}")

@auth_required
async def sell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.message.reply_text("Usage: /sell SYMBOL BASE_AMOUNT")
        return
    symbol = context.args[0].upper()
    base_amount = float(context.args[1])
    try:
        p = await get_price(symbol)
        base, quote = symbol.split("/")
        if PAPER_TRADING:
            t = paper.sell_market(symbol, p, base_amount)
            await update.message.reply_text(f"🔴 [PAPER] {symbol} @ {p:.8f} sold {t['base_amount']:.8f} {base} → {t['quote_amount']:.8f} {quote}")
        else:
            await asyncio.to_thread(exchange.create_market_sell_order, symbol, base_amount)
            await update.message.reply_text(f"🔴 [LIVE] Sell {symbol} sent. {base_amount:.8f} {base}")
    except Exception as e:
        await update.message.reply_text(f"Sell error: {e}")

# -------------------- PRO: Brackets & Alerts & Jupiter --------------------
@auth_required
async def bracketbuy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 4:
        await update.message.reply_text("Usage: /bracketbuy SYMBOL QUOTE_AMOUNT SL% TP%")
        return
    symbol = context.args[0].upper()
    quote_amount = float(context.args[1])
    sl_pct = float(context.args[2])
    tp_pct = float(context.args[3])
    try:
        p = await get_price(symbol)
        base, quote = symbol.split("/")
        if PAPER_TRADING:
            trade = paper.buy_market(symbol, p, quote_amount)
            base_amount = trade["base_amount"]
        else:
            base_amount = quote_amount / p
            await asyncio.to_thread(exchange.create_market_buy_order, symbol, base_amount)
        bid = next_id(brackets)
        brackets.append({"id": bid, "chat_id": update.effective_chat.id, "symbol": symbol, "entry": p,
                         "base_amount": base_amount, "sl_pct": sl_pct, "tp_pct": tp_pct, "status": "open"})
        save_json(BRACKETS_PATH, brackets)
        await update.message.reply_text(f"✅ Bracket #{bid} opened on {symbol} @ {p:.8f} | SL {sl_pct}% | TP {tp_pct}%")
    except Exception as e:
        await update.message.reply_text(f"Bracket error: {e}")

@auth_required
async def bracketlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not brackets:
        await update.message.reply_text("No brackets.")
        return
    lines = ["📋 Brackets:"]
    for b in sorted(brackets, key=lambda x: (x["status"], -x["id"])):
        lines.append(f"#{b['id']} {b['symbol']} entry={b['entry']:.8f} amt={b['base_amount']:.8f} SL={b['sl_pct']}% TP={b['tp_pct']}% status={b['status']}")
    await update.message.reply_text("\n".join(lines))

@auth_required
async def alert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /alert add SYMBOL above|below PRICE | /alert list | /alert del ID")
        return
    sub = context.args[0].lower()
    if sub == "add" and len(context.args) == 4:
        symbol = context.args[1].upper()
        cond = context.args[2].lower()
        price = float(context.args[3])
        if cond not in ["above", "below"]:
            await update.message.reply_text("Condition must be above/below")
            return
        aid = next_id(alerts)
        alerts.append({"id": aid, "chat_id": update.effective_chat.id, "symbol": symbol, "cond": cond, "price": price, "fired": False})
        save_json(ALERTS_PATH, alerts)
        await update.message.reply_text(f"🔔 Alert #{aid} added: {symbol} {cond} {price}")
    elif sub == "list":
        if not alerts:
            await update.message.reply_text("No alerts.")
            return
        lines = ["🔔 Alerts:"]
        for a in alerts:
            status = "✅" if a.get("fired") else "⏳"
            lines.append(f"{status} #{a['id']} {a['symbol']} {a['cond']} {a['price']}")
        await update.message.reply_text("\n".join(lines))
    elif sub == "del" and len(context.args) == 2:
        aid = int(context.args[1])
        before = len(alerts)
        alerts[:] = [a for a in alerts if a["id"] != aid]
        save_json(ALERTS_PATH, alerts)
        await update.message.reply_text("Deleted." if len(alerts) < before else "Not found.")
    else:
        await update.message.reply_text("Usage: /alert add SYMBOL above|below PRICE | /alert list | /alert del ID")

@auth_required
async def jup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 3:
        await update.message.reply_text("Usage: /jup INPUT OUTPUT AMOUNT [SLIPPAGE_BPS]")
        return
    input_token = context.args[0].upper()
    output_token = context.args[1].upper()
    amount = context.args[2]
    slippage_bps = context.args[3] if len(context.args) >= 4 else "50"
    url = f"https://jup.ag/swap/{input_token}-{output_token}?amount={amount}&slippageBps={slippage_bps}"
    await update.message.reply_text(f"🔗 Jupiter swap:\n{url}")

# -------------------- AUTO mode --------------------
def current_strategy_params() -> StrategyParams:
    p = config.get("strategy", {}).get("params", {})
    return StrategyParams(**p)

def positions_open_count() -> int:
    return sum(1 for pos in positions if pos["status"] == "open")

def owner_chat_id():
    if ALLOWED_CHAT_IDS:
        try:
            return int(ALLOWED_CHAT_IDS[0])
        except:
            return None
    return None

@auth_required
async def auto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /auto on|off | /auto status | /auto symbols A,B | /auto tf 15m")
        return
    sub = context.args[0].lower()
    if sub == "on":
        config["auto"]["enabled"] = True
        save_json(CONFIG_PATH, config)
        await update.message.reply_text("✅ AUTO enabled")
    elif sub == "off":
        config["auto"]["enabled"] = False
        save_json(CONFIG_PATH, config)
        await update.message.reply_text("⏹️ AUTO disabled")
    elif sub == "status":
        await update.message.reply_text(f"AUTO: {config['auto']['enabled']} | symbols={config['auto']['symbols']} | tf={config['auto']['timeframe']} | max_pos={config['risk']['max_positions']}")
    elif sub == "symbols" and len(context.args) >= 2:
        syms = context.args[1].upper().split(",")
        config["auto"]["symbols"] = [s.strip() for s in syms if s.strip()]
        save_json(CONFIG_PATH, config)
        await update.message.reply_text(f"Universe updated: {config['auto']['symbols']}")
    elif sub == "tf" and len(context.args) >= 2:
        config["auto"]["timeframe"] = context.args[1]
        save_json(CONFIG_PATH, config)
        await update.message.reply_text(f"Timeframe updated: {config['auto']['timeframe']}")
    else:
        await update.message.reply_text("Usage: /auto on|off | /auto status | /auto symbols A,B | /auto tf 15m")

@auth_required
async def strategy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /strategy show | /strategy set rsi_ema key=val ...")
        return
    sub = context.args[0].lower()
    if sub == "show":
        await update.message.reply_text(f"Strategy: {config['strategy']['name']} params={config['strategy']['params']}")
    elif sub == "set":
        if len(context.args) < 2:
            await update.message.reply_text("Usage: /strategy set rsi_ema key=val ...")
            return
        name = context.args[1].lower()
        if name != "rsi_ema":
            await update.message.reply_text("Only rsi_ema supported currently.")
            return
        params = config["strategy"]["params"]
        for kv in context.args[2:]:
            if "=" in kv:
                k, v = kv.split("=", 1)
                try:
                    params[k] = int(v) if v.isdigit() else float(v)
                except Exception:
                    params[k] = v
        save_json(CONFIG_PATH, config)
        await update.message.reply_text(f"Params updated: {params}")
    else:
        await update.message.reply_text("Usage: /strategy show | /strategy set rsi_ema key=val ...")

@auth_required
async def risk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or context.args[0].lower() != "set":
        await update.message.reply_text("Usage: /risk set risk_pct=0.01 atr_sl=2 atr_tp=3 max_pos=2")
        return
    for kv in context.args[1:]:
        if "=" in kv:
            k, v = kv.split("=", 1)
            try:
                if k == "risk_pct":
                    config["risk"]["risk_pct"] = float(v)
                elif k == "atr_sl":
                    config["risk"]["atr_mult_sl"] = float(v)
                elif k == "atr_tp":
                    config["risk"]["atr_mult_tp"] = float(v)
                elif k == "max_pos":
                    config["risk"]["max_positions"] = int(v)
            except Exception:
                pass
    save_json(CONFIG_PATH, config)
    await update.message.reply_text(f"Risk updated: {config['risk']}")

# -------------------- Background loops --------------------
async def brackets_watcher(app: Application):
    while True:
        try:
            open_b = [b for b in brackets if b["status"] == "open"]
            symbols = sorted(set(b["symbol"] for b in open_b))
            prices: Dict[str, float] = {}
            for sym in symbols:
                try:
                    prices[sym] = await get_price(sym)
                except Exception as e:
                    logger.warning("price error for %s: %s", sym, e)
            for b in open_b:
                sym = b["symbol"]
                px = prices.get(sym)
                if px is None:
                    continue
                entry = b["entry"]
                sl_trg = entry * (1 - b["sl_pct"]/100)
                tp_trg = entry * (1 + b["tp_pct"]/100)
                hit_sl = px <= sl_trg
                hit_tp = px >= tp_trg
                if hit_sl or hit_tp:
                    base, _ = sym.split("/")
                    try:
                        if PAPER_TRADING:
                            paper.sell_market(sym, px, b["base_amount"])
                        else:
                            await asyncio.to_thread(exchange.create_market_sell_order, sym, b["base_amount"])
                        b["status"] = "closed"
                        save_json(BRACKETS_PATH, brackets)
                        reason = "SL" if hit_sl else "TP"
                        await app.bot.send_message(chat_id=b["chat_id"], text=f"🏁 Bracket #{b['id']} closed ({reason}) {sym} @ {px:.8f}")
                    except Exception as e:
                        await app.bot.send_message(chat_id=b["chat_id"], text=f"Error closing bracket #{b['id']}: {e}")
        except Exception as e:
            logger.error("brackets_watcher error: %s", e)
        await asyncio.sleep(3)

async def alerts_watcher(app: Application):
    while True:
        try:
            pending = [a for a in alerts if not a.get("fired")]
            symbols = sorted(set(a["symbol"] for a in pending))
            prices: Dict[str, float] = {}
            for sym in symbols:
                try:
                    prices[sym] = await get_price(sym)
                except Exception as e:
                    logger.warning("price error for %s: %s", sym, e)
            for a in pending:
                px = prices.get(a["symbol"])
                if px is None:
                    continue
                cond = a["cond"]; trg = a["price"]
                fired = (px >= trg) if cond == "above" else (px <= trg)
                if fired:
                    a["fired"] = True
                    save_json(ALERTS_PATH, alerts)
                    await app.bot.send_message(chat_id=a["chat_id"], text=f"🔔 Alert #{a['id']} — {a['symbol']} {cond} {trg} | now {px:.8f}")
        except Exception as e:
            logger.error("alerts_watcher error: %s", e)
        await asyncio.sleep(5)

async def auto_trader(app: Application):
    last_candle_time: Dict[str, int] = {}
    while True:
        try:
            if not config["auto"]["enabled"]:
                await asyncio.sleep(5)
                continue
            syms = config["auto"]["symbols"]
            tf = config["auto"]["timeframe"]
            risk = config["risk"]
            sparams = StrategyParams(**config["strategy"]["params"])

            # balances
            if PAPER_TRADING:
                bals = paper.balance()
            else:
                fetched = await asyncio.to_thread(exchange.fetch_balance)
                bals = {k: float(v) for k, v in fetched.get("total", {}).items() if float(v or 0) > 0}
            quote_bal = float(bals.get(QUOTE_CURRENCY, 0.0))

            for sym in syms:
                df = await fetch_ohlcv(sym, tf, limit=300)
                if df.empty:
                    continue
                last_ts = int(df["ts"].iloc[-1].value)
                if last_candle_time.get(sym) == last_ts:
                    continue
                last_candle_time[sym] = last_ts

                sig = generate_signals(df.copy(), sparams).iloc[-1]
                price = float(sig["close"])

                # manage open position
                pos = next((p for p in positions if p["symbol"] == sym and p["status"] == "open"), None)
                if pos:
                    hit_sl = df["low"].iloc[-1] <= pos["sl"]
                    hit_tp = df["high"].iloc[-1] >= pos["tp"]
                    exit_signal = (sig["ema_fast"] < sig["ema_slow"]) or (sig["rsi"] > sparams.rsi_sell)
                    if hit_sl or hit_tp or exit_signal:
                        amt = pos["base_amount"]
                        if PAPER_TRADING:
                            paper.sell_market(sym, price, amt)
                        else:
                            await asyncio.to_thread(exchange.create_market_sell_order, sym, amt)
                        pos["status"] = "closed"
                        save_json(POSITIONS_PATH, positions)
                        reason = "SL" if hit_sl else ("TP" if hit_tp else "Signal")
                        await app.bot.send_message(chat_id=owner_chat_id() or update.effective_chat.id if 'update' in locals() and update else None, text=f"🏁 AUTO exit {sym} ({reason}) @ {price:.8f}")
                    continue

                # consider new entry
                if positions_open_count() < risk["max_positions"] and bool(sig.get("enter", False)):
                    atrv = float(sig.get("atr") or 0.0)
                    if atrv > 0 and quote_bal > 10:
                        stop_dist = risk["atr_mult_sl"] * atrv
                        risk_amt = risk["risk_pct"] * quote_bal
                        base_amt = max(0.0, risk_amt / stop_dist)
                        cost = base_amt * price
                        if cost > quote_bal:
                            base_amt = quote_bal / price
                        if base_amt > 0:
                            if PAPER_TRADING:
                                paper.buy_market(sym, price, base_amt * price)
                            else:
                                await asyncio.to_thread(exchange.create_market_buy_order, sym, base_amt)
                            pos = {"symbol": sym, "entry": price, "base_amount": base_amt,
                                   "sl": price - risk["atr_mult_sl"] * atrv,
                                   "tp": price + risk["atr_mult_tp"] * atrv,
                                   "status": "open"}
                            positions.append(pos)
                            save_json(POSITIONS_PATH, positions)
                            await app.bot.send_message(chat_id=owner_chat_id() or update.effective_chat.id if 'update' in locals() and update else None, text=f"✅ AUTO entry {sym} @ {price:.8f} | amt {base_amt:.8f}")
        except Exception as e:
            logger.error("auto_trader error: %s", e)
        await asyncio.sleep(5)

# -------------------- App --------------------
def build_app() -> Application:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Missing TELEGRAM_TOKEN")
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mode", mode))
    app.add_handler(CommandHandler("price", price))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("sell", sell))

    app.add_handler(CommandHandler("bracketbuy", bracketbuy))
    app.add_handler(CommandHandler("bracketlist", bracketlist))
    app.add_handler(CommandHandler("alert", alert_cmd))
    app.add_handler(CommandHandler("jup", jup))

    app.add_handler(CommandHandler("auto", auto_cmd))
    app.add_handler(CommandHandler("strategy", strategy_cmd))
    app.add_handler(CommandHandler("risk", risk_cmd))
    return app

async def main():
    logger.info("Starting ULTIMATE bot...")
    try:
        await asyncio.to_thread(exchange.load_markets)
    except Exception as e:
        logger.warning("Could not load markets yet: %s", e)
    app = build_app()
    await app.initialize()
    await app.start()
    asyncio.create_task(brackets_watcher(app))
    asyncio.create_task(alerts_watcher(app))
    asyncio.create_task(auto_trader(app))
    logger.info("Bot started. Listening (long polling).")
    await app.updater.start_polling()
    await asyncio.Event().wait()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down...")
