"""Harbor — a pump.fun 6-hour paper-sprint bot that waits for proof.

Fresh launches are mostly bundled dumps, so Harbor never buys a coin in
its first minutes.  A coin earns a buy only once it looks like a harbor
rather than a launchpad accident:

  * at least 300 slots old, with 4+ SOL of real reserve (other people's
    money already committed and still there),
  * a recent tape (last 600 slots) with net SOL flowing in, at least 12
    distinct buyers, and sells under 30% of buy volume,
  * price between 1.5x and 3x its create price — running, not vertical,
  * the creator has not sold into the tape we can see.

Size is deliberately small: 0.03 SOL a coin, capped by the 1%-of-reserve
reply limit, at most 5 open.  With ~1.25% curve fees each way, survival
is the strategy: take profit at +20% (half) and +50% (the rest), cut at
-12%, and leave after 900 slots whatever happened.  A second 0.03 SOL
layer is added only into strength (price above entry, flow still in).

Guardrail floor: the contest wants round trips of 0.01+ SOL on 20 coins.
Harbor counts its completed round trips against elapsed slots and, if the
pace lags, buys a 0.012 SOL probe of the most liquid mature coin and
sells it as soon as it lands — a few ten-thousandths of SOL of fees as
insurance against a zero-trade or under-20-coins finish.  It can never
sit idle for the whole sprint.

Deterministic: pure function of the batches received, insertion-ordered
iteration only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = int(0.03 * SOL)
PROBE = int(0.012 * SOL)
MIN_AGE_SLOTS = 300
MIN_REAL_SOL = 4.0
TAPE_SLOTS = 600
MIN_BUYERS = 12
MAX_SELL_RATIO = 0.30
MIN_RUNUP = 1.5
MAX_RUNUP = 3.0
TAKE_PROFIT_1 = 0.20
TAKE_PROFIT_2 = 0.50
STOP_LOSS = 0.12
MAX_HOLD_SLOTS = 900
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 10000
# 6 hours is ~54,000 slots; want 20 round trips with room to spare.
PACE_SLOTS_PER_TRIP = 1800

coins = {}  # mint -> dict(created_slot, create_price, creator, tape, peak_price)
positions_meta = {}  # mint -> dict(entry_slot, entry_price, spent, added, tp1_done)
round_trips = 0
bought_mints = set()
probe_pending = set()
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def tape_stats(coin, now_slot):
    buys = sells = 0
    buy_sol = sell_sol = 0
    buyers = set()
    creator_sold = False
    for slot, sol, is_buy, user in coin["tape"]:
        if now_slot - slot > TAPE_SLOTS:
            continue
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers.add(user)
        else:
            sells += 1
            sell_sol += sol
            if user == coin["creator"]:
                creator_sold = True
    return buys, sells, buy_sol, sell_sol, buyers, creator_sold


def on_batch(state, batch):
    global round_trips, first_slot
    now = batch["slot"]
    if first_slot is None:
        first_slot = now
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled" and fill.get("side") == "sell":
            round_trips += 1
            probe_pending.discard(fill.get("mint"))
            positions_meta.pop(fill.get("mint"), None)

    active = []
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            curve = state.curves.get(mint)
            coins[mint] = {
                "created_slot": event["slot"],
                "create_price": price_of(curve),
                "creator": event.get("creator"),
                "tape": [],
                "peak_price": price_of(curve) or 0.0,
            }
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                curve = state.curves.get(mint)
                coin = coins[mint] = {
                    "created_slot": None,
                    "create_price": price_of(curve),
                    "creator": event.get("creator"),
                    "tape": [],
                    "peak_price": price_of(curve) or 0.0,
                }
            coin["tape"].append(
                (event["slot"], int(event.get("sol_amount", 0)), bool(event["is_buy"]), event.get("user"))
            )
            if len(coin["tape"]) > 400:
                coin["tape"] = coin["tape"][-400:]
            price = price_of(state.curves.get(mint))
            if price:
                coin["peak_price"] = max(coin["peak_price"], price)
            active.append(mint)

    orders = []
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()

    def buy(mint, amount):
        nonlocal free, slots_open
        amount = min(amount, state.max_buy_lamports(mint))
        if amount < int(0.01 * SOL) or len(orders) >= caps["max_orders_per_batch"]:
            return False
        if mint not in state.positions and slots_open <= 0:
            return False
        if free < amount + tx:
            return False
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": amount,
             "max_slippage_bps": BUY_SLIPPAGE_BPS}
        )
        free -= amount + tx
        if mint not in state.positions:
            slots_open -= 1
        bought_mints.add(mint)
        return True

    def sell(mint, tokens):
        nonlocal free
        if tokens <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            return False
        orders.append(
            {"side": "sell", "mint": mint, "token_amount": tokens,
             "max_slippage_bps": SELL_SLIPPAGE_BPS}
        )
        free -= tx
        return True

    # Exits first: they free slots and cash for entries.
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        price = price_of(curve)
        meta = positions_meta.get(mint)
        if price is None or meta is None:
            continue
        value = holding.token_amount * price
        gain = value / holding.cost_lamports - 1.0 if holding.cost_lamports else 0.0
        held = now - meta["entry_slot"]
        if mint in probe_pending:
            sell(mint, holding.token_amount)
        elif gain <= -STOP_LOSS or held > MAX_HOLD_SLOTS:
            sell(mint, holding.token_amount)
        elif gain >= TAKE_PROFIT_2:
            sell(mint, holding.token_amount)
        elif gain >= TAKE_PROFIT_1 and not meta["tp1_done"]:
            if sell(mint, holding.token_amount // 2):
                meta["tp1_done"] = True
        elif (
            not meta["added"]
            and price > meta["entry_price"] * 1.20
            and meta["spent"] < 2 * STAKE
        ):
            coin = coins.get(mint)
            if coin is not None:
                _, _, buy_sol, sell_sol, _, _ = tape_stats(coin, now)
                if buy_sol > sell_sol and buy(mint, STAKE):
                    meta["added"] = True
                    meta["spent"] += STAKE

    # Entries from coins active this batch.
    seen = set()
    for mint in active:
        if mint in seen or mint in state.positions or mint in bought_mints:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if coin["created_slot"] is None or now - coin["created_slot"] < MIN_AGE_SLOTS:
            continue
        if curve.real_quote_reserves < MIN_REAL_SOL * SOL:
            continue
        price = price_of(curve)
        if price is None or not coin["create_price"]:
            continue
        runup = price / coin["create_price"]
        if runup < MIN_RUNUP or runup > MAX_RUNUP:
            continue
        buys, sells, buy_sol, sell_sol, buyers, creator_sold = tape_stats(coin, now)
        if creator_sold or len(buyers) < MIN_BUYERS:
            continue
        if buy_sol <= sell_sol or (buy_sol and sell_sol / buy_sol > MAX_SELL_RATIO):
            continue
        if buy(mint, STAKE):
            positions_meta[mint] = {
                "entry_slot": now,
                "entry_price": price,
                "spent": STAKE,
                "added": False,
                "tp1_done": False,
            }

    # Guardrail pace probe: never finish under 20 round-trip coins.
    elapsed = now - first_slot
    expected = elapsed // PACE_SLOTS_PER_TRIP
    if round_trips + len(state.positions) < min(expected, 22) and slots_open > 0:
        candidates = []
        for mint, coin in coins.items():
            if mint in state.positions or mint in bought_mints:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves >= 5 * SOL:
                candidates.append((curve.real_quote_reserves, mint))
        candidates.sort(reverse=True)
        for _, mint in candidates[:1]:
            if buy(mint, PROBE):
                probe_pending.add(mint)
                positions_meta[mint] = {
                    "entry_slot": now,
                    "entry_price": price_of(state.curves.get(mint)) or 0.0,
                    "spent": PROBE,
                    "added": True,
                    "tp1_done": True,
                }
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
