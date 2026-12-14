"""Python port of the signal and trade engine of
"Harmonic Gartley Engine [WillyAlgoTrader]" v1.7.3, with its DEFAULT settings.

Defaults ported: Gartley (Flexible) + Bat, Extended hybrid swing search
(1.5 / 2.25 / 3.0 ATR(5) and 4 / 2 / 8 bar breakouts), wick pivots, close
boundaries with 0.05 ATR tolerance, market entry on the candle close that
confirms D, stop 0.25 ATR(14) beyond D, targets 38.2% / 61.8% / 100% of D->A,
break-even after the first target, reversal on an opposite D.
Drawings, dashboard, alerts, PRZ touch/reaction statistics and non-default
options are omitted.

Pure Python: no MetaTrader dependency. Feed closed bars in time order.
Bar times are broker server time in epoch seconds.
"""
import math
from collections import deque, namedtuple
from dataclasses import dataclass, replace

Bar = namedtuple("Bar", "time open high low close")
Signal = namedtuple("Signal", "id direction market entry sl tp1 tp2 tp3 family score")

# chart timeframe -> bar seconds
TIMEFRAMES = {
    "M1": 60, "M3": 180, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H2": 7200, "H3": 10800, "H4": 14400,
}
DAY = 86400

# Indicator defaults
ATR_LEN = 5
ATR_MULT = 3.0
RANGE_BARS = 4
RISK_ATR_LEN = 14
RSI_LEN = 14
D_BUFFER = 0.25
BOUNDARY_TOL = 0.05
MIN_SWING_BARS = 2
POOL_CAP = 60
RETIRED_CAP = 240

Rules = namedtuple("Rules", "name bat use_bc b_lo b_hi c_lo c_hi d_lo d_hi d_ideal bc_lo bc_hi")
GARTLEY = Rules("Gartley", False, False, 0.550, 0.705, 0.382, 0.886, 0.740, 0.840,
                0.786, 1.13, 1.618)
BAT = Rules("Bat", True, True, 0.382, 0.500, 0.382, 0.886, 0.886 * 0.97, 0.886 * 1.03,
            0.886, 1.618, 2.618)

SCANNING, WAIT_C, WAIT_D = 0, 1, 2


class Rma:
    """Pine's ta.rma: seeded with a simple average, None until then."""

    def __init__(self, length):
        self.n, self.count, self.sum, self.value = length, 0, 0.0, None

    def add(self, x):
        if self.value is None:
            self.count += 1
            self.sum += x
            if self.count == self.n:
                self.value = self.sum / self.n
        else:
            self.value = (self.value * (self.n - 1) + x) / self.n
        return self.value


@dataclass
class Candle:
    b: int
    t: int
    h: float
    l: float
    c: float
    atr: float
    rsi: float
    ambiguous: bool = False


@dataclass
class Span:
    cmin: float
    cmax: float
    wmin: float
    wmax: float
    ambiguous: bool

    @classmethod
    def of(cls, k):
        return cls(k.c, k.c, k.l, k.h, k.ambiguous)

    def add(self, k):
        self.cmin, self.cmax = min(self.cmin, k.c), max(self.cmax, k.c)
        self.wmin, self.wmax = min(self.wmin, k.l), max(self.wmax, k.h)
        self.ambiguous = self.ambiguous or k.ambiguous


@dataclass
class Pivot:
    p: float
    b: int
    t: int
    d: int          # 1 = swing high, -1 = swing low
    atr: float
    rsi: float
    cmin: float     # close range of the incoming leg
    cmax: float
    wick: float
    ambiguous: bool
    warm: bool
    after: Span = None


def new_pivot(k, d, span):
    price = k.h if d == 1 else k.l
    return Pivot(price, k.b, k.t, d, k.atr, k.rsi, span.cmin, span.cmax, price,
                 span.ambiguous, k.b <= 2 * ATR_LEN)


class Swing:
    """One swing source: ATR reversal (mult) or range breakout (window)."""

    def __init__(self, mult=0.0, window=0):
        self.mult, self.window = mult, window
        self.pool = []          # confirmed pivots, oldest first
        self.changed = False
        self.dir = 0
        self.extreme = self.init_hi = self.init_lo = self.run = None
        self.suffix = None

    def _confirm(self, anchor, after):
        q = replace(anchor, after=replace(after),
                    ambiguous=anchor.ambiguous or after.ambiguous)
        self.pool.append(q)
        del self.pool[:-POOL_CAP]

    def _turn(self, anchor):
        start = 0
        while self.suffix[start].b < anchor.b:
            start += 1
        nxt_dir = -anchor.d
        run = Span.of(self.suffix[start])
        after = Span.of(self.suffix[start + 1])
        best, nxt = start + 1, None
        for i in range(start + 1, len(self.suffix)):
            k = self.suffix[i]
            run.add(k)
            after.add(k)
            price = k.h if nxt_dir == 1 else k.l
            if nxt is None or (price - nxt.p) * nxt_dir >= 0:
                nxt, best = new_pivot(k, nxt_dir, run), i
        self._confirm(anchor, after)
        self.dir, self.extreme, self.run = nxt_dir, nxt, run
        self.suffix = self.suffix[best:]

    def step(self, candle, thr, tick, range_hi, range_lo):
        """Process one closed candle. True if a new pivot was confirmed."""
        k = replace(candle)     # the ambiguous flag is private to this source
        by_range = self.window > 0
        if self.suffix is None:
            self.suffix = [k]
            self.init_hi = new_pivot(k, 1, Span.of(k))
            self.init_lo = new_pivot(k, -1, Span.of(k))
            return False
        if self.dir == 0:
            dn = (self.init_hi.p - k.l) / tick
            up = (k.h - self.init_lo.p) / tick
            hit_dn = k.c < range_lo if by_range else dn >= thr / tick
            hit_up = k.c > range_hi if by_range else up >= thr / tick
            k.ambiguous = hit_dn and hit_up
            self.suffix.append(k)
            if hit_dn or hit_up:
                down = hit_dn and (not hit_up or dn >= up)
                self._turn(self.init_hi if down else self.init_lo)
                return True
            if k.h > self.init_hi.p:
                self.init_hi = new_pivot(k, 1, Span.of(k))
            if k.l < self.init_lo.p:
                self.init_lo = new_pivot(k, -1, Span.of(k))
            first = min(self.init_hi.b, self.init_lo.b)
            if self.suffix[0].b < first:
                self.suffix = [x for x in self.suffix if x.b >= first]
            return False
        d, ext = self.dir, self.extreme.p
        extension = max(k.h - ext if d == 1 else ext - k.l, 0.0) / tick
        reversal = (ext - k.l if d == 1 else k.h - ext) / tick
        opposite = by_range and (k.c < range_lo if d == 1 else k.c > range_hi)
        seen = opposite if by_range else reversal >= thr / tick
        k.ambiguous = extension > 0 and seen
        if by_range:
            confirm = opposite and extension == 0 and reversal > 0
        else:
            confirm = seen and reversal > extension
        if confirm:
            self.suffix.append(k)
            self._turn(self.extreme)
            return True
        self.run.add(k)
        if extension > 0:
            self.extreme = new_pivot(k, d, self.run)
            self.suffix = [k]
        else:
            self.suffix.append(k)
        return False


class Scanner:
    def __init__(self, swing, rules):
        self.swing, self.rules = swing, rules
        self.retired = deque(maxlen=RETIRED_CAP)
        self.reset()

    def reset(self):
        self.phase = SCANNING
        self.active = []
        self.key = None
        self.invalid_x = self.invalid_a = None

    def retire(self, root):
        if root not in self.retired:
            self.retired.append(root)


@dataclass
class Position:
    id: int
    d: int
    entry: float
    sl: float
    tp1: float      # None when unavailable at entry
    tp2: float
    tp3: float
    bar: int
    hit1: bool = False
    hit2: bool = False
    be: bool = False

    @property
    def first_target(self):
        """Price whose touch moves the stop to break-even (None: only TP3 left)."""
        return self.tp1 if self.tp1 is not None else self.tp2


Candidate = namedtuple("Candidate", "parent x score trade family")


def pattern_key(points, rules):
    return (rules.name, -points[0].d) + tuple(p.t for p in points)


def root_key(points):
    return (points[0].t, points[1].t)


def level(ratio, start, finish):
    return finish + (start - finish) * ratio


class Engine:
    def __init__(self, tick_size):
        if tick_size <= 0:
            raise ValueError("tick_size must be positive")
        self.tick = tick_size
        self.bars = []
        self._atr = Rma(ATR_LEN)
        self._risk_atr = Rma(RISK_ATR_LEN)
        self._gain, self._loss = Rma(RSI_LEN), Rma(RSI_LEN)
        short = max(2, RANGE_BARS // 2)
        long = min(100, 2 * RANGE_BARS)
        swings = [Swing(mult=0.50 * ATR_MULT), Swing(mult=0.75 * ATR_MULT),
                  Swing(window=RANGE_BARS), Swing(window=short), Swing(window=long),
                  Swing(mult=ATR_MULT)]
        self.swings = swings
        self.scanners = [Scanner(s, r) for s in swings for r in (GARTLEY, BAT)]
        self.seen = {}          # (kind, pattern key) -> data of the first such event
        self.trade = None
        self.last_signal = None
        self.signals = deque(maxlen=10)     # recent entries, for the log

    # ---------------- price helpers ----------------
    def _round(self, x):
        n = math.floor(x / self.tick + 0.5)
        return round(n * self.tick, 10)

    def _inward(self, price, direction):
        nearest = self._round(price)
        slack = min(0.0625, max(1e-10, abs(price) / self.tick * 4e-16))
        if (price - nearest) * direction / self.tick > slack:
            return self._round(nearest + direction * self.tick)
        return nearest

    def _on_grid(self, price):
        slack = min(0.0625, max(1e-10, abs(price) / self.tick * 4e-16))
        return abs(price - self._round(price)) / self.tick <= slack

    def _within(self, p, reference, d, tol):
        return (p - reference) * d / self.tick >= -tol / self.tick

    # ---------------- indicators ----------------
    def _indicators(self, i):
        b = self.bars[i]
        if i == 0:
            tr = b.high - b.low
            rsi = None
        else:
            pc = self.bars[i - 1].close
            tr = max(b.high - b.low, abs(b.high - pc), abs(b.low - pc))
            gain = self._gain.add(max(b.close - pc, 0.0))
            loss = self._loss.add(max(pc - b.close, 0.0))
            if gain is None:
                rsi = None
            elif loss == 0:
                rsi = 100.0
            else:
                rsi = 100.0 - 100.0 / (1.0 + gain / loss)
        return self._atr.add(tr), self._risk_atr.add(tr), rsi

    # ---------------- pattern geometry ----------------
    def _prz(self, ps, rules):
        x, a = ps[0].p, ps[1].p
        l1, l2 = level(rules.d_lo, x, a), level(rules.d_hi, x, a)
        lo, hi = min(l1, l2), max(l1, l2)
        if rules.use_bc and len(ps) >= 4:
            b, c = ps[2].p, ps[3].p
            c1, c2 = level(rules.bc_lo, b, c), level(rules.bc_hi, b, c)
            lo, hi = max(lo, min(c1, c2)), min(hi, max(c1, c2))
        return self._inward(lo, 1), self._inward(hi, -1)

    def _validate(self, ps, rules):
        """Returns a dict of ratios and flags, or None if the pattern is invalid."""
        n = len(ps)
        x, a, b = ps[0], ps[1], ps[2]
        d = -x.d
        if x.atr is None:
            return None
        tol = BOUNDARY_TOL * x.atr
        for prev, p in zip(ps, ps[1:]):
            if p.b <= prev.b or p.d == prev.d or (p.p - prev.p) * p.d <= 0:
                return None
        short = any(p.b - q.b < MIN_SWING_BARS for q, p in zip(ps, ps[1:]))
        xa = abs(a.p - x.p) / self.tick
        ab = abs(b.p - a.p) / self.tick
        if xa <= 0 or ab <= 0:
            return None
        # "Close" boundaries: compare the extreme closes of each leg
        boundary = lambda p: p.cmax if p.d == 1 else p.cmin
        adverse = lambda p: p.cmin if d == 1 else p.cmax
        favorable = lambda p: p.cmax if d == 1 else p.cmin
        x_ref, a_ref = boundary(x), boundary(a)
        # (point that must not pass X) and (point that must not pass A)
        not_past_x = [adverse(a), adverse(b)]
        not_past_a = [favorable(b)]

        v = {"ret_b": ab / xa, "ret_c": None, "ret_d": None, "abcd": None}
        if not rules.b_lo <= v["ret_b"] <= rules.b_hi:
            return None
        if n >= 4:
            c = ps[3]
            v["ret_c"] = (abs(c.p - b.p) / self.tick) / ab
            not_past_x.append(adverse(c))
            not_past_a.append(favorable(c))
            if not rules.c_lo <= v["ret_c"] <= rules.c_hi:
                return None
        lo, hi = self._prz(ps, rules)
        if (lo - hi) / self.tick > 0:
            return None
        if n == 5:
            c, dp = ps[3], ps[4]
            if (dp.p - lo) / self.tick < 0 or (dp.p - hi) / self.tick > 0:
                return None
            not_past_x.append(adverse(dp))
            not_past_a.append(favorable(dp))
            if (b.p - dp.p) * d <= 0:
                return None
            v["ret_d"] = (abs(dp.p - a.p) / self.tick) / xa
            v["abcd"] = (abs(dp.p - c.p) / self.tick) / ab
            if not rules.d_lo <= v["ret_d"] <= rules.d_hi:
                return None
        # closes between the last pivot and its confirmation
        tail = ps[-1].after
        if tail is not None:
            not_past_x.append(tail.cmin if d == 1 else tail.cmax)
            not_past_a.append(tail.cmax if d == 1 else tail.cmin)
        if not all(self._within(p, x_ref, d, tol) for p in not_past_x):
            return None
        if not all(self._within(a_ref, p, d, tol) for p in not_past_a):
            return None
        v["soft"] = (any((p - x_ref) * d / self.tick < 0 for p in not_past_x)
                     or any((a_ref - p) * d / self.tick < 0 for p in not_past_a))
        v["short"] = short
        v["warm"] = any(p.warm for p in ps)
        v["ambiguous"] = any(p.ambiguous for p in ps)
        v["tol"] = tol
        return v

    def _score(self, ps, v, rules):
        n = len(ps)
        score = 55.0
        score += 15.0 if rules.bat else 15.0 * max(0.0, 1.0 - abs(v["ret_b"] - 0.618) / 0.12)
        if n >= 4 and 0.50 <= v["ret_c"] <= 0.786:
            score += 5.0
        if n == 5:
            score += 15.0 * max(0.0, 1.0 - abs(v["ret_d"] - rules.d_ideal) / 0.08)
            if abs(v["abcd"] - (1.27 if rules.bat else 1.0)) <= 0.15:
                score += 5.0
            b, dp = ps[2], ps[4]
            if b.rsi is not None and dp.rsi is not None and (dp.rsi - b.rsi) * -ps[0].d > 0:
                score += 5.0
        score -= 10.0 if v["short"] else 0.0
        score -= 10.0 if v["ambiguous"] else 0.0
        score -= 5.0 if v["soft"] else 0.0
        score -= 10.0 if v["warm"] else 0.0
        return max(0.0, min(100.0, score))

    # ---------------- scanner lifecycle ----------------
    def _follow(self, scan, close):
        """Drop a formation when a close breaches its X or A boundary."""
        if scan.phase == SCANNING:
            return
        d = -scan.active[0].d
        broken = ((close - scan.invalid_x) * d / self.tick < 0
                  or (scan.invalid_a - close) * d / self.tick < 0)
        if not broken:
            return
        key = scan.key
        published = (scan.phase == WAIT_D and ("setup", key) in self.seen
                     and ("closed", key) not in self.seen
                     and ("invalid", key) not in self.seen)
        if scan.phase == WAIT_D:
            scan.retire(root_key(scan.active))
        if scan.phase == WAIT_C or published:
            self.seen.setdefault(("invalid", key), True)
        scan.reset()

    def _seed(self, scan, count, close):
        pool = scan.swing.pool
        if len(pool) < count:
            return False
        ps = pool[-count:]
        rules = scan.rules
        key = pattern_key(ps, rules)
        if (root_key(ps) in scan.retired
                or ("invalid", pattern_key(ps[:3], rules)) in self.seen
                or ("invalid", key) in self.seen or ("closed", key) in self.seen):
            return False
        v = self._validate(ps, rules)
        if v is None:
            return False
        x, a = ps[0], ps[1]
        d = -x.d
        invalid_x = (x.cmax if x.d == 1 else x.cmin) + x.d * v["tol"]
        invalid_a = (a.cmax if a.d == 1 else a.cmin) - x.d * v["tol"]
        if (not self._within(close, x.cmax if x.d == 1 else x.cmin, d, v["tol"])
                or not self._within(a.cmax if a.d == 1 else a.cmin, close, d, v["tol"])):
            return False
        scan.active, scan.key = ps, key
        scan.phase = WAIT_D if count == 4 else WAIT_C
        scan.invalid_x, scan.invalid_a = invalid_x, invalid_a
        if count == 4:
            # the first announcement fixes the boundaries for every swing source
            scan.invalid_x, scan.invalid_a = self.seen.setdefault(
                ("setup", key), (invalid_x, invalid_a))
        return True

    def _harmonic_trade(self, d, dp, ap, bar_time, i, close, atr):
        pad = max(self.tick, atr * D_BUFFER)
        stop = self._inward(dp - d * pad, -d)
        span = int(math.floor(abs(ap - dp) / self.tick + 0.5))
        if self._on_grid(dp) and self._on_grid(ap):
            t1 = self._round(dp + d * math.floor(span * 382 / 1000.0) * self.tick)
            t2 = self._round(dp + d * math.floor(span * 618 / 1000.0) * self.tick)
        else:
            t1 = self._inward(dp + (ap - dp) * 0.382, -d)
            t2 = self._inward(dp + (ap - dp) * 0.618, -d)
        t3 = self._inward(ap, -d)
        ahead = lambda hi, lo: (hi - lo) * d / self.tick > 0
        if not (ahead(ap, dp) and ahead(t3, close) and ahead(close, stop)):
            return None
        use2 = ahead(t2, close) and ahead(t3, t2)
        use1 = ahead(t1, close) and ahead(t2, t1)
        return Position(bar_time, d, close, stop, t1 if use1 else None,
                        t2 if use2 else None, t3, i)

    def _collect(self, scan, found, i, close, risk_atr):
        """Check the newest five pivots for a confirmed D."""
        ps = scan.swing.pool[-5:]
        rules = scan.rules
        root = root_key(ps)
        parent = pattern_key(ps[:4], rules)
        if (root in scan.retired
                or ("invalid", pattern_key(ps[:3], rules)) in self.seen
                or ("invalid", parent) in self.seen or ("closed", parent) in self.seen):
            return
        v = self._validate(ps, rules)
        if v is None:
            return
        score = self._score(ps, v, rules)
        scan.retire(root)
        x, a, dp = ps[0], ps[1], ps[4]
        trade = None
        if risk_atr is not None and risk_atr > 0:
            trade = self._harmonic_trade(-x.d, dp.p, a.p, self.bars[i].time, i, close, risk_atr)
        item = Candidate(parent, x, score, trade, rules.name)
        # one representative per XABC: executable first, then the higher score
        for j, other in enumerate(found):
            if other.parent == parent:
                better = ((trade is not None and other.trade is None)
                          or ((trade is None) == (other.trade is None) and score > other.score))
                if better:
                    del found[j]
                    found.append(item)
                return
        found.append(item)

    # ---------------- trade management ----------------
    def _manage(self, i, signal_dir):
        tr = self.trade
        if tr is None or i <= tr.bar:
            return
        b = self.bars[i]
        d = tr.d
        was_be = tr.be
        stop = tr.entry if was_be else tr.sl
        fav = b.high if d == 1 else b.low
        adv = b.low if d == 1 else b.high
        reached = lambda price: (fav - price) * d / self.tick >= 0
        tp1 = tr.tp1 is not None and not tr.hit1 and reached(tr.tp1)
        tp2 = tr.tp2 is not None and not tr.hit2 and reached(tr.tp2)
        final = reached(tr.tp3)
        stopped = (adv - stop) * d / self.tick <= 0
        tr.hit1, tr.hit2 = tr.hit1 or tp1, tr.hit2 or tp2
        first = tp1 or (tr.tp1 is None and tp2)
        tr.be = was_be or (first and not final and signal_dir != -d)
        # a newly reached target takes priority over a same-bar stop
        if final or (stopped and not (tp1 or tp2)) or signal_dir == -d:
            self.trade = None

    # ---------------- main entry ----------------
    def process(self, bar):
        """Process one closed bar. Returns the Signal of a new entry, or None."""
        if self.bars and bar.time <= self.bars[-1].time:
            raise ValueError("bars must be strictly increasing in time")
        self.bars.append(bar)
        i = len(self.bars) - 1
        atr, risk_atr, rsi = self._indicators(i)
        candle = Candle(i, bar.time, bar.high, bar.low, bar.close, atr, rsi)

        # known formations consume the candle before new pivots are formed
        for scan in self.scanners:
            self._follow(scan, bar.close)

        for s in self.swings:
            if s.window:
                prior = self.bars[max(0, i - s.window):i]
                s.changed = i >= s.window and s.step(
                    candle, 0.0, self.tick,
                    max(x.high for x in prior), min(x.low for x in prior))
            else:
                s.changed = (atr is not None and atr / self.tick > 0
                             and s.step(candle, s.mult * atr, self.tick, None, None))

        found = []
        for scan in self.scanners:
            if scan.swing.changed and len(scan.swing.pool) >= 5:
                self._collect(scan, found, i, bar.close, risk_atr)
        chosen = None
        for item in found:
            self.seen.setdefault(("closed", item.parent), True)
            if item.trade is not None and (chosen is None or item.score > chosen.score):
                chosen = item

        departed = []
        for scan in self.scanners:
            if not scan.swing.changed:
                continue
            if scan.phase == WAIT_D:
                departed.append(scan.key)
            scan.reset()
            if not self._seed(scan, 4, bar.close):
                self._seed(scan, 3, bar.close)
        # a published setup that no source tracks any more is finished
        for key in departed:
            if (("invalid", key) not in self.seen
                    and not any(s.phase == WAIT_D and s.key == key for s in self.scanners)):
                self.seen.setdefault(("closed", key), True)

        direction = chosen.trade.d if chosen else 0
        self._manage(i, direction)
        if not direction or self.trade is not None:
            return None
        tr = self.trade = chosen.trade
        sig = Signal(tr.id, tr.d, True, tr.entry, tr.sl, tr.tp1, tr.tp2, tr.tp3,
                     chosen.family, round(chosen.score, 1))
        self.last_signal = sig
        self.signals.append(sig)
        return sig

    def live_ids(self):
        """Signal ids whose trade is still open in the indicator."""
        return {self.trade.id} if self.trade else set()
