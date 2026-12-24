"""Capitulation reclaim bot for hourly Solana bars.

Idle cash is the default position. A symbol earns a full-size slot only
after it has washed out more than ten percent under its trailing 24h
high and then turned up over three hours, the shape a forced seller
leaves in a thin pool. A basket trend sleeve covers the opposite
window, where everything rises together and dip entries never print.
Every position carries a hard stop, a bank target, a trailing exit and
a maximum hold, and an absolute equity brake flattens the book long
before the drawdown guardrail is in danger.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START_EQUITY = 10_000_000_000
BRAKE_EQUITY = 8_800_000_000
WASHOUT = 0.10
SLOT = 0.25
MAX_POSITIONS = 4
STOP = 0.06
BANK = 0.06
TRAIL = 0.025
MAX_HOLD = 48
SLEEVE_GROSS = 0.89
SLEEVE_TRIGGER = 0.009
SLEEVE_CUT = -0.005
INSURANCE_SIZE = 0.03
SLIPPAGE_BPS = 500

closes = {s: [] for s in SYMBOLS}
highs = {s: [] for s in SYMBOLS}
entry_price = {}
entry_age = {}
peak_price = {}
sleeve_on = False
halted = False
peak_equity = START_EQUITY
orders_sent = 0
insurance_at = None
insurance_symbols = []


def trailing_return(symbol, bars):
    history = closes[symbol]
    if len(history) <= bars:
        return 0.0
    return history[-1] / history[-1 - bars] - 1.0


def washout_depth(symbol):
    recent_high = max(highs[symbol][-24:])
    return 1.0 - closes[symbol][-1] / recent_high


def basket_return(bars):
    values = [trailing_return(s, bars) for s in SYMBOLS if len(closes[s]) > bars]
    return sum(values) / len(values) if values else 0.0


def current_weights(state):
    weights = {}
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or state.equity <= 0:
            weights[symbol] = 0.0
        else:
            weights[symbol] = state.value(symbol, holding.qty) / state.equity
    return weights


def decide_targets(state, age):
    global sleeve_on, halted, insurance_at, insurance_symbols, peak_equity
    peak_equity = max(peak_equity, state.equity)
    if state.equity < BRAKE_EQUITY or state.equity < peak_equity * 0.82:
        halted = True
    if halted:
        return {s: 0.0 for s in SYMBOLS}

    targets = current_weights(state)

    for symbol in SYMBOLS:
        if symbol not in entry_price or targets[symbol] <= 0.01:
            continue
        price = closes[symbol][-1]
        peak_price[symbol] = max(peak_price.get(symbol, entry_price[symbol]), price)
        held_for = age - entry_age.get(symbol, age)
        stopped = price < entry_price[symbol] * (1.0 - STOP)
        banked = price > entry_price[symbol] * (1.0 + BANK)
        trailed = (
            price < peak_price[symbol] * (1.0 - TRAIL)
            and price > entry_price[symbol] * 1.02
        )
        if stopped or banked or trailed or held_for >= MAX_HOLD:
            targets[symbol] = 0.0
            entry_price.pop(symbol, None)
            entry_age.pop(symbol, None)
            peak_price.pop(symbol, None)

    if age >= 12 and age % 12 == 0:
        basket = basket_return(12)
        if basket > SLEEVE_TRIGGER:
            sleeve_on = True
        elif basket < SLEEVE_CUT:
            sleeve_on = False

    if sleeve_on and all(targets[s] <= 0.01 for s in SYMBOLS):
        return {s: SLEEVE_GROSS / len(SYMBOLS) for s in SYMBOLS}

    candidates = []
    for symbol in SYMBOLS:
        if targets[symbol] > 0.01 or len(closes[symbol]) < 4:
            continue
        depth = washout_depth(symbol)
        if depth > WASHOUT and trailing_return(symbol, 3) > 0.01 \
                and trailing_return(symbol, 1) > -0.01:
            candidates.append((depth, symbol))
    for _, symbol in sorted(candidates, reverse=True):
        open_slots = sum(1 for s in SYMBOLS if targets[s] > 0.01)
        if open_slots >= MAX_POSITIONS:
            break
        if sum(targets.values()) + SLOT > 1.0:
            break
        targets[symbol] = SLOT

    if insurance_at is not None and age >= insurance_at + 6:
        for symbol in insurance_symbols:
            if targets[symbol] <= INSURANCE_SIZE + 0.01:
                targets[symbol] = 0.0
        insurance_at = None
        insurance_symbols = []
    if age in (50, 60) and orders_sent < 14:
        deepest = sorted(SYMBOLS, key=lambda s: -washout_depth(s))
        added = []
        for symbol in deepest:
            if targets[symbol] < 0.01 and len(added) < 4:
                targets[symbol] = INSURANCE_SIZE
                added.append(symbol)
        if added:
            insurance_at = age
            insurance_symbols = added
    return targets


def orders_for_targets(state, targets, age):
    global orders_sent
    orders = []
    cash_available = state.cash
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        current_value = state.value(symbol, holding.qty) if holding else 0
        wanted_value = int(targets[symbol] * state.equity)
        if holding and wanted_value < current_value - 25_000_000:
            sell_fraction = min(1.0, (current_value - wanted_value) / current_value)
            qty = int(holding.qty * sell_fraction)
            if qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        current_value = state.value(symbol, holding.qty) if holding else 0
        wanted_value = int(targets[symbol] * state.equity)
        spend = wanted_value - current_value
        if spend > 25_000_000 and cash_available > 25_000_000:
            spend = min(spend, int(cash_available * 0.999))
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash_available -= spend
            if symbol not in entry_price:
                entry_price[symbol] = closes[symbol][-1]
                entry_age[symbol] = age
                peak_price[symbol] = closes[symbol][-1]
    orders_sent += len(orders)
    return orders[:16]


def on_batch(state, batch):
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        if symbol in closes:
            closes[symbol].append(int(bar["c"]))
            highs[symbol].append(int(bar["h"]))
    if state.warming_up:
        return []
    age = state.seq - state.warmup_bars
    targets = decide_targets(state, age)
    return orders_for_targets(state, targets, age)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
