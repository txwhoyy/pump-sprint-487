"""Flow-following momentum bot for the pumpfun-replay/v2 6-hour paper sprint.

Idea: on pump.fun most newborn coins die within minutes, but the ones that
run show a recognisable signature first -- several distinct buyers pushing
net SOL into the curve over a short window while the price is rising but
not yet vertical. This bot only buys that signature, in small size, and
leaves on a symmetric bracket: the most a position can lose (stop -12%)
is smaller than the most it can make (take-profit +30%, plus a trailing
stop once it is up 10%). Winners that keep drawing inflow get one
pyramid add; false starts stay small. A time stop and a flow-reversal exit recycle the
five position slots so the bot keeps turning over fresh coins instead of
marrying a dead one; that turnover is also what clears the guardrail of
round trips of at least 0.01 SOL on at least 20 distinct coins. If the
entry pace falls behind the pace that guardrail needs, the flow bar is
lowered in two deterministic steps rather than missed.

Deterministic: no clock, no randomness, no environment reads. Candidates
are ranked by an explicit score with the mint as tie-break, never by set
or hash order. Standard library only; the wire protocol lives in
vendor/makefun_bot.py (the kit's Python shim).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
STAKE_WEAK = 10 * SOL // 100        # 0.10 SOL
STAKE_BASE = 16 * SOL // 100        # 0.16 SOL
STAKE_STRONG = 24 * SOL // 100      # 0.24 SOL, hard per-position cap
MIN_BUY = 2 * SOL // 100            # 0.02 SOL: clears the 0.01 round-trip bar
BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 3_000
FEE_BPS = 125                       # 95 protocol + 30 creator, per side

# --- entry signature ----------------------------------------------------
WINDOW_SLOTS = 240                  # ~96 s of flow
MIN_RESERVE = 4 * SOL               # real reserve floor (cap then >= 0.04)
MAX_RESERVE = 60 * SOL              # past this the easy multiple is gone
MIN_AGE_SLOTS = 250                 # fresh curves are mostly bundled launches
MAX_AGE_SLOTS = 3_600               # only young coins (~40 min)
MAX_WINDOW_RISE_BPS = 4_500         # skip coins that already ran +45% in-window
MIN_NET_FLOW = 60 * SOL // 100      # +0.60 SOL net into the curve in window
MIN_BUYS = 8
MIN_BUYERS = 5
MIN_BUY_SHARE_BPS = 7_200           # buys are >= 72% of window volume
MAX_SINGLE_BUYER_BPS = 5_500        # no one wallet is the whole pump
MIN_MOMENTUM_BPS = 600              # price +6% across the window
MAX_EXTENSION_BPS = 9_000          # but not already +90% from first print
COOLDOWN_SLOTS = 3_000              # per-coin pause after an exit
MAX_ENTRIES_PER_COIN = 1

# --- exits (symmetric bracket: max loss < max gain) ---------------------
TAKE_PROFIT_BPS = 3_000             # +30%
STOP_LOSS_BPS = -1_200              # -12%
TRAIL_ARM_BPS = 1_000               # trailing stop arms at +10%
TRAIL_GAP_BPS = 800               # ...and exits 8% under the peak
TIME_STOP_SLOTS = 550             # ~3.7 min without +5% -> leave
TIME_STOP_MIN_BPS = 500
MAX_HOLD_SLOTS = 1_600              # hard cap on any hold
STALE_SLOTS = 700                   # no trades at all -> leave
REVERSAL_NET = -30 * SOL // 100     # -0.30 SOL net flow in window -> leave

# --- guardrail pace / drawdown brake ------------------------------------
PACE_TARGET_COINS = 30              # distinct round-tripped coins wanted
PACE_SLOTS_PER_COIN = 1_100         # one new coin per ~7 min keeps pace
BRAKE_HALF_EQUITY = 85 * SOL // 10  # under 8.5 SOL equity: half stakes
BRAKE_STOP_EQUITY = 75 * SOL // 10  # under 7.5 SOL: pace entries only


class Coin:
    __slots__ = ("trades", "first_price", "last_trade_slot", "entries",
                 "cooldown_until", "entry_slot", "peak_pnl_bps", "adds")

    def __init__(self):
        self.trades = deque()       # (slot, is_buy, sol_lamports, user)
        self.first_price = None     # virtual_quote / virtual_token, float
        self.last_trade_slot = -1
        self.entries = 0
        self.cooldown_until = -1
        self.entry_slot = None
        self.peak_pnl_bps = 0
        self.adds = 0


coins = {}
first_slot = None
bought_coins = set()                # distinct mints bought >= MIN_BUY
pending_sells = set()               # mints with a sell already sent


def coin(mint):
    c = coins.get(mint)
    if c is None:
        c = coins[mint] = Coin()
    return c


def price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def window_stats(c, slot):
    """(net_flow, buy_sol, sell_sol, buys, distinct_buyers, top_buyer_sol,
    price_then) over the trailing WINDOW_SLOTS, pruning as we go."""
    cutoff = slot - WINDOW_SLOTS
    while c.trades and c.trades[0][0] < cutoff:
        c.trades.popleft()
    buy_sol = sell_sol = buys = 0
    net_newer = net_older = 0
    mid = slot - WINDOW_SLOTS // 2
    per_buyer = {}
    price_then = None
    for t_slot, is_buy, sol, user, p in c.trades:
        if price_then is None and p is not None:
            price_then = p
        signed = sol if is_buy else -sol
        if t_slot >= mid:
            net_newer += signed
        else:
            net_older += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            per_buyer[user] = per_buyer.get(user, 0) + sol
        else:
            sell_sol += sol
    top = max(per_buyer.values()) if per_buyer else 0
    return (buy_sol - sell_sol, buy_sol, sell_sol, buys, len(per_buyer), top,
            price_then, net_newer, net_older)


def pnl_bps(state, mint):
    """Estimated net PnL of the held position in bps of its cost."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    p = price(curve)
    if holding is None or p is None or holding.cost_lamports <= 0:
        return None
    value = holding.token_amount * p * (10_000 - FEE_BPS) / 10_000
    return int((value - holding.cost_lamports) * 10_000 / holding.cost_lamports)


def equity_lamports(state):
    total = state.cash
    for mint, holding in state.positions.items():
        p = price(state.curves.get(mint))
        if p is not None:
            total += int(holding.token_amount * p * (10_000 - FEE_BPS) / 10_000)
    return total


def record_events(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        c = coin(mint)
        if e["event"] == "TradeEvent":
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            c.trades.append((e["slot"], bool(e["is_buy"]), sol, e["user"],
                             price(state.curves.get(mint))))
            c.last_trade_slot = e["slot"]
            if c.first_price is None:
                c.first_price = price(state.curves.get(mint))
            touched.append(mint)
        elif e["event"] == "CreateEvent":
            if c.first_price is None:
                c.first_price = price(state.curves.get(mint))
    # Prune the book occasionally so a 6-hour run stays small: forget
    # coins idle for a long while that we neither hold nor just traded.
    if state.seq % 512 == 511:
        dead = [m for m, c in coins.items()
                if slot - c.last_trade_slot > 9_000 and m not in state.positions]
        for m in dead:
            del coins[m]
    return touched


def exit_orders(state, slot, budget):
    orders = []
    for mint in list(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending_sells:
            continue
        c = coin(mint)
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue  # the harness closes completed curves itself
        if c.entry_slot is None:
            c.entry_slot = slot
        pnl = pnl_bps(state, mint)
        if pnl is None:
            continue
        if pnl > c.peak_pnl_bps:
            c.peak_pnl_bps = pnl
        held = slot - c.entry_slot
        net = window_stats(c, slot)[0]
        reason = (
            pnl >= TAKE_PROFIT_BPS
            or pnl <= STOP_LOSS_BPS
            or (c.peak_pnl_bps >= TRAIL_ARM_BPS
                and pnl <= c.peak_pnl_bps - TRAIL_GAP_BPS)
            or (held >= TIME_STOP_SLOTS and pnl < TIME_STOP_MIN_BPS)
            or held >= MAX_HOLD_SLOTS
            or slot - c.last_trade_slot >= STALE_SLOTS
            or (held >= 120 and net <= REVERSAL_NET)
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_sells.add(mint)
            c.cooldown_until = slot + COOLDOWN_SLOTS
            c.entry_slot = None
            c.peak_pnl_bps = 0
            c.adds = 0
    return orders


def add_orders(state, slot, budget, free):
    """Pyramid once into a position that is already working: up at least
    8% with net inflow still positive. False starts stay small; runners
    get size. Returns (orders, free_cash_left)."""
    orders = []
    tx = state.tx_fee_lamports()
    for mint in list(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending_sells:
            continue
        c = coin(mint)
        if c.adds >= 1 or c.entry_slot is None or slot - c.entry_slot < 60:
            continue
        pnl = pnl_bps(state, mint)
        if pnl is None or pnl < 800:
            continue
        if window_stats(c, slot)[0] <= 0:
            continue
        amount = min(STAKE_BASE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        c.adds += 1
        free -= amount + tx
    return orders, free


def entry_candidate(state, mint, slot, relax):
    """Score for a possible buy, or None. relax 0 = full signature,
    1 = half flow bar, 2 = any live coin with net inflow (pace rescue)."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    if mint in state.positions or mint in pending_sells:
        return None
    c = coin(mint)
    if c.entries >= MAX_ENTRIES_PER_COIN or slot < c.cooldown_until:
        return None
    # The full signature wants a mature-but-young coin with real depth;
    # the pace-rescue tiers widen the net so the round-trip guardrail is
    # cleared even in a quiet window (at probe size, see stake_for).
    reserve = curve.real_quote_reserves
    if relax == 0:
        if curve.created_slot is not None and not (
                MIN_AGE_SLOTS <= slot - curve.created_slot <= MAX_AGE_SLOTS):
            return None
        if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
            return None
    elif relax == 1:
        if reserve < 2 * SOL or reserve > MAX_RESERVE:
            return None
    else:
        if reserve < 12 * SOL // 10:
            return None
    p = price(curve)
    if p is None or c.first_price is None or c.first_price <= 0:
        return None
    if relax == 0 and p * 10_000 > c.first_price * (10_000 + MAX_EXTENSION_BPS):
        return None
    (net, buy_sol, sell_sol, buys, buyers, top, price_then,
     net_newer, net_older) = window_stats(c, slot)
    volume = buy_sol + sell_sol
    if relax == 2:
        if net <= 0 or buys < 3 or buyers < 2:
            return None
    elif relax == 1:
        if net < MIN_NET_FLOW // 2 or buys < 4 or buyers < 3:
            return None
        if volume <= 0 or buy_sol * 10_000 < volume * 5_500:
            return None
    else:
        if net < MIN_NET_FLOW or buys < MIN_BUYS or buyers < MIN_BUYERS:
            return None
        if volume <= 0 or buy_sol * 10_000 < volume * MIN_BUY_SHARE_BPS:
            return None
        if buy_sol > 0 and top * 10_000 > buy_sol * MAX_SINGLE_BUYER_BPS:
            return None
        # The flow must actually be lifting the price, not just churning:
        # +6% across the window, measured trade print to trade print --
        # but not already vertical, and still accelerating: more net
        # inflow in the newer half of the window than the older half.
        if price_then is None or price_then <= 0:
            return None
        if p * 10_000 < price_then * (10_000 + MIN_MOMENTUM_BPS):
            return None
        if p * 10_000 > price_then * (10_000 + MAX_WINDOW_RISE_BPS):
            return None
        if net_newer <= 0 or net_newer < net_older:
            return None
    score = net // (SOL // 100) + buyers * 10 + buys
    return score


def stake_for(score, relax, equity):
    if relax == 2:
        stake = 3 * SOL // 100  # probe size: guardrail first, PnL second
    elif score >= 160:
        stake = STAKE_STRONG
    elif score >= 70:
        stake = STAKE_BASE
    else:
        stake = STAKE_WEAK
    if equity < BRAKE_HALF_EQUITY:
        stake //= 2
    return max(stake, MIN_BUY)


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = record_events(state, batch)
    # Pace counts filled buys, not sent orders: a rejected buy must not
    # convince the bot it is ahead of the round-trip guardrail.
    for mint, holding in state.positions.items():
        if holding.cost_lamports >= SOL // 100:
            bought_coins.add(mint)
    # A pending sell that filled (position gone) or was rejected (still
    # held, no longer pending) both clear the flag.
    still_pending = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in list(pending_sells):
        if mint not in still_pending:
            pending_sells.discard(mint)

    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)
    adds, free = add_orders(state, slot, budget - len(orders),
                            state.free_cash_lamports())
    orders += adds

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= budget:
        return orders

    elapsed = slot - first_slot
    pace_wanted = min(PACE_TARGET_COINS, elapsed // PACE_SLOTS_PER_COIN + 3)
    behind = pace_wanted - len(bought_coins)
    relax = 2 if behind >= 5 else 1 if behind >= 2 else 0
    equity = equity_lamports(state)
    if equity < BRAKE_STOP_EQUITY and relax == 0:
        return orders  # protect the drawdown bar; pace entries still allowed

    scored = []
    seen = set()
    for mint in touched:
        if mint in seen:
            continue
        seen.add(mint)
        score = entry_candidate(state, mint, slot, relax)
        if score is not None:
            scored.append((-score, mint))
    scored.sort()

    tx = state.tx_fee_lamports()
    for neg_score, mint in scored:
        if slots_free <= 0 or len(orders) >= budget:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(stake_for(-neg_score, relax, equity), cap)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        coin(mint).entries += 1
        coin(mint).entry_slot = slot
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
