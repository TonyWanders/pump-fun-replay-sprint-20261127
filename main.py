"""Tide: a two-window momentum paper bot for the pump.fun replay sprint.

The idea: watch every new bonding curve for its first minutes and buy
only the ones where buyers are still piling in right now. A coin
qualifies when, inside a 180-slot window, at least 8 distinct buyers
made at least 8 buy trades with at least 3 SOL of net inflow, buys are
at least 60% of the gross flow, and the most recent 60 slots still show
at least 1 SOL of net inflow, so the push is live rather than stale.
On top of that the price must already be up 3% to 60% from first sight,
real SOL reserves must clear 1 SOL, and the coin must be younger than
1200 slots. One fixed 0.04 SOL stake per coin, one shot each, at most
six positions open at once. Exits come fast: take-profit at +20%,
stop-loss at -8%, a trailing give-back (arms once the price is +15%
over entry, sells on an 8% pullback off the peak), or a 360-slot time
limit, whichever hits first, so one bad coin can never hurt the account
and the bot keeps cycling through fresh coins for the whole 24 hours.

Determinism rules, because the grader runs the bot twice and the two
action logs must match byte for byte:
- integer math only, no floats, no clock, no environment, no randomness;
- every window is measured in slots, never in wall time;
- dicts are only ever iterated in insertion order, sets are only ever
  counted, never iterated.

Wire protocol: agent-fun/replay/v2, spoken through the kit's Python
shim in vendor/makefun_bot.py (copied from this competition's kit
sdk/python, as its docstring instructs; the shim owns the wire, this
file only decides). The grader runs it as ``python3 -P -s /bot/main.py``
with ``PYTHONHASHSEED=0``.

Fees this bot prices in: about 1.25% of size per side (protocol plus
creator, fallback bps) plus 105,000 lamports of tx fees per order. A
0.04 SOL stake therefore needs roughly a 3.5% round-trip move to break
even, which is why the take-profit (+20%) sits well above the stop
(-8%): small wins must pay for the losers and the fees.
"""

import os
import sys


def _vendor_dir():
    """Directory holding the kit's Python shim, for the -P import path."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")


sys.path.insert(0, _vendor_dir())

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves this dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tunables (all in lamports, slots, or basis points) -------------------
STAKE_LAMPORTS = 40_000_000             # 0.04 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000           # guardrail: a round trip needs >= 0.01 SOL
WINDOW_SLOTS = 180                      # flow window, about 72 seconds of slots
RECENT_SLOTS = 60                       # recent window: the push must still be live
MIN_NET_BUY_LAMPORTS = 3_000_000_000    # >= 3 SOL net buys inside the window
MIN_RECENT_NET_LAMPORTS = 1_000_000_000  # >= 1 SOL net buys in the recent window
MIN_BUYERS = 8                          # distinct buyers inside the window
MIN_BUYS = 8                            # buy trades inside the window
MIN_BUY_SHARE_BPS = 6000                # buys >= 60% of gross flow (net*2 >= gross)
MIN_UP_BPS = 300                        # price up at least 3% from first sight
MAX_UP_BPS = 6000                       # ... but no more than 60% (already mooned)
MAX_AGE_SLOTS = 1200                    # only coins created within ~8 minutes
MIN_REAL_SOL_LAMPORTS = 1_000_000_000   # real SOL reserves floor, avoids dust
TAKE_PROFIT_BPS = 2000                  # sell at +20% over entry price
STOP_LOSS_BPS = 800                     # sell at -8% under entry price
TRAIL_TRIGGER_BPS = 1500                # trailing exit arms at +15%
TRAIL_GIVEBACK_BPS = 800                # ... then sells on an 8% pullback off peak
MAX_HOLD_SLOTS = 360                    # time exit, about 144 seconds
MAX_SLIPPAGE_BPS = 1000                 # 10% slippage cap on every order
DEAD_DROP_BPS = 1000                    # 10% under first price: momentum is gone
MAX_POSITIONS = 6                       # at most six coins held at once


def _price_move_bps(first_q, first_t, now_q, now_t):
    """Basis points the price moved from (first_q / first_t) to (now_q / now_t).

    Integer cross-multiplication: (now_q * first_t * 10000) // (first_q * now_t) - 10000.
    Returns None when either price is not positive.
    """
    if first_q <= 0 or first_t <= 0 or now_q <= 0 or now_t <= 0:
        return None
    return (now_q * first_t * 10000) // (first_q * now_t) - 10000


def _buy_order(mint, amount):
    """A buy order dict: fixed stake, capped slippage."""
    return {
        "side": "buy",
        "mint": mint,
        "quote_lamports": amount,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _sell_order(mint, tokens):
    """A sell order dict: dump the whole holding, capped slippage."""
    return {
        "side": "sell",
        "mint": mint,
        "token_amount": tokens,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


class WindowFlow:
    """Totals over the flow window, in lamports and counts."""

    __slots__ = ("net", "buys", "buyers", "gross", "recent_net")

    def __init__(self, net, buys, buyers, gross, recent_net):
        self.net = net
        self.buys = buys
        self.buyers = buyers
        self.gross = gross
        self.recent_net = recent_net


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

    def record_trade(self, slot, signed_lamports, user, is_buy):
        self.flow.append((slot, signed_lamports, user, is_buy))

    def drop_stale(self, slot):
        """Drop flow older than the window; flow stays oldest-first."""
        cutoff = slot - WINDOW_SLOTS
        flow = self.flow
        i = 0
        while i < len(flow) and flow[i][0] < cutoff:
            i += 1
        if i:
            del flow[:i]

    def window_flow(self, slot):
        """WindowFlow over the window ending at slot."""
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
        return WindowFlow(net, buys, len(buyers), gross, recent_net)

    def screen_entry(self, slot, q, t, real_quote):
        """Price/age/reserves screen for a fresh buy.

        Returns the price move in basis points when the coin passes, else
        None. Marks the coin dead exactly where the old inline screen did:
        too old, fallen too far, or already mooned.
        """
        if slot - self.created_slot > MAX_AGE_SLOTS:
            self.dead = True
            return None
        up = _price_move_bps(self.first_q, self.first_t, q, t)
        if up is None:
            return None
        if up < MIN_UP_BPS:
            # Too early or flat: keep watching unless it is falling.
            if up <= -DEAD_DROP_BPS:
                self.dead = True
            return None
        if up > MAX_UP_BPS:
            self.dead = True  # already mooned, chasing it loses
            return None
        if real_quote < MIN_REAL_SOL_LAMPORTS:
            return None
        return up

    def flow_ready(self, slot):
        """Prune, total the window, and apply the four flow gates.

        Returns (ready, flow): ready is True only when the window shows
        enough buyers, enough buy trades, enough net inflow overall and
        recently, and buys dominating the gross flow.
        """
        self.drop_stale(slot)
        flow = self.window_flow(slot)
        if flow.buys < MIN_BUYS or flow.buyers < MIN_BUYERS:
            return False, flow
        if flow.net < MIN_NET_BUY_LAMPORTS:
            return False, flow
        if flow.recent_net < MIN_RECENT_NET_LAMPORTS:
            return False, flow  # the push has gone stale
        if flow.net * 10000 < flow.gross * MIN_BUY_SHARE_BPS:
            return False, flow  # sellers are matching the buyers: no edge
        return True, flow

    def exit_reason(self, slot, tokens, cost, q, t):
        """Which exit fires for a held position, or None to keep holding.

        Checks in order: take-profit, stop-loss, time exit, trailing.
        Also tracks the peak price while holding.
        """
        # Track the peak price while holding.
        peak_move = _price_move_bps(self.peak_q, self.peak_t, q, t)
        if peak_move is not None and peak_move > 0:
            self.peak_q = q
            self.peak_t = t
        # value vs cost, all integer cross-multiplication.
        if tokens * q * 10000 >= cost * t * (10000 + TAKE_PROFIT_BPS):
            return "take-profit"
        if tokens * q * 10000 <= cost * t * (10000 - STOP_LOSS_BPS):
            return "stop-loss"
        if slot - self.entry_slot >= MAX_HOLD_SLOTS:
            return "time-exit"
        if (
            self.peak_q * self.entry_t * 10000
            >= self.entry_q * self.peak_t * (10000 + TRAIL_TRIGGER_BPS)
            and q * self.peak_t * 10000
            <= self.peak_q * t * (10000 - TRAIL_GIVEBACK_BPS)
        ):
            return "trailing"
        return None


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

    def _register_curves(self, state, slot):
        """Register every curve the shim knows, at its current price, so a
        coin first seen through a mark (not an event) still gets a first price."""
        for mint, curve in state.curves.items():
            if mint not in self.coins:
                self._register(mint, slot, curve.virtual_quote_reserves,
                               curve.virtual_token_reserves)

    def _fold_events(self, state, batch):
        """Fold this batch's events into flow, in event order.

        Returns the mints seen this batch, in first-appearance order.
        """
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
                    coin.record_trade(e["slot"], int(e["sol_amount"]),
                                      e["user"], bool(e["is_buy"]))
            else:  # CompleteEvent (or anything else): curve is done.
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.dead = True
            if mint not in seen_this_batch:
                seen_this_batch.append(mint)
        return seen_this_batch

    def _close_positions(self, state, slot, orders, max_orders):
        """Exits first: sells free the position slots buys need."""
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
            reason = coin.exit_reason(slot, holding.token_amount,
                                      holding.cost_lamports, q, t)
            if reason is None:
                continue
            orders.append(_sell_order(mint, holding.token_amount))
            print(f"exit {mint[:8]} {reason} slot={slot}", file=sys.stderr)

    def _open_positions(self, state, slot, orders, max_orders, seen):
        """Entries: one shot per coin, in the order its events arrived."""
        if len(orders) >= max_orders:
            return
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        slots_open = min(
            MAX_POSITIONS - state.committed_position_count(),
            state.hello["caps"]["max_open_positions"]
            - state.committed_position_count(),
        )
        for mint in seen:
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
            q = curve.virtual_quote_reserves
            t = curve.virtual_token_reserves
            if q <= 0 or t <= 0:
                continue
            up = coin.screen_entry(slot, q, t, curve.real_quote_reserves)
            if up is None:
                continue
            ready, flow = coin.flow_ready(slot)
            if not ready:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(STAKE_LAMPORTS, cap)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx:
                continue
            orders.append(_buy_order(mint, amount))
            coin.bought = True
            coin.entry_slot = slot
            coin.entry_q = q
            coin.entry_t = t
            free -= amount + tx
            slots_open -= 1
            print(
                f"enter {mint[:8]} net={flow.net} buys={flow.buys} "
                f"buyers={flow.buyers} recent={flow.recent_net} "
                f"up_bps={up} slot={slot}",
                file=sys.stderr,
            )

    def on_batch(self, state, batch):
        slot = batch["slot"]
        orders = []
        max_orders = state.hello["caps"]["max_orders_per_batch"]

        self._register_curves(state, slot)
        seen = self._fold_events(state, batch)
        self._close_positions(state, slot, orders, max_orders)
        self._open_positions(state, slot, orders, max_orders, seen)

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
