from __future__ import annotations
import pandas as pd
import numpy as np
from dataclasses import dataclass
from typing import Dict

@dataclass
class StrategyParams:
    ema_fast: int = 20
    ema_slow: int = 50
    rsi_period: int = 14
    rsi_buy: float = 35.0
    rsi_sell: float = 65.0
    atr_period: int = 14

def ema(series: pd.Series, n: int) -> pd.Series:
    return series.ewm(span=n, adjust=False).mean()

def rsi(series: pd.Series, n: int) -> pd.Series:
    delta = series.diff()
    up = delta.clip(lower=0)
    down = -delta.clip(upper=0)
    gain = up.rolling(n).mean()
    loss = down.rolling(n).mean()
    rs = gain / (loss + 1e-12)
    return 100 - (100 / (1 + rs))

def atr(df: pd.DataFrame, n: int) -> pd.Series:
    high, low, close = df['high'], df['low'], df['close']
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()

def compute_indicators(df: pd.DataFrame, p: StrategyParams) -> pd.DataFrame:
    out = df.copy()
    out['ema_fast'] = ema(out['close'], p.ema_fast)
    out['ema_slow'] = ema(out['close'], p.ema_slow)
    out['rsi'] = rsi(out['close'], p.rsi_period)
    out['atr'] = atr(out, p.atr_period)
    return out

def generate_signals(df: pd.DataFrame, p: StrategyParams) -> pd.DataFrame:
    df = compute_indicators(df, p)
    df['trend_up'] = df['ema_fast'] > df['ema_slow']
    df['pullback'] = (df['rsi'] < p.rsi_buy) & df['trend_up']
    df['enter'] = df['pullback'] & df['rsi'].shift(1).notna() & (~df['pullback'].shift(1).fillna(False))
    df['exit'] = (~df['trend_up']) | (df['rsi'] > p.rsi_sell)
    return df

def backtest_long(df: pd.DataFrame, p: StrategyParams, risk_pct=0.01, atr_mult_sl=2.0, atr_mult_tp=3.0, initial_quote=1000.0) -> Dict:
    d = generate_signals(df.copy(), p)
    quote = initial_quote
    base = 0.0
    equity_curve = []
    in_pos = False
    sl = tp = 0.0

    for i in range(len(d)):
        row = d.iloc[i]
        price = row['close']
        atrv = row['atr']
        equity_curve.append(quote + base * price)

        if not in_pos:
            if row.get('enter', False) and atrv and atrv > 0:
                stop_dist = atr_mult_sl * atrv
                risk_amt = risk_pct * quote
                base_amt = max(0.0, risk_amt / stop_dist)
                cost = base_amt * price
                if cost > quote:
                    base_amt = quote / price
                if base_amt <= 0:
                    continue
                quote -= base_amt * price
                base += base_amt
                sl = price - atr_mult_sl * atrv
                tp = price + atr_mult_tp * atrv
                in_pos = True
        else:
            hit_sl = row['low'] <= sl if 'low' in d.columns else price <= sl
            hit_tp = row['high'] >= tp if 'high' in d.columns else price >= tp
            exit_signal = row.get('exit', False)
            if hit_sl or hit_tp or exit_signal:
                exit_price = sl if hit_sl else (tp if hit_tp else price)
                quote += base * exit_price
                base = 0.0
                in_pos = False

    final_eq = quote + base * d['close'].iloc[-1]
    ec = pd.Series(equity_curve)
    ret = ec.pct_change().fillna(0)
    sharpe = (ret.mean() / (ret.std() + 1e-12)) * (365**0.5) if len(ret) > 1 else 0.0
    netprofit = final_eq - initial_quote
    return {"final_equity": float(final_eq), "netprofit": float(netprofit), "sharpe": float(sharpe)}
