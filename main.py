"""Pump.fun confirmation bot (paper trading).

Wait for follow-through instead of chasing a fresh mint: a curve must
show real trades and real SOL before we take one small position, and
each mint gets at most one round trip, ever.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

STAKE = LAMPORTS_PER_SOL * 4 // 100          # 0.04 SOL per entry
MIN_CAP = LAMPORTS_PER_SOL // 200            # skip dust-sized buy caps
MIN_TRADES = 20                              # confirmation: activity
MIN_REAL_QUOTE = LAMPORTS_PER_SOL * 3 // 4   # confirmation: 0.75 SOL in
ENTRY_WINDOW = 6_000                         # slots; only young curves
MAX_HOLD = 18_000                            # slots; stale-curve exit
TAKE_PROFIT_X = 1.8
STOP_LOSS_X = 0.45
SLIPPAGE_BPS = 3_000                         # curves move fast
FEE_RESERVE = 2                              # tx fees kept aside on entry

_first_seen = {}   # mint -> slot where we first noticed it
_acted_on = set()  # mints already bought or sold: never touch again


def _note_sightings(state, batch):
    for event in batch.get("events", []):
        mint = event.get("mint")
        if mint and mint not in _first_seen:
            _first_seen[mint] = state.slot
    for mint in state.curves:
        _first_seen.setdefault(mint, state.slot)


def _value_lamports(curve, holding):
    """Spot value of a holding at the virtual-reserve price."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return (holding.token_amount * curve.virtual_quote_reserves
            // curve.virtual_token_reserves)


def _age_slots(state, mint):
    return state.slot - _first_seen.get(mint, state.slot)


def _exit_orders(state, budget):
    """Sell holdings at take-profit, stop-loss, or stale age."""
    orders = []
    for mint, holding in list(state.positions.items()):
        if len(orders) >= budget:
            break
        if holding.token_amount <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None and _age_slots(state, mint) <= MAX_HOLD:
            continue  # no data: value 0 would fake a stop-loss
        value = _value_lamports(curve, holding)
        cost = holding.cost_lamports
        hit_target = cost > 0 and value >= cost * TAKE_PROFIT_X
        hit_stop = cost > 0 and value <= cost * STOP_LOSS_X
        if not (hit_target or hit_stop or _age_slots(state, mint) > MAX_HOLD):
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": holding.token_amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        _acted_on.add(mint)
    return orders


def _confirmed(state, mint, curve):
    return (not curve.complete
            and curve.trades >= MIN_TRADES
            and curve.real_quote_reserves >= MIN_REAL_QUOTE
            and _age_slots(state, mint) <= ENTRY_WINDOW)


def _entry_orders(state, budget, open_slots):
    """Buy confirmed curves, strongest real-quote backing first."""
    if budget <= 0 or open_slots <= 0:
        return []
    candidates = [(mint, curve) for mint, curve in state.curves.items()
                  if mint not in _acted_on
                  and mint not in state.positions
                  and _confirmed(state, mint, curve)]
    candidates.sort(key=lambda item: (item[1].real_quote_reserves,
                                      item[1].trades), reverse=True)
    spendable = (state.free_cash_lamports()
                 - FEE_RESERVE * state.tx_fee_lamports())
    orders, planned = [], 0
    for mint, _curve in candidates:
        if len(orders) >= budget or len(orders) >= open_slots:
            break
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP:
            continue
        amount = min(STAKE, cap)
        if planned + amount > spendable:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        _acted_on.add(mint)
        planned += amount
    return orders


def on_batch(state, batch):
    """One decision round: exits first, then fill spare capacity."""
    _note_sightings(state, batch)
    caps = state.hello.get("caps", {})
    max_orders = caps.get("max_orders_per_batch", 0)
    if max_orders <= 0:
        return []
    orders = _exit_orders(state, max_orders)
    # Sells sent now have not settled, so they free no slot this batch.
    open_slots = caps.get("max_open_positions", 0) \
        - state.committed_position_count()
    orders += _entry_orders(state, max_orders - len(orders), open_slots)
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
