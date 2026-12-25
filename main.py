"""Pump.fun 6H paper sprint bot, confirmation-first edition.

Fresh coins are mostly noise, so this bot waits for proof:
at least twenty trades and three quarters of a SOL in real
quote reserves before it risks a small 0.04 SOL stake.
Exits bank strength near 1.8x cost and cut losers near
0.45x, so one bad coin cannot eat the whole book. Paper
only; the harness replays chain data, no real funds move.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 25              # 0.04 SOL per coin
MIN_CAP = SOL // 200           # skip dust-sized caps
MIN_TRADES = 20                # eight trades is noise; twenty is a crowd
MIN_REAL_QUOTE = SOL * 3 // 4  # 0.75 SOL of real reserves first
MAX_AGE_SLOTS = 6000           # fresh curves, time enough to prove it
TAKE_PROFIT_X100 = 180
STOP_LOSS_X100 = 45
SLIPPAGE_BPS = 3000

# Sanity: exits must bracket entry, stake stays small.
assert STOP_LOSS_X100 < 100 < TAKE_PROFIT_X100
assert STAKE * 10 < SOL

seen = {}        # mint -> slot first seen
decided = set()  # mints already bought or passed for good
sold = set()     # mints with an exit already sent


def _value_x100(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
        return None
    value = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return value * 100 // holding.cost_lamports


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    for e in batch["events"]:
        if e["event"] == "CreateEvent" and e["mint"] not in seen:
            seen[e["mint"]] = state.slot

    # Exits first: bank strength, cut losers, respect the order cap.
    for mint, holding in list(state.positions.items()):
        if mint in sold or len(orders) >= caps["max_orders_per_batch"]:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        x100 = _value_x100(state, mint, holding)
        if x100 is None:
            continue
        # A stale curve that never graduated is dead weight: leave
        # after three entry windows even between the price exits.
        stale = state.slot - seen.get(mint, state.slot) > MAX_AGE_SLOTS * 3
        if x100 >= TAKE_PROFIT_X100 or x100 <= STOP_LOSS_X100 or stale:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            sold.add(mint)

    # Entries: only curves that already drew a real crowd.
    for mint, first_slot in list(seen.items()):
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        if mint in decided or mint in state.positions:
            continue
        if state.slot - first_slot > MAX_AGE_SLOTS:
            decided.add(mint)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            decided.add(mint)
            continue
        if curve.trades < MIN_TRADES or curve.real_quote_reserves < MIN_REAL_QUOTE:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP:
            continue
        amount = min(cap, STAKE)
        # Keep one extra tx fee in reserve so a later exit order
        # is never stranded for want of fee cash.
        if free < amount + tx * 2:
            break
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        decided.add(mint)
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
