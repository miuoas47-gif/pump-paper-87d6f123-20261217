#!/usr/bin/env python3
"""Conservative momentum scalper for agent-fun/replay/v2 (pump.fun paper).

Protocol: NDJSON on stdin (hello, batch..., done); one NDJSON reply per
batch on stdout echoing seq. Deterministic: no randomness, no wall clock,
all iteration over candidates sorted with explicit tie-breaks.

Strategy summary
----------------
- Track every mint's bonding-curve price, real SOL reserve and a rolling
  window of recent trades (buys/sells, SOL volume, distinct buyers).
- Enter only liquid coins showing broad, sustained buy pressure (many
  distinct buyers, buy SOL dominating sell SOL, volume meaningful but
  not overwhelming vs the real reserve): a momentum/liquidity filter.
- Small positions (capped well under the 1%-of-real-reserve order cap,
  at least 0.02 SOL so each round trip clears the 0.01 SOL minimum bar),
  at most 5 open, prioritising never-traded mints until 30 distinct
  coins have been traded (minimum bar is 20).
- Exit fast: take-profit +11%, stop-loss -7.5%, momentum-reversal exit
  while in profit, and time stops so capital keeps rotating.
- Criteria relax progressively late in the 6h window if the distinct-coin
  count is still short, and everything is flattened near the end.
- Never crash on a batch: malformed/unknown fields are ignored and a
  reply (possibly with no orders) is always emitted.
"""
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_BUY = 20_000_000            # 0.02 SOL (> 0.01 SOL round-trip bar)
MAX_BUY = 120_000_000           # 0.12 SOL
MAX_OPEN = 5
MAX_ORDERS = 16
TP = 0.11
SL = -0.075
WINDOW_SLOTS = 200              # ~80s of trade history
MAX_HOLD_SLOTS = 750            # ~5 min hard time stop
SOFT_HOLD_SLOTS = 375           # exit sooner if not working
COOLDOWN_SLOTS = 300
TARGET_DISTINCT = 30
# 6 hours at ~400ms/slot is ~54_000 slots; flatten in the last stretch.
FLATTEN_AFTER_SLOTS = 52_000
RELAX1_AFTER_SLOTS = 18_000
RELAX2_AFTER_SLOTS = 36_000


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class Mint:
    __slots__ = ("price", "real_sol", "first_slot", "last_slot", "trades",
                 "completed", "created_slot")

    def __init__(self, slot):
        self.price = 0.0          # lamports per token unit (scaled ratio)
        self.real_sol = 0
        self.first_slot = slot
        self.last_slot = slot
        self.trades = deque()     # (slot, is_buy, sol_amount, user)
        self.completed = False
        self.created_slot = None


class Bot:
    def __init__(self):
        self.mints = {}
        self.cash = 10 * LAMPORTS
        self.positions = {}       # mint -> {token_amount, cost, entry_slot, peak_pnl}
        self.pending_buy = set()  # mints with an unfilled buy
        self.pending_sell = set()
        self.pending_ids = {}     # client_id -> (side, mint)
        self.bought_ever = set()
        self.cooldown_until = {}
        self.start_slot = None
        self.counter = 0
        self.max_open = MAX_OPEN
        self.max_orders = MAX_ORDERS
        self.max_order_bps = 100

    # -- state updates -------------------------------------------------
    def _mint(self, mint, slot):
        m = self.mints.get(mint)
        if m is None:
            m = Mint(slot)
            self.mints[mint] = m
        return m

    @staticmethod
    def _price(vsol, vtok):
        if vsol > 0 and vtok > 0:
            return vsol / vtok
        return 0.0

    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        cash = _int(cap.get("lamports"))
        if cash > 0:
            self.cash = cash
        caps = msg.get("caps") or {}
        if _int(caps.get("max_open_positions")) > 0:
            self.max_open = min(MAX_OPEN, _int(caps["max_open_positions"]))
        if _int(caps.get("max_orders_per_batch")) > 0:
            self.max_orders = min(MAX_ORDERS, _int(caps["max_orders_per_batch"]))
        if _int(caps.get("max_order_bps_of_real_reserve")) > 0:
            self.max_order_bps = _int(caps["max_order_bps_of_real_reserve"])

    def on_event(self, ev, slot):
        if not isinstance(ev, dict):
            return
        kind = ev.get("event")
        mint = ev.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        m = self._mint(mint, slot)
        m.last_slot = slot
        if kind == "CreateEvent":
            m.created_slot = slot
            p = self._price(_int(ev.get("virtual_sol_reserves")),
                            _int(ev.get("virtual_token_reserves")))
            if p > 0:
                m.price = p
        elif kind == "CompleteEvent":
            m.completed = True
        elif kind == "TradeEvent":
            p = self._price(_int(ev.get("virtual_sol_reserves")),
                            _int(ev.get("virtual_token_reserves")))
            if p > 0:
                m.price = p
            real = _int(ev.get("real_sol_reserves"))
            if real > 0:
                m.real_sol = real
            m.trades.append((slot, bool(ev.get("is_buy")),
                             _int(ev.get("sol_amount")),
                             str(ev.get("user") or "")))
            while m.trades and m.trades[0][0] < slot - WINDOW_SLOTS:
                m.trades.popleft()
            if len(m.trades) > 400:
                while len(m.trades) > 400:
                    m.trades.popleft()

    def on_mark(self, mark, slot):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        m = self._mint(mint, slot)
        p = self._price(_int(mark.get("virtual_quote_reserves")),
                        _int(mark.get("virtual_token_reserves")))
        if p > 0:
            m.price = p
        real = _int(mark.get("real_quote_reserves"))
        if real > 0:
            m.real_sol = real
        m.last_slot = slot

    def on_fill(self, fill, slot):
        if not isinstance(fill, dict):
            return
        cid = fill.get("client_id")
        info = self.pending_ids.pop(cid, None)
        mint = fill.get("mint") if isinstance(fill.get("mint"), str) else None
        side = fill.get("side")
        if info is not None:
            side, mint = info
        if mint:
            if side == "buy":
                self.pending_buy.discard(mint)
                if fill.get("status") == "filled":
                    self.bought_ever.add(mint)
                    pos = self.positions.setdefault(
                        mint, {"token_amount": 0, "cost": 0,
                               "entry_slot": slot, "peak_pnl": 0.0})
                    if pos["entry_slot"] is None:
                        pos["entry_slot"] = slot
            elif side == "sell":
                self.pending_sell.discard(mint)
                self.cooldown_until[mint] = slot + COOLDOWN_SLOTS

    def on_account(self, account, slot):
        if not isinstance(account, dict):
            return
        cash = _int(account.get("cash_lamports"), -1)
        if cash >= 0:
            self.cash = cash
        seen = set()
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            mint = pos.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            tokens = _int(pos.get("token_amount"))
            cost = _int(pos.get("cost_lamports"))
            if tokens <= 0:
                continue
            seen.add(mint)
            cur = self.positions.get(mint)
            if cur is None:
                self.positions[mint] = {"token_amount": tokens, "cost": cost,
                                        "entry_slot": slot, "peak_pnl": 0.0}
            else:
                cur["token_amount"] = tokens
                if cost > 0:
                    cur["cost"] = cost
                if cur["entry_slot"] is None:
                    cur["entry_slot"] = slot
            self.bought_ever.add(mint)
        for mint in list(self.positions):
            if mint not in seen and mint not in self.pending_buy:
                del self.positions[mint]

    # -- decisions -----------------------------------------------------
    def _stats(self, m, slot):
        buys = sells = 0
        buy_sol = sell_sol = 0
        buyers = set()
        for s, is_buy, sol, user in m.trades:
            if s < slot - WINDOW_SLOTS:
                continue
            if is_buy:
                buys += 1
                buy_sol += sol
                if user:
                    buyers.add(user)
            else:
                sells += 1
                sell_sol += sol
        return buys, sells, buy_sol, sell_sol, len(buyers)

    def _pnl(self, mint, pos):
        m = self.mints.get(mint)
        if m is None or m.price <= 0 or pos["cost"] <= 0:
            return None
        value = pos["token_amount"] * m.price
        return value / pos["cost"] - 1.0

    def decide(self, slot):
        orders = []
        if self.start_slot is None:
            self.start_slot = slot
        elapsed = slot - self.start_slot
        flatten = elapsed >= FLATTEN_AFTER_SLOTS

        # --- exits first ---
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_sell:
                continue
            pos = self.positions[mint]
            if pos["token_amount"] <= 0:
                continue
            pnl = self._pnl(mint, pos)
            if pnl is not None and pnl > pos["peak_pnl"]:
                pos["peak_pnl"] = pnl
            hold = slot - (pos["entry_slot"] if pos["entry_slot"] is not None else slot)
            m = self.mints.get(mint)
            sell = False
            if flatten:
                sell = True
            elif m is not None and m.completed:
                sell = True
            elif pnl is not None:
                if pnl >= TP or pnl <= SL:
                    sell = True
                elif pos["peak_pnl"] >= 0.07 and pnl <= pos["peak_pnl"] - 0.05:
                    sell = True  # trailing stop after a good run
                elif hold >= MAX_HOLD_SLOTS:
                    sell = True
                elif hold >= SOFT_HOLD_SLOTS and pnl < 0.03:
                    sell = True
                elif pnl > 0.01 and m is not None:
                    buys, sells, buy_sol, sell_sol, _ = self._stats(m, slot)
                    if sells >= 4 and sell_sol > buy_sol:
                        sell = True  # momentum flipped while in profit
            elif hold >= MAX_HOLD_SLOTS:
                sell = True
            if sell:
                self.counter += 1
                cid = "s%d" % self.counter
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(pos["token_amount"]),
                               "max_slippage_bps": 300})
                self.pending_sell.add(mint)
                self.pending_ids[cid] = ("sell", mint)

        if flatten:
            return orders

        # --- entries ---
        open_count = len(self.positions) + len(self.pending_buy)
        slots_free = self.max_open - open_count
        if slots_free <= 0:
            return orders

        distinct = len(self.bought_ever | self.pending_buy)
        if elapsed >= RELAX2_AFTER_SLOTS and distinct < TARGET_DISTINCT:
            level = 2
        elif elapsed >= RELAX1_AFTER_SLOTS and distinct < TARGET_DISTINCT:
            level = 1
        else:
            level = 0
        # (min_trades, min_buys, min_buy_ratio, min_buy_sol, min_buyers,
        #  min_real_sol, max_rise)
        gates = [
            (6, 5, 0.65, 500_000_000, 4, 2_100_000_000, 0.80),
            (4, 3, 0.60, 250_000_000, 3, 2_100_000_000, 1.20),
            (2, 2, 0.50, 100_000_000, 2, 2_100_000_000, 2.00),
        ][level]

        candidates = []
        for mint, m in self.mints.items():
            if m.completed or m.price <= 0:
                continue
            if mint in self.positions or mint in self.pending_buy \
                    or mint in self.pending_sell:
                continue
            if slot < self.cooldown_until.get(mint, 0):
                continue
            if slot - m.last_slot > 50:
                continue  # stale: no recent activity
            is_new = mint not in self.bought_ever
            if not is_new and distinct < TARGET_DISTINCT:
                continue  # prioritise fresh coins for the minimum bar
            if m.real_sol < gates[5]:
                continue
            buys, sells, buy_sol, sell_sol, buyers = self._stats(m, slot)
            total = buys + sells
            if total < gates[0] or buys < gates[1] or buyers < gates[4]:
                continue
            if buy_sol < gates[3]:
                continue
            if total > 0 and buys / total < gates[2]:
                continue
            if sell_sol > buy_sol:
                continue
            # Moderate rise check via earliest trade in window is not
            # price-stamped; use reserve growth proxy instead: require
            # buy volume meaningful vs reserve but not overwhelming.
            if buy_sol > 3 * m.real_sol:
                continue
            score = (buy_sol - sell_sol) / max(m.real_sol, 1)
            score += 0.01 * buyers + 0.005 * buys
            if is_new:
                score += 1.0
            candidates.append((-score, mint))

        candidates.sort()
        cap_bps = min(self.max_order_bps, 100)
        for _neg_score, mint in candidates:
            if slots_free <= 0 or len(orders) >= self.max_orders:
                break
            m = self.mints[mint]
            # Stay safely under the per-order reserve cap (90% of cap).
            cap = m.real_sol * cap_bps * 90 // 1_000_000
            size = min(MAX_BUY, cap)
            if size < MIN_BUY:
                continue
            if size + 300_000 > self.cash:
                continue
            self.counter += 1
            cid = "b%d" % self.counter
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(size),
                           "max_slippage_bps": 250})
            self.pending_buy.add(mint)
            self.pending_ids[cid] = ("buy", mint)
            self.cash -= size + 300_000  # optimistic reservation
            slots_free -= 1
        return orders

    def on_batch(self, msg):
        seq = _int(msg.get("seq"))
        slot = _int(msg.get("slot"))
        for ev in msg.get("events") or []:
            try:
                self.on_event(ev, slot)
            except Exception:
                continue
        for mark in msg.get("marks") or []:
            try:
                self.on_mark(mark, slot)
            except Exception:
                continue
        for fill in msg.get("fills") or []:
            try:
                self.on_fill(fill, slot)
            except Exception:
                continue
        try:
            self.on_account(msg.get("account"), slot)
        except Exception:
            pass
        try:
            orders = self.decide(slot)
        except Exception:
            orders = []
        return {"type": "reply", "seq": seq, "orders": orders[:MAX_ORDERS]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                reply = bot.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
            # unknown message types are ignored
        except Exception:
            if kind == "batch":
                try:
                    out.write(json.dumps(
                        {"type": "reply", "seq": _int(msg.get("seq")),
                         "orders": []}, separators=(",", ":")) + "\n")
                    out.flush()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
