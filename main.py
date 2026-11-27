"""Tide: a two-window momentum paper bot for the pump.fun replay sprint.

Strategy, in one paragraph: watch every new bonding curve for its first
minutes, keep only the coins where buyers are still piling in (at least
8 distinct buyers and 8 buy trades with 3 SOL net inflow inside a
180-slot window, buys at least 60% of the gross flow, and the inflow
still positive in the most recent 60 slots, so the push is live and not
stale), price already up 3% to 60% from first sight, real SOL reserves
above 1 SOL, coin younger than 1200 slots. Buy one small fixed 0.04 SOL
stake, one shot per coin, at most six positions open. Get out fast on a
take-profit (+20%), a stop-loss (-8%), a trailing give-back (arms at
+15%, fires on an 8% pullback off the peak), or a 360-slot time limit,
whichever comes first, so a single bad coin can never hurt the account
and the bot keeps cycling through fresh coins for the whole 24 hours.

Rules the code obeys, because the grader executes it twice and the two
action logs must match byte for byte:
- integer math only, no floats, no clock, no environment, no randomness;
- every window is measured in slots, never in wall time;
- dicts are only ever iterated in insertion order, sets are only ever
  counted, never iterated.

Wire protocol: agent-fun/replay/v2, spoken through the kit's Python shim
in vendor/makefun_bot.py (copied from this competition's kit sdk/python,
as its docstring instructs; the shim owns the wire, this file only
decides). The grader runs it as ``python3 -P -s /bot/main.py`` with
``PYTHONHASHSEED=0``.

Fees this bot prices in: about 1.25% of size per side (protocol plus
creator, fallback bps) plus 105,000 lamports of tx fees per order. A
0.04 SOL stake therefore needs roughly a 3.5% round-trip move to break
even, which is why the take-profit (+20%) sits well above the stop
(-8%): small wins must pay for the losers and the fees.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves this dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tunables (all in lamports, slots, or basis points) -------------------
STAKE_LAMPORTS = 40_000_000           # 0.04 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000         # guardrail: a round trip needs >= 0.01 SOL
WINDOW_SLOTS = 180                    # flow window, about 72 seconds of slots
RECENT_SLOTS = 60                     # recent window: the push must still be live
MIN_NET_BUY_LAMPORTS = 3_000_000_000    # >= 3 SOL net buys inside the window
MIN_RECENT_NET_LAMPORTS = 1_000_000_000  # >= 1 SOL net buys in the recent window
MIN_BUYERS = 8                        # distinct buyers inside the window
MIN_BUYS = 8                          # buy trades inside the window
MIN_BUY_SHARE_BPS = 6000              # buys >= 60% of gross flow (net*2 >= gross)
MIN_UP_BPS = 300                      # price up at least 3% from first sight
MAX_UP_BPS = 6000                     # ... but no more than 60% (already mooned)
MAX_AGE_SLOTS = 1200                  # only coins created within ~8 minutes
MIN_REAL_SOL_LAMPORTS = 1_000_000_000   # real SOL reserves floor, avoids dust
TAKE_PROFIT_BPS = 2000                # sell at +20% over entry price
STOP_LOSS_BPS = 800                   # sell at -8% under entry price
TRAIL_TRIGGER_BPS = 1500              # trailing exit arms at +15%
TRAIL_GIVEBACK_BPS = 800              # ... then sells on an 8% pullback off peak
MAX_HOLD_SLOTS = 360                  # time exit, about 144 seconds
MAX_SLIPPAGE_BPS = 1000               # 10% slippage cap on every order
DEAD_DROP_BPS = 1000                  # 10% under first price: momentum is gone
MAX_POSITIONS = 6                     # at most six coins held at once


def _price_up_bps(first_q, first_t, now_q, now_t):
    """Basis points the price moved from (first_q / first_t) to (now_q / now_t).

    Integer cross-multiplication: (now_q * first_t * 10000) // (first_q * now_t) - 10000.
    Returns None when either price is not positive.
    """
    if first_q <= 0 or first_t <= 0 or now_q <= 0 or now_t <= 0:
        return None
    return (now_q * first_t * 10000) // (first_q * now_t) - 10000


class Coin:
    """Everything the bot remembers about one mint."""

    __slots__ = (
        "mint", "created_slot", "first_q", "first_t",
        "peak_q", "peak_t", "flow", "bought", "dead",
        "entry_slot", "entry_q", "entry_t",
    )

    def __init__(self, mint, slot, q, t):
        self.mint = mint
        self.created_slot = slot
        self.first_q = q
        self.first_t = t
        self.peak_q = q
        self.peak_t = t
        # Flow entries: (slot, signed_sol_lamports, user, is_buy), oldest first.
        self.flow = []
        self.bought = False
        self.dead = False
        self.entry_slot = -1
        self.entry_q = 0
        self.entry_t = 0

    def note_trade(self, slot, signed_lamports, user, is_buy):
        self.flow.append((slot, signed_lamports, user, is_buy))

    def prune(self, slot):
        """Drop flow older than the window; flow stays oldest-first."""
        cutoff = slot - WINDOW_SLOTS
        flow = self.flow
        i = 0
        while i < len(flow) and flow[i][0] < cutoff:
            i += 1
        if i:
            del flow[:i]

    def window_stats(self, slot):
        """(net, buys, distinct_buyers, gross, recent_net) over the window."""
        net = 0
        buys = 0
        gross = 0
        recent_net = 0
        buyers = set()
        recent_cutoff = slot - RECENT_SLOTS
        for trade_slot, signed, user, is_buy in self.flow:
            if is_buy:
                net += signed
                gross += signed
                buys += 1
                buyers.add(user)
                if trade_slot >= recent_cutoff:
                    recent_net += signed
            else:
                net -= signed
                if trade_slot >= recent_cutoff:
                    recent_net -= signed
        return net, buys, len(buyers), gross, recent_net


class Tide:
    def __init__(self):
        # Insertion-ordered: first-seen order, never re-sorted.
        self.coins = {}

    def _register(self, mint, slot, q, t):
        coin = self.coins.get(mint)
        if coin is None and q > 0 and t > 0:
            coin = Coin(mint, slot, q, t)
            self.coins[mint] = coin
        return coin

    def on_batch(self, state, batch):
        slot = batch["slot"]
        orders = []

        # 1. Register every curve the shim knows, at its current price, so a
        # coin first seen through a mark (not an event) still gets a first price.
        for mint, curve in state.curves.items():
            if mint not in self.coins:
                self._register(mint, slot, curve.virtual_quote_reserves,
                               curve.virtual_token_reserves)

        # 2. Fold this batch's events into flow, in event order.
        seen_this_batch = []
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                coin = self._register(mint, e["slot"],
                                      int(e["virtual_quote_reserves"]),
                                      int(e["virtual_token_reserves"]))
                if coin is not None and coin.created_slot > e["slot"]:
                    coin.created_slot = e["slot"]
            elif kind == "TradeEvent":
                coin = self._register(mint, e["slot"],
                                      int(e["virtual_quote_reserves"]),
                                      int(e["virtual_token_reserves"]))
                if coin is not None:
                    coin.note_trade(e["slot"], int(e["sol_amount"]),
                                    e["user"], bool(e["is_buy"]))
            else:  # CompleteEvent (or anything else): curve is done.
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.dead = True
            if mint not in seen_this_batch:
                seen_this_batch.append(mint)

        # 3. Exits first: sells free the position slots buys need.
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        for mint, holding in list(state.positions.items()):
            if len(orders) >= max_orders:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue  # harness closes completed curves itself
            coin = self.coins.get(mint)
            if coin is None or coin.entry_slot < 0:
                continue
            q = curve.virtual_quote_reserves
            t = curve.virtual_token_reserves
            if q <= 0 or t <= 0:
                continue
            tokens = holding.token_amount
            cost = holding.cost_lamports
            # Track the peak price while holding.
            peak_move = _price_up_bps(coin.peak_q, coin.peak_t, q, t)
            if peak_move is not None and peak_move > 0:
                coin.peak_q = q
                coin.peak_t = t
            # value vs cost, all integer cross-multiplication.
            if tokens * q * 10000 >= cost * t * (10000 + TAKE_PROFIT_BPS):
                reason = "take-profit"
            elif tokens * q * 10000 <= cost * t * (10000 - STOP_LOSS_BPS):
                reason = "stop-loss"
            elif slot - coin.entry_slot >= MAX_HOLD_SLOTS:
                reason = "time-exit"
            elif (
                coin.peak_q * coin.entry_t * 10000
                >= coin.entry_q * coin.peak_t * (10000 + TRAIL_TRIGGER_BPS)
                and q * coin.peak_t * 10000
                <= coin.peak_q * t * (10000 - TRAIL_GIVEBACK_BPS)
            ):
                reason = "trailing"
            else:
                continue
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": tokens,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            print(f"exit {mint[:8]} {reason} slot={slot}", file=sys.stderr)

        # 4. Entries: one shot per coin, in the order its events arrived.
        if len(orders) < max_orders:
            tx = state.tx_fee_lamports()
            free = state.free_cash_lamports()
            slots_open = min(
                MAX_POSITIONS - state.committed_position_count(),
                state.hello["caps"]["max_open_positions"]
                - state.committed_position_count(),
            )
            for mint in seen_this_batch:
                if len(orders) >= max_orders or slots_open <= 0:
                    break
                coin = self.coins.get(mint)
                if coin is None or coin.bought or coin.dead:
                    continue
                if mint in state.positions:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if slot - coin.created_slot > MAX_AGE_SLOTS:
                    coin.dead = True
                    continue
                q = curve.virtual_quote_reserves
                t = curve.virtual_token_reserves
                if q <= 0 or t <= 0:
                    continue
                up = _price_up_bps(coin.first_q, coin.first_t, q, t)
                if up is None:
                    continue
                if up < MIN_UP_BPS:
                    # Too early or flat: keep watching unless it is falling.
                    if up <= -DEAD_DROP_BPS:
                        coin.dead = True
                    continue
                if up > MAX_UP_BPS:
                    coin.dead = True  # already mooned, chasing it loses
                    continue
                if curve.real_quote_reserves < MIN_REAL_SOL_LAMPORTS:
                    continue
                coin.prune(slot)
                net, buys, buyers, gross, recent_net = coin.window_stats(slot)
                if buys < MIN_BUYS or buyers < MIN_BUYERS:
                    continue
                if net < MIN_NET_BUY_LAMPORTS:
                    continue
                if recent_net < MIN_RECENT_NET_LAMPORTS:
                    continue  # the push has gone stale
                if net * 10000 < gross * MIN_BUY_SHARE_BPS:
                    continue  # sellers are matching the buyers: no edge
                cap = state.max_buy_lamports(mint)
                amount = min(STAKE_LAMPORTS, cap)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if free < amount + tx:
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                coin.bought = True
                coin.entry_slot = slot
                coin.entry_q = q
                coin.entry_t = t
                free -= amount + tx
                slots_open -= 1
                print(
                    f"enter {mint[:8]} net={net} buys={buys} buyers={buyers} "
                    f"recent={recent_net} up_bps={up} slot={slot}",
                    file=sys.stderr,
                )

        return orders


def on_hello(state):
    print(
        f"hello seed={state.hello['seed']} "
        f"capital={state.hello['capital']['lamports']} "
        f"caps={state.hello['caps']}",
        file=sys.stderr,
    )


def main():
    tide = Tide()
    makefun_bot.run(tide.on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
