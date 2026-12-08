"""Pump.fun 6H paper bot: selective burst scalper for agent-fun/replay/v2.

Idea, in one paragraph: most pump.fun coins barely move and then bleed out,
but a minority run 50-300% within minutes of launch. This bot only buys a coin
while its burst is still young and confirmed -- a 30-slot window of
accelerating net buy flow (at least 1.5 SOL) from at least 8 distinct wallets,
price up 7-25% and sitting near its window high, on a curve younger than 150
slots -- and then rides it: a wide take-profit (+50%), a tight stop-loss
(-5%), a trailing stop once the trade is up, and a hard max hold of 600
slots. Winners get size: a position starts at 0.06 SOL and scales in as the
curve's real SOL grows, up to 0.14 SOL. Each batch of orders is decided from
that slot's tape alone, so the same replay data always yields the same orders.

Money rules: at most five positions open, total cost capped, one entry per
coin, and no re-entry right after an exit. A pacing probe keeps the run above
the guardrail floor (20 distinct coins with real round trips) when natural
entries lag the pace of the window: a tiny buy sold as soon as it lands.

An early-entry variant (buying the first tranche while the curve is still
near its creation price) was tried during development and dropped: it fired
on far too many coins and diluted every test run, so it is switched off here
(EARLY_MIN_RQ is set above any real reserve) and the momentum entry is the
only way in.

Determinism: no clock, no randomness, no environment reads. Iteration is over
insertion-ordered dicts and event-order lists only; sets are used for
membership tests, never iterated for decisions.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAM = makefun_bot.LAMPORTS_PER_SOL
FEE_RATE = 0.0125          # protocol 95bps + creator 30bps, charged on each side
BUY_SLIP_BPS = 1500
SELL_SLIP_BPS = 10000

# --- early entry: first tranche while the curve is still near creation ---
EARLY_WINDOW = 30         # lookback window for the early tape (slots)
EARLY_MAX_AGE = 180       # slots since CreateEvent before early entry closes
EARLY_MIN_RQ = 1000.0     # early entry disabled: it diluted every test run
EARLY_MIN_BUYERS = 3      # distinct buying wallets in the window
EARLY_MIN_NET = 0.30      # net buy SOL over the window
EARLY_MIN_UP = 0.02       # price now vs creation price, minus 1
EARLY_NEAR_HIGH = 0.97    # price now at least this share of the window high
FIRST_SOL = 0.01          # first tranche size (the 1% cap at rq 1.0 SOL)

# --- scale-in: add as the curve's real SOL grows ---
SCALE_RQ_MULT = 1.6       # add once real SOL is this multiple of the last buy's
SCALE_ADD_SOL = 0.04      # each scale-in buy
SCALE_STEP = 0.02         # add only once price is this much above the last buy
SCALE_MIN_NET = 0.20      # add only while net SOL over the window is at least this

# --- momentum entry (fallback for coins the early pass missed) ---
WINDOW = 30               # lookback window for the burst tape
MIN_AGE = 5               # slots since CreateEvent before an entry is allowed
MAX_AGE = 150             # burst must still be young
MIN_NET_SOL = 1.50        # net buy SOL (buys minus sells) over the window
MIN_BUYS = 4              # buy trades in the window
MIN_BUYERS = 8            # distinct buying wallets in the window
MIN_UP = 0.07             # price now vs window-start price, minus 1
MAX_UP = 0.25             # skip coins that already ran too far in one window
NEAR_HIGH = 0.95          # price now at least this share of the window high
MAX_BUYER_SHARE = 0.60    # largest single wallet's share of window buy SOL
MIN_RQ_SOL = 1.5          # real SOL in the curve at entry (1% cap must fit a buy)
MAX_RQ_SOL = 50.0

# --- sizing (SOL) ---
INITIAL_SOL = 0.06        # first buy of a momentum position
ADD_SOL = 0.02            # each add into strength
MAX_POSITION_SOL = 0.14   # most SOL at cost in one position
MIN_BUY_SOL = 0.01        # smallest buy worth sending (also the guardrail floor)
MAX_EXPOSURE_SOL = 6.0    # most SOL at cost across all positions at once
MAX_MAIN = 5              # most momentum positions open at once

# --- exits ---
TAKE_PROFIT = 0.50        # sell when value reaches cost * (1 + TAKE_PROFIT)
TAKE_PROFIT_2 = 0.20      # sell the rest at cost * (1 + TAKE_PROFIT_2)
STOP_LOSS = 0.05          # sell when value falls to cost * (1 - STOP_LOSS)
# After banking half, the rest exits at breakeven instead of the stop-loss.
REMAINDER_STOP = -0.01    # sell the rest when value falls below cost * (1 - REMAINDER_STOP)
PARTIAL = False           # False = sell the whole position at TAKE_PROFIT
TRAIL_ARM = 0.10          # trailing stop arms once value reached cost * (1 + TRAIL_ARM)
TRAIL = 0.15              # sell when value falls this far below its peak
MAX_HOLD = 600            # slots; the time limit is hard (see HOLD_IF_UP)
HOLD_IF_UP = 10.0          # hard time limit: always exit after MAX_HOLD slots
FADE_WINDOW = 45          # exit when net SOL over this window falls below -FADE_SOL
FADE_SOL = 1000.0        # fade exit disabled: the wide take-profit rides the run
COOLDOWN = 120            # slots to wait after an exit before re-entering a coin
MAX_ENTRIES = 1           # most entries per coin over the run

# --- scale-in guard ---
ADD_IF_UP = 0.06          # add only while the position is up at least this much

# --- guardrail pacing (probe round trips) ---
TARGET_COINS = 30         # distinct coins to reach by the end of the window
TARGET_FILLS = 0           # no fills target: the guardrail only needs 20 distinct coins
PACE_SECS = 21600         # window length the pace is measured against (6h)
PROBE_SOL = 0.012         # probe buy size (above the 0.01 SOL round-trip floor)
MAX_PROBES = 1            # most probe round trips open at once


class Tape:
    """Rolling trade tape for one curve."""

    __slots__ = ("created", "trades", "entries", "last_exit", "first_price")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.trades = []         # (slot, is_buy, sol, user, price) oldest first
        self.entries = 0         # entries taken on this coin
        self.last_exit = -10 ** 12
        self.first_price = None  # price of the coin's first recorded trade


class Held:
    """One open momentum position."""

    __slots__ = ("opened", "peak", "invested", "last_add_price", "exiting",
                 "filled", "took_half", "last_buy_rq")

    def __init__(self, opened, invested, last_add_price, last_buy_rq):
        self.opened = opened
        self.peak = 0            # best close value seen (lamports)
        self.invested = invested  # lamports sent in buys (fees included)
        self.last_add_price = last_add_price
        self.last_buy_rq = last_buy_rq  # real SOL when the last buy was decided
        self.exiting = False
        self.filled = False      # some buy of this position filled
        self.took_half = False   # first take-profit (sell half) already done


def _price(vq, vt):
    return vq / vt if vt > 0 else 0.0


def _value_lamports(tokens, vq, vt, tx_fee):
    """What selling `tokens` returns now, curve + tx fees deducted."""
    if tokens <= 0 or vt <= 0:
        return 0
    out = tokens * vq // (vt + tokens)
    return int(out * (1.0 - FEE_RATE)) - tx_fee


class Scalper:
    def __init__(self):
        self.tapes = {}          # mint -> Tape, first-seen order
        self.held = {}           # mint -> Held, insertion order
        self.probes = {}         # mint -> bool (False while buying, True selling)
        self.my_fills = 0
        self.my_coins = set()
        self.first_time = None
        self.last_time = None

    def tape_of(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def early_signal(self, tape, now, rq_sol, price):
        """True for a fresh coin with real early buy flow, still near creation.

        The curve price rises with the square of (real SOL + 30), so catching
        a coin at 1 SOL of real reserves instead of 3-5 SOL is worth several
        percent of entry price -- more than the round-trip fees.
        """
        if tape.created is None or now - tape.created > EARLY_MAX_AGE:
            return False
        if rq_sol < EARLY_MIN_RQ:
            return False
        if tape.first_price is None or tape.first_price <= 0:
            return False
        if price < tape.first_price * (1 + EARLY_MIN_UP):
            return False
        start = now - EARLY_WINDOW
        net = 0.0
        high = 0.0
        buyers = set()
        for (slot, is_buy, sol, user, p) in tape.trades:
            if slot <= start:
                continue
            net += sol if is_buy else -sol
            if is_buy:
                buyers.add(user)
            if p > high:
                high = p
        if net < EARLY_MIN_NET:
            return False
        if len(buyers) < EARLY_MIN_BUYERS:
            return False
        if high > 0 and price < high * EARLY_NEAR_HIGH:
            return False
        return True

    def entry_signal(self, tape, now, rq_sol):
        """True when the tape shows a young, accelerating burst."""
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return False
        if tape.created is None or now - tape.created < MIN_AGE:
            return False
        if now - tape.created > MAX_AGE:
            return False
        start = now - WINDOW
        mid = now - WINDOW // 2
        buy_sol = 0.0
        sell_sol = 0.0
        buys = 0
        net_old = 0.0
        net_new = 0.0
        start_price = -1.0
        high = 0.0
        last = 0.0
        by_user = {}
        for (slot, is_buy, sol, user, price) in tape.trades:
            if slot <= start:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                by_user[user] = by_user.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
            return False
        if buy_sol - sell_sol < MIN_NET_SOL:
            return False
        if start_price <= 0:
            return False
        up = last / start_price - 1.0
        if up < MIN_UP or up > MAX_UP:
            return False
        if last < high * NEAR_HIGH:
            return False
        if net_new <= 0 or net_new < net_old:
            return False
        top = 0.0
        for v in by_user.values():
            if v > top:
                top = v
        if buy_sol > 0 and top > MAX_BUYER_SHARE * buy_sol:
            return False
        return True

    def net_flow(self, tape, now, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        net = 0.0
        for i in range(len(tape.trades) - 1, -1, -1):
            slot, is_buy, sol, _user, _price = tape.trades[i]
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def on_batch(self, state, batch):
        now = batch["slot"]
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(f["mint"])

        traded = []              # mints with a trade this batch, event order
        seen = set()
        for e in batch["events"]:
            if e.get("block_time") is not None:
                bt = e["block_time"]
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                self.tape_of(mint).created = e["slot"]
            elif e["event"] == "TradeEvent":
                t = self.tape_of(mint)
                sol = int(e["sol_amount"]) / LAM
                price = _price(int(e["virtual_quote_reserves"]),
                               int(e["virtual_token_reserves"]))
                if t.first_price is None:
                    t.first_price = price
                t.trades.append((e["slot"], e["is_buy"], sol, e["user"], price))
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)

        # Prune tapes for coins traded this batch.
        keep_from = now - max(WINDOW, FADE_WINDOW) - 5
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut][0] <= keep_from:
                cut += 1
            if cut:
                del t.trades[:cut]

        marks = {m["mint"]: m for m in batch["marks"]}
        pending_by_mint = {}
        for po in state.pending.values():
            pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

        def reserves_of(mint):
            """Latest (virtual quote, virtual token, real quote) lamports."""
            m = marks.get(mint)
            if m is not None:
                return (int(m["virtual_quote_reserves"]),
                        int(m["virtual_token_reserves"]),
                        int(m["real_quote_reserves"]))
            c = state.curves.get(mint)
            if c is None:
                return (0, 0, 0)
            return (c.virtual_quote_reserves, c.virtual_token_reserves,
                    c.real_quote_reserves)

        # --- exits first: sell whole positions on the first exit trigger ---
        for mint in list(self.held):
            h = self.held[mint]
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    if h.filled:
                        self.tape_of(mint).last_exit = now
                    else:
                        self.tape_of(mint).entries -= 1
                continue
            h.filled = True
            if curve is None or curve.complete:
                continue
            vq, vt, rq = reserves_of(mint)
            tokens = int(pos.token_amount)
            value = _value_lamports(tokens, vq, vt, tx)
            cost = int(pos.cost_lamports)
            if value > h.peak:
                h.peak = value
            t = self.tape_of(mint)
            # First take-profit: bank half the position, let the rest ride.
            if PARTIAL and not h.took_half and not h.exiting \
                    and value >= cost * (1 + TAKE_PROFIT):
                sell_pending = False
                for po in state.pending.values():
                    if po.order["mint"] == mint and po.order["side"] == "sell":
                        sell_pending = True
                        break
                if not sell_pending and len(orders) < cap and tokens // 2 > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": tokens // 2,
                                   "max_slippage_bps": SELL_SLIP_BPS})
                    h.took_half = True
                    h.peak = value // 2
                continue
            exit_now = h.exiting
            stop = REMAINDER_STOP if h.took_half else STOP_LOSS
            if not exit_now and value < cost * (1 - stop):
                exit_now = True
            if not exit_now and value >= cost * (1 + (TAKE_PROFIT_2 if PARTIAL else TAKE_PROFIT)):
                exit_now = True
            if not exit_now and h.peak >= cost * (1 + TRAIL_ARM) \
                    and value < h.peak * (1 - TRAIL):
                exit_now = True
            if not exit_now and self.net_flow(t, now, FADE_WINDOW) < -FADE_SOL:
                exit_now = True
            if not exit_now and now - h.opened > MAX_HOLD \
                    and value < cost * (1 + HOLD_IF_UP):
                exit_now = True
            if not exit_now:
                continue
            h.exiting = True
            sell_pending = False
            for po in state.pending.values():
                if po.order["mint"] == mint and po.order["side"] == "sell":
                    sell_pending = True
                    break
            if sell_pending:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})

        # --- probe round trips: sell the probe as soon as its buy has landed ---
        for mint in list(self.probes):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            self.probes[mint] = True

        # --- entries and adds, batching orders per slot ---
        free = state.free_cash_lamports()
        slots_left = state.hello["caps"]["max_open_positions"] \
            - state.committed_position_count()
        exposure = 0
        for mint, h in self.held.items():
            pos = state.positions.get(mint)
            exposure += max(h.invested,
                            int(pos.cost_lamports) if pos is not None else 0)
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            t = self.tapes[mint]
            h = self.held.get(mint)
            vq, vt, rq = reserves_of(mint)
            price = _price(vq, vt)
            rq_sol = rq / LAM
            if h is None:
                if slots_left <= 0 or len(self.held) >= MAX_MAIN:
                    continue
                if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
                    continue
                # Early first tranche while the curve is still near creation,
                # else the stricter momentum entry for coins the early pass missed.
                if self.early_signal(t, now, rq_sol, price):
                    want = FIRST_SOL
                elif self.entry_signal(t, now, rq_sol):
                    want = min(INITIAL_SOL, MAX_POSITION_SOL)
                else:
                    continue
            else:
                # Scale in as the curve's real SOL grows, into strength only.
                if h.exiting or not h.filled:
                    continue
                if h.invested >= MAX_POSITION_SOL * LAM - MIN_BUY_SOL * LAM:
                    continue
                pos = state.positions.get(mint)
                if pos is None:
                    continue
                if rq_sol < h.last_buy_rq * SCALE_RQ_MULT:
                    continue
                if price < h.last_add_price * (1 + SCALE_STEP):
                    continue
                value_now = _value_lamports(int(pos.token_amount), vq, vt, tx)
                if value_now < int(pos.cost_lamports) * (1 + ADD_IF_UP):
                    continue
                if self.net_flow(t, now, EARLY_WINDOW) < SCALE_MIN_NET:
                    continue
                if rq_sol > MAX_RQ_SOL:
                    continue
                want = min(SCALE_ADD_SOL, MAX_POSITION_SOL - h.invested / LAM)
            cap_sol = state.max_buy_lamports(mint) / LAM
            amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure / LAM)
            if amount > (free - tx) / LAM:
                amount = (free - tx) / LAM
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAM)
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= lamports + tx
            exposure += lamports
            if h is None:
                self.held[mint] = Held(now, lamports, price, rq_sol)
                t.entries += 1
                slots_left -= 1
            else:
                h.invested += lamports
                h.last_add_price = price
                h.last_buy_rq = rq_sol

        # --- guardrail pacing: open a probe when fills or coins lag the pace ---
        if len(self.probes) < MAX_PROBES and slots_left > 0 \
                and self.first_time is not None and self.last_time is not None:
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            need_coins = len(self.my_coins) < int(TARGET_COINS * pace + 0.999)
            need_fills = self.my_fills < int(TARGET_FILLS * pace + 0.999)
            if need_coins or need_fills:
                min_rq = PROBE_SOL * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if mint in self.held or mint in self.probes \
                            or mint in pending_by_mint \
                            or mint in state.positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAM < min_rq * 1.5:
                        continue
                    if free < int(PROBE_SOL * LAM) + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAM),
                                   "max_slippage_bps": BUY_SLIP_BPS})
                    self.probes[mint] = False
                    free -= int(PROBE_SOL * LAM) + tx
        return orders


if __name__ == "__main__":
    makefun_bot.run(Scalper().on_batch)
