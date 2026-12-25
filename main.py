"""Confirmation-gated pump.fun paper trader.

Operating idea, in one breath: ignore a brand-new curve until
other buyers have already shown up in size, take a modest
position, then leave on a pre-set gain, a pre-set loss, or
old age.  Nothing here talks to a wallet; a replay harness
feeds batches in and collects the orders handed back.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402

# --- tuning knobs -------------------------------------------------
# All money amounts are lamports.  Percentages for the exit
# band are stored multiplied by 100 to keep arithmetic integral.
UNIT = makefun_bot.LAMPORTS_PER_SOL
POSITION_SIZE = UNIT // 25          # 0.04 SOL
SMALLEST_ACCEPTABLE_CAP = UNIT // 200
CROWD_SIZE = 20                     # trades required pre-entry
RESERVE_FLOOR = UNIT * 3 // 4       # 0.75 SOL real quote reserves
ENTRY_WINDOW_SLOTS = 6000
GAIN_EXIT_PCT = 180                 # 1.80x cost
LOSS_EXIT_PCT = 45                  # 0.45x cost
TOLERATED_SLIPPAGE_BPS = 3000


class ConfirmationBook:
    """Mutable memory carried from one replay batch to the next."""

    def __init__(self):
        self.first_seen_at = {}   # mint -> slot of its CreateEvent
        self.judged = set()       # bought already, or ruled out forever
        self.exited = set()       # sell order already emitted

    # -- intake ----------------------------------------------------
    def register_creations(self, state, batch):
        for event in batch["events"]:
            if event["event"] != "CreateEvent":
                continue
            self.first_seen_at.setdefault(event["mint"], state.slot)

    # -- valuation -------------------------------------------------
    @staticmethod
    def mark_percent(state, mint, holding):
        """Current value as a percentage of cost, or None if unknowable."""
        curve = state.curves.get(mint)
        if curve is None:
            return None
        if curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
            return None
        marked = (
            holding.token_amount
            * curve.virtual_quote_reserves
            // curve.virtual_token_reserves
        )
        return marked * 100 // holding.cost_lamports

    # -- selling ---------------------------------------------------
    def collect_exits(self, state, order_budget):
        outgoing = []
        for mint, holding in list(state.positions.items()):
            if len(outgoing) >= order_budget:
                break
            if mint in self.exited:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            pct = self.mark_percent(state, mint, holding)
            if pct is None:
                continue
            born = self.first_seen_at.get(mint, state.slot)
            too_old = state.slot - born > ENTRY_WINDOW_SLOTS * 3
            if pct >= GAIN_EXIT_PCT or pct <= LOSS_EXIT_PCT or too_old:
                outgoing.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": holding.token_amount,
                        "max_slippage_bps": TOLERATED_SLIPPAGE_BPS,
                    }
                )
                self.exited.add(mint)
        return outgoing

    # -- buying ----------------------------------------------------
    def collect_entries(self, state, order_budget, room, cash, fee):
        outgoing = []
        for mint, born in list(self.first_seen_at.items()):
            if len(outgoing) >= order_budget or room <= 0:
                break
            if mint in self.judged or mint in state.positions:
                continue
            if state.slot - born > ENTRY_WINDOW_SLOTS:
                self.judged.add(mint)
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                self.judged.add(mint)
                continue
            # Not proven yet is not the same as disproven: leave
            # the mint unjudged so a later batch can reconsider it.
            if curve.trades < CROWD_SIZE:
                continue
            if curve.real_quote_reserves < RESERVE_FLOOR:
                continue
            ceiling = state.max_buy_lamports(mint)
            if ceiling < SMALLEST_ACCEPTABLE_CAP:
                continue
            spend = min(ceiling, POSITION_SIZE)
            # Hold back two fees: one pays for this buy, the
            # other stays available for the eventual sell.
            if cash < spend + fee * 2:
                break
            outgoing.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": spend,
                    "max_slippage_bps": TOLERATED_SLIPPAGE_BPS,
                }
            )
            self.judged.add(mint)
            cash -= spend + fee
            room -= 1
        return outgoing

    # -- one batch -------------------------------------------------
    def handle(self, state, batch):
        self.register_creations(state, batch)
        caps = state.hello["caps"]
        per_batch = caps["max_orders_per_batch"]
        room = caps["max_open_positions"] - state.committed_position_count()

        # Sells are assembled ahead of buys so that, when the
        # per-batch order allowance is tight, leaving a position
        # is never crowded out by opening a new one.
        orders = self.collect_exits(state, per_batch)
        orders += self.collect_entries(
            state,
            per_batch - len(orders),
            room,
            state.free_cash_lamports(),
            state.tx_fee_lamports(),
        )
        return orders


_BOOK = ConfirmationBook()


def on_batch(state, batch):
    return _BOOK.handle(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
