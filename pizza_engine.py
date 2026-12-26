"""Pizza Empire — pure game engine v3 (reference implementation, no Telegram).

v3 = v2 + anger tiers/tips, VIP, order deadline + urgent badge, rescue loan,
bankruptcy cooldown, upgrades, star-gated menu, daily events, bonus cap,
external-rating gating, per-restaurant lock, event log, per-player stats,
team streak rewards, spoiled-delivery abort, backlog/tick customer generation.
"""
from __future__ import annotations

import functools
import math
import random
import threading
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

RIYADH = ZoneInfo("Asia/Riyadh")  # cron 00:00 settle, rest hour until 01:00

ROLE_LIMITS = {"manager": 1, "chef": 2, "cashier": 3, "packer": 2, "buyer": 3, "driver": 3}
VACATION_LIMIT = 10
DELIVERY_MAX_BATCH = 3
MAX_TOUR_SPREAD = 6
SECONDS_PER_BLOCK = 12
BAKE_GRACE_S = 60
OVEN_SLOTS, WARMER_CAP, WARMER_SPOIL_S = 4, 6, 3600
PACK_HOLD_S = 90
COLD_S, SPOIL_S = 240, 600
JOIN_TTL_S, MAX_LAYERS = 3600, 8
STRICT_ORDER = False
START_TREASURY, UTILITIES, BANKRUPTCY_FLOOR = 3000.0, 100.0, -300.0
BASE_ORDERS_PER_HOUR = 3.5           # tuned by sim_balance.py
RENT_BASE, RENT_PER_STAR = 100.0, 250.0  # rent = base + per_star * stars (prestige location)
DEFAULT_SALARY, NEWBIE_DAYS = 100.0, 3  # new restaurants pay no rent for their first days
MULT_SLOPE, VALUE_SLOPE = 0.2, 0.05    # effect of stars on order volume / order value (per star above 3)
PROFIT_TAX_THRESHOLD, PROFIT_TAX_RATE = 500.0, 0.25   # wealth sink: tax on daily net above threshold
STAR_FLOOR, STAR_SPAN, STAR_POWER = 0.35, 0.60, 1.3   # raw score -> stars curve (5 stars needs near-perfection)

TENSE_AT = 0.5                      # fraction of patience after which a customer is "tense"
TIP_RATE = 0.08                     # tip if the cashier confirmed while the customer was calm
ORDER_WAIT_S, URGENT_FRACTION = 480, 0.25
VIP_MULT, VIP_PATIENCE = 1.5, 0.6
LOAN_AMOUNT, LOAN_FEE, LOAN_REPAY_RATE = 1000.0, 0.2, 0.3
LOAN_COOLDOWN_S, LOAN_TRIGGER = 7 * 86400, 600.0
RESTART_COOLDOWN_S = 7 * 86400
BONUS_CAP = 0.15                    # of the treasury at the start of the day
EXTERNAL_DAILY_CAP, EXTERNAL_MIN_AGE_S = 5, 3600
STREAK_STEP, STREAK_REWARD, STREAK_MAX_DAILY = 25, 40, 4
SHORTAGE_MULT, UPGRADE_RESERVE = 1.5, 500.0

UNIT_PRICE = {"dough": 3, "sauce": 2, "cheese": 3, "olives": 2, "pepperoni": 5, "veggies": 3,
              "chicken": 6, "fries": 6, "soda": 4, "ketchup": 1, "box_s": 2, "box_l": 3}
CAPACITY = {k: 60 for k in UNIT_PRICE}

RECIPES = {
    "margherita": dict(steps=["dough", "sauce", "cheese"], bake=45, price=55, min=1),
    "pepperoni": dict(steps=["dough", "sauce", "cheese", "pepperoni"], bake=60, price=75, min=1),
    "veggie": dict(steps=["dough", "sauce", "cheese", "olives", "veggies"], bake=55, price=70, min=1),
    "chicken": dict(steps=["dough", "sauce", "cheese", "chicken"], bake=60, price=80, min=1),
    "quattro": dict(steps=["dough", "sauce", "cheese", "olives", "pepperoni"], bake=65, price=95, min=4),
    "special": dict(steps=["dough", "sauce", "cheese", "pepperoni", "chicken", "veggies"], bake=70, price=120, min=5),
}
EXTRAS = {"fries": 20, "soda": 12, "ketchup": 5}
HOUSES = {1: (1, 2), 2: (2, 2), 3: (2, 4), 4: (5, 1), 5: (6, 2), 6: (6, 5), 7: (9, 9)}
UPGRADES = {                         # cost, max level, extra daily upkeep per level
    "oven": dict(cost=1200, max=4, upkeep=20),       # +1 oven slot / level
    "warmer": dict(cost=800, max=3, upkeep=10),      # +2 warmer capacity / level
    "stock": dict(cost=600, max=3, upkeep=10),       # +20 stock capacity / level
    "insulated": dict(cost=1000, max=1, upkeep=15),  # cold & spoil timers +25%
    "bike": dict(cost=900, max=1, upkeep=15),        # 12s -> 9s per block
}


class GameError(Exception):
    """Rule violation; the bot shows str(e) to the player."""


def star_mult(s): return 1 + MULT_SLOPE * (s - 3)
def star_value(s): return 1 + VALUE_SLOPE * (s - 3)
def manhattan(a, b): return abs(a[0] - b[0]) + abs(a[1] - b[1])


def locked(fn):
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        with self.lock:
            return fn(self, *a, **k)
    return wrapper


@dataclass
class Staff:
    user_id: int
    role: str
    salary: float = DEFAULT_SALARY
    status: str = "active"
    joined_at: float = 0.0


@dataclass
class Pizza:
    kind: str
    order_id: int | None = None
    layers: list = field(default_factory=list)
    state: str = "assembling"
    oven_in: float = 0
    out_ts: float = 0
    warm_since: float = 0
    boxed_ts: float = 0
    wrong: bool = False
    counted: bool = False


@dataclass
class Order:
    id: int
    kind: str
    extras: list
    house: int
    price: float
    confirmed_at: float
    promised_by: float
    mismatch: bool = False
    vip: bool = False
    tip_rate: float = 0.0
    rate_counts: bool = True
    pizza: Pizza | None = None
    extras_ready: bool = False
    box_ok: bool = True
    status: str = "confirmed"        # confirmed | ready | done | cancelled


@dataclass
class Customer:
    id: int
    wanted_kind: str
    wanted_extras: list
    house: int
    start: float
    deadline: float
    vip: bool = False
    rated: bool = True
    left: bool = False
    served: bool = False

    def mood(self, now):
        if self.left or now > self.deadline: return "angry"
        used = (now - self.start) / max(1e-9, self.deadline - self.start)
        return "tense" if used >= TENSE_AT else "calm"


@dataclass
class DayStats:
    treasury_start: float = START_TREASURY
    revenue: float = 0
    purchases: float = 0
    bonuses: float = 0
    waste: float = 0
    confirmed: int = 0
    ok: int = 0
    customers: int = 0
    angry_left: int = 0
    ratings: list = field(default_factory=list)


class Registry:
    """Cross-restaurant rules (bankruptcy cooldown before founding a new restaurant)."""
    def __init__(self, clock):
        self.clock, self.bankrupt = clock, {}

    def record_bankruptcy(self, uids):
        for u in uids: self.bankrupt[u] = self.clock()

    def can_create(self, uid):
        ts = self.bankrupt.get(uid)
        if ts is not None and self.clock() - ts < RESTART_COOLDOWN_S:
            raise GameError("لا يمكنك تأسيس مطعم جديد قبل مرور 7 أيام على إفلاس مطعمك")


class Restaurant:
    def __init__(self, name, clock, owner_id=None, registry=None):
        self.name, self.clock, self.owner_id, self.registry = name, clock, owner_id, registry
        self.treasury, self.lifetime_gross, self.stars = START_TREASURY, 0.0, 3.0
        self.closed = self.deleted = False
        self.staff: dict[int, Staff] = {}
        self.wallets: dict[int, float] = defaultdict(float)
        self.pending_joins: dict[int, tuple[str, float]] = {}
        self.stock = {k: 40 for k in UNIT_PRICE}
        self.orders: dict[int, Order] = {}
        self.customers: dict[int, Customer] = {}
        self.ovens: list[Pizza] = []
        self.warmer: list[Pizza] = []
        self.day = DayStats()
        self.lvl: Counter = Counter()
        self.event: str | None = None
        self.event_item: str | None = None
        self.loan_debt, self.last_loan_at = 0.0, None
        self.streak, self.streak_rewards, self.days_open = 0, 0, 0
        self.stats: dict = defaultdict(Counter)
        self.log: deque = deque(maxlen=5000)
        self.ext_count: Counter = Counter()
        self.lock = threading.RLock()
        self._cid = 1000

    def __getstate__(self):
        state = self.__dict__.copy()
        state["lock"] = None
        state["clock"] = None
        state["registry"] = None
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.lock = threading.RLock()

    # ---------------------------------------------------------- derived values
    oven_slots = property(lambda s: OVEN_SLOTS + s.lvl["oven"])
    warmer_cap = property(lambda s: WARMER_CAP + 2 * s.lvl["warmer"])
    cold_s = property(lambda s: COLD_S * (1.25 if s.lvl["insulated"] else 1))
    spoil_s = property(lambda s: SPOIL_S * (1.25 if s.lvl["insulated"] else 1))
    sec_per_block = property(lambda s: 9 if s.lvl["bike"] else SECONDS_PER_BLOCK)

    def capacity(self, item): return CAPACITY[item] + 20 * self.lvl["stock"]
    def menu(self): return [k for k, v in RECIPES.items() if self.stars >= v["min"]]

    def purchase_price(self, item):
        p = UNIT_PRICE[item]
        return p * SHORTAGE_MULT if self.event == "shortage" and item == self.event_item else p

    def _log(self, event, /, **meta): self.log.append((self.clock(), event, meta))
    def _stat(self, by, key, n=1):
        if by is not None: self.stats[by][key] += n

    # ----------------------------------------------------------------- staffing
    def _count(self, role, status="active"):
        return sum(1 for s in self.staff.values() if s.role == role and s.status == status)

    def hire(self, user_id, role, salary=DEFAULT_SALARY):
        if role not in ROLE_LIMITS: raise GameError("وظيفة غير معروفة")
        if user_id in self.staff: raise GameError("اللاعب موظف بالفعل")
        if self._count(role) >= ROLE_LIMITS[role]:
            raise GameError(f"اكتمل عدد {role} (الحد {ROLE_LIMITS[role]})")
        self.staff[user_id] = Staff(user_id, role, salary, joined_at=self.clock())

    def _manager_only(self, uid):
        s = self.staff.get(uid)
        if not s or s.role != "manager" or s.status != "active":
            raise GameError("هذه الصلاحية للمدير فقط")

    def request_join(self, user_id, role):
        if user_id in self.staff: raise GameError("أنت موظف بالفعل")
        self.pending_joins[user_id] = (role, self.clock())

    def approve_join(self, manager_id, user_id):
        self._manager_only(manager_id)
        role, ts = self.pending_joins.pop(user_id, (None, 0))
        if role is None or self.clock() - ts > JOIN_TTL_S: raise GameError("انتهى طلب الانضمام")
        self.hire(user_id, role)

    def reject_join(self, manager_id, user_id):
        self._manager_only(manager_id)
        self.pending_joins.pop(user_id, None)

    def set_vacation(self, manager_id, user_id):
        self._manager_only(manager_id)
        if sum(1 for s in self.staff.values() if s.status == "vacation") >= VACATION_LIMIT:
            raise GameError("الحد الأقصى للإجازات 10 لاعبين")
        self.staff[user_id].status = "vacation"

    def recall(self, manager_id, user_id):
        self._manager_only(manager_id)
        s = self.staff[user_id]
        if self._count(s.role) >= ROLE_LIMITS[s.role]: raise GameError("لا يوجد مقعد شاغر لهذه الوظيفة")
        s.status = "active"

    def fire(self, manager_id, user_id):
        self._manager_only(manager_id)
        self.staff.pop(user_id, None)

    def resign(self, user_id):
        s = self.staff.pop(user_id, None)
        if s is None: raise GameError("لست موظفاً هنا")
        if not self.staff:
            self.closed = self.deleted = True
            return "deleted", None
        if s.role == "manager":
            heir = min(self.staff.values(), key=lambda x: (x.status != "active", x.joined_at))
            heir.role, heir.status = "manager", "active"
            return "promoted", heir.user_id
        return "left", None

    @locked
    def bonus(self, manager_id, user_id, amount):
        self._manager_only(manager_id)
        cap = BONUS_CAP * self.day.treasury_start
        if amount <= 0 or amount > self.treasury: raise GameError("مبلغ المكافأة غير صالح")
        if self.day.bonuses + amount > cap:
            raise GameError(f"سقف المكافآت اليومي {cap:.0f} (15% من خزينة بداية اليوم)")
        self.treasury -= amount
        self.day.bonuses += amount
        self.wallets[user_id] += amount
        self._log("bonus", to=user_id, amount=amount)

    # --------------------------------------------------- finance: loan, upgrades
    @locked
    def request_rescue(self, manager_id):
        self._manager_only(manager_id)
        if self.treasury >= LOAN_TRIGGER: raise GameError("الخزينة أعلى من حد الإنقاذ")
        if self.last_loan_at is not None and self.clock() - self.last_loan_at < LOAN_COOLDOWN_S:
            raise GameError("قرض الإنقاذ مرة كل 7 أيام")
        self.treasury += LOAN_AMOUNT
        self.loan_debt += LOAN_AMOUNT * (1 + LOAN_FEE)
        self.last_loan_at = self.clock()
        self._log("loan", amount=LOAN_AMOUNT)

    @locked
    def buy_upgrade(self, manager_id, name):
        self._manager_only(manager_id)
        u = UPGRADES[name]
        if self.lvl[name] >= u["max"]: raise GameError("وصلت للحد الأقصى لهذا التطوير")
        if self.treasury - u["cost"] < UPGRADE_RESERVE:
            raise GameError(f"يجب أن يبقى {UPGRADE_RESERVE:.0f} على الأقل في الخزينة بعد الشراء")
        self.treasury -= u["cost"]
        self.lvl[name] += 1
        self._log("upgrade", name=name, level=self.lvl[name])

    def rent(self):
        return 0.0 if self.days_open < NEWBIE_DAYS else RENT_BASE + RENT_PER_STAR * self.stars

    def upkeep(self): return sum(UPGRADES[n]["upkeep"] * l for n, l in self.lvl.items())

    # ------------------------------------------------------- events & customers
    def roll_daily_event(self, rng=random):
        r = rng.random()
        self.event = "peak" if r < .2 else "shortage" if r < .35 else "inspector" if r < .45 else None
        self.event_item = rng.choice(["dough", "sauce", "cheese", "pepperoni", "chicken"]) \
            if self.event == "shortage" else None
        return self.event

    def spawn_customer(self, cid, kind, extras, house, patience, vip=False,
                       external_uid=None, account_age=EXTERNAL_MIN_AGE_S):
        rated = True
        if external_uid is not None:
            if self.ext_count[external_uid] >= EXTERNAL_DAILY_CAP:
                raise GameError("بلغت حد الطلبات الخارجية اليومي من هذا المطعم")
            self.ext_count[external_uid] += 1
            rated = account_age >= EXTERNAL_MIN_AGE_S      # fresh accounts can't move ratings
        now = self.clock()
        patience *= VIP_PATIENCE if vip else 1
        self.customers[cid] = Customer(cid, kind, list(extras), house, now, now + patience, vip, rated)
        self.day.customers += 1

    def spawn_random_customer(self, rng=random):
        self._cid += 1
        self.spawn_customer(self._cid, rng.choice(self.menu()),
                            [e for e in EXTRAS if rng.random() < .4], rng.choice(list(HOUSES)),
                            rng.randint(60, 120), vip=rng.random() < .08)
        return self._cid

    def waiting_customers(self):
        self.sweep_customers()
        return [c for c in self.customers.values() if not c.left and not c.served]

    def tick_minute(self, rng=random):
        """Call once per minute; customers only arrive while a cashier is online."""
        if not self._count("cashier"): return []
        mult = 2 if self.event == "peak" else 1
        return [self.spawn_random_customer(rng) for _ in range(poisson_customers(self.stars, rng, mult))]

    def on_cashier_online(self, rng=random):
        """Backlog: a cashier who logs into an empty queue still finds up to 2 customers."""
        if not self.waiting_customers():
            return [self.spawn_random_customer(rng) for _ in range(2)]
        return []

    def sweep_customers(self):
        for c in self.customers.values():
            if not c.left and not c.served and self.clock() > c.deadline:
                c.left = True
                self.day.angry_left += 1
                self._break_streak()

    # ----------------------------------------------------------------- cashier
    @locked
    def confirm_order(self, cid, kind, extras, by=None):
        self.sweep_customers()
        c = self.customers[cid]
        if c.left: raise GameError("العميل غادر غاضباً")
        if c.served: raise GameError("تم تأكيد هذا الطلب")
        if kind not in self.menu(): raise GameError("هذا الصنف غير متاح بتقييمك الحالي")
        now = self.clock()
        price = (RECIPES[kind]["price"] + sum(EXTRAS[e] for e in extras)) * (VIP_MULT if c.vip else 1)
        o = Order(cid, kind, sorted(extras), c.house, price, now, now + ORDER_WAIT_S,
                  vip=c.vip, rate_counts=c.rated,
                  tip_rate=TIP_RATE if c.mood(now) == "calm" else 0.0)
        o.mismatch = kind != c.wanted_kind or sorted(extras) != sorted(c.wanted_extras)
        c.served = True
        self.orders[cid] = o
        self.day.confirmed += 1
        self._stat(by, "orders")
        self._log("confirm", order=cid, by=by, mismatch=o.mismatch)
        self._match_warmer(o)
        return o

    def is_urgent(self, o):
        return o.promised_by - self.clock() <= ORDER_WAIT_S * URGENT_FRACTION

    def kitchen_queue(self):
        """Seniority order (re-queued orders keep their original timestamp)."""
        q = [o for o in self.orders.values() if o.status == "confirmed" and o.pizza is None]
        return sorted(q, key=lambda o: o.confirmed_at)

    def queue_view(self): return [(o, self.is_urgent(o)) for o in self.kitchen_queue()]

    # -------------------------------------------------------------------- chef
    def start_pizza(self, order_id):
        o = self.orders[order_id]
        if o.pizza is not None: raise GameError("الطلب قيد التحضير")
        p = o.pizza = Pizza(o.kind, order_id)
        return p

    def start_prebake(self, kind):
        if kind not in self.menu(): raise GameError("هذا الصنف غير متاح بتقييمك الحالي")
        if len(self.warmer) + sum(1 for p in self.ovens if p.order_id is None) >= self.warmer_cap:
            raise GameError("الحافظة الدافئة ممتلئة")
        return Pizza(kind)

    def add_layer(self, p, ingredient):
        if p.state != "assembling" or len(p.layers) >= MAX_LAYERS: raise GameError("لا يمكن إضافة مكونات الآن")
        steps = RECIPES[p.kind]["steps"]
        if STRICT_ORDER and (len(p.layers) >= len(steps) or ingredient != steps[len(p.layers)]):
            raise GameError(f"❌ الترتيب خاطئ، المطلوب: {steps[len(p.layers)]}")
        if self.stock[ingredient] < 1: raise GameError(f"نفد المخزون: {ingredient}")
        self.stock[ingredient] -= 1
        p.layers.append(ingredient)

    def to_oven(self, p):
        if not p.layers: raise GameError("البيتزا فارغة")
        if len(self.ovens) >= self.oven_slots: raise GameError("الفرن ممتلئ")
        p.state, p.oven_in = "in_oven", self.clock()
        self.ovens.append(p)

    @locked
    def take_out(self, p, by=None):
        """raw | burned | baked | baked_wrong | warmed. Raw/burned can only be trashed."""
        if p.state != "in_oven": raise GameError("ليست داخل الفرن")
        self.ovens.remove(p)
        limit, elapsed = RECIPES[p.kind]["bake"], self.clock() - p.oven_in
        p.out_ts = self.clock()
        if elapsed < limit or elapsed > limit + BAKE_GRACE_S:
            p.state = "raw" if elapsed < limit else "burned"
            self._waste(p, by); self._break_streak(); self._stat(by, p.state)
            self._log(p.state, by=by, kind=p.kind)
            return p.state
        p.state = "baked"
        p.wrong = p.layers != RECIPES[p.kind]["steps"]
        self._stat(by, "baked")
        if p.order_id is None and not p.wrong:
            self.to_warmer(p)
            return "warmed"
        if p.wrong: self._break_streak()
        return "baked_wrong" if p.wrong else "baked"

    @locked
    def to_warmer(self, p):
        if p.state != "baked": raise GameError("لا يمكن حفظ هذه البيتزا")
        if len(self.warmer) >= self.warmer_cap: raise GameError("الحافظة الدافئة ممتلئة")
        self._detach(p)
        p.state, p.warm_since = "warmed", self.clock()
        self.warmer.append(p)
        for o in self.kitchen_queue(): self._match_warmer(o)

    @locked
    def trash(self, p, by=None):
        self._waste(p, by)
        p.state = "trashed"
        if p in self.ovens: self.ovens.remove(p)
        if p in self.warmer: self.warmer.remove(p)
        self._detach(p)
        self._log("trash", by=by)

    def _detach(self, p):
        o = self.orders.get(p.order_id)
        if o and o.pizza is p and o.status == "confirmed": o.pizza = None
        p.order_id = None

    def _match_warmer(self, o):
        if o.pizza is not None or o.status != "confirmed": return False
        want = RECIPES[o.kind]["steps"]
        for w in sorted(self.warmer, key=lambda x: x.warm_since):
            if w.layers == want and self.clock() - w.warm_since <= WARMER_SPOIL_S:
                self.warmer.remove(w)
                w.order_id, w.kind, w.wrong, w.state, w.out_ts = o.id, o.kind, False, "baked", self.clock()
                o.pizza = w
                return True
        return False

    def sweep_warmer(self):
        for w in list(self.warmer):
            if self.clock() - w.warm_since > WARMER_SPOIL_S: self.trash(w)

    def send_extras(self, order_id):
        o = self.orders[order_id]
        for e in o.extras:
            if self.stock[e] < 1: raise GameError(f"نفد المخزون: {e}")
        for e in o.extras: self.stock[e] -= 1
        o.extras_ready = True

    def _waste(self, p, by=None):
        if p.counted: return
        p.counted = True
        v = sum(UNIT_PRICE[i] for i in p.layers)
        self.day.waste += v
        self._stat(by, "waste_value", v)

    # ------------------------------------------------------------------ packer
    def trash_cold(self, order_id, by=None):
        o = self.orders[order_id]; p = o.pizza
        if p is None or p.state != "baked" or self.clock() - p.out_ts <= PACK_HOLD_S:
            raise GameError("لا توجد بيتزا باردة لرميها")
        self.trash(p, by)

    @locked
    def pack(self, order_id, box, by=None):
        o = self.orders[order_id]; p = o.pizza
        if o.status != "confirmed" or not p or p.state != "baked" or p.wrong:
            raise GameError("لا توجد بيتزا صالحة للتغليف")
        if self.clock() - p.out_ts > PACK_HOLD_S: raise GameError("(باردة) ارمها في سلة القمامة")
        if o.extras and not o.extras_ready: raise GameError("الإضافات لم تصل بعد")
        key = {"small": "box_s", "large": "box_l"}[box]
        if self.stock[key] < 1: raise GameError("لا توجد علب بهذا المقاس")
        self.stock[key] -= 1
        o.box_ok = box == ("large" if o.extras else "small")
        p.state, p.boxed_ts, o.status = "boxed", self.clock(), "ready"
        self._stat(by, "packed")

    # -------------------------------------------------------------- purchasing
    def start_trip(self, item, qty, by=None):
        price = self.purchase_price(item)
        cost = price * qty
        if self.treasury < cost: raise GameError("رصيد الخزينة لا يكفي")
        self.treasury -= cost
        self.day.purchases += cost
        self._stat(by, "bought_value", cost)
        return dict(item=item, qty=qty, price=price, by=by)

    def finish_trip(self, trip):
        item, qty = trip["item"], trip["qty"]
        added = min(qty, self.capacity(item) - self.stock[item])
        self.stock[item] += added
        surplus_value = (qty - added) * trip["price"]
        self.day.waste += surplus_value
        self._stat(trip.get("by"), "waste_value", surplus_value)
        return added

    # ---------------------------------------------------------------- delivery
    def plan_tour(self, order_ids):
        if not 1 <= len(order_ids) <= DELIVERY_MAX_BATCH: raise GameError("الجولة من 1 إلى 3 طلبات")
        if any(self.orders[i].status != "ready" for i in order_ids): raise GameError("طلب غير جاهز")
        pts = [HOUSES[self.orders[i].house] for i in order_ids]
        if max(manhattan(a, b) for a in pts for b in pts) > MAX_TOUR_SPREAD:
            raise GameError("المنازل متباعدة؛ اختر طلبات أقرب لبعضها")
        pos, left, route, t = (0, 0), list(order_ids), [], 0
        while left:
            nxt = min(left, key=lambda i: manhattan(pos, HOUSES[self.orders[i].house]))
            hp = HOUSES[self.orders[nxt].house]
            t += manhattan(pos, hp) * self.sec_per_block
            route.append((nxt, t)); pos = hp; left.remove(nxt)
        return route

    @locked
    def abort_delivery(self, order_id, by=None):
        """Driver turns back with a spoiled order: waste + rating 2 (instead of 1), no payment."""
        o = self.orders[order_id]; p = o.pizza
        if o.status != "ready" or self.clock() - p.boxed_ts <= self.spoil_s:
            raise GameError("الطلب لا يزال صالحاً للتسليم")
        if o.rate_counts: self.day.ratings.append(2)
        self._waste(p, by); self._break_streak()
        p.state, o.status = "spoiled", "cancelled"
        self._log("abort", order=order_id, by=by)

    @locked
    def deliver(self, order_id, at_house, by=None):
        o = self.orders[order_id]; p = o.pizza
        now = self.clock(); age = now - p.boxed_ts
        late = now > o.promised_by
        if at_house != o.house or age > self.spoil_s:
            rating, factor, state = 1, 0.0, "spoiled"
        elif age > self.cold_s:
            rating, factor, state = 3, 0.5, "cold"
        else:
            rating, factor, state = (4 if age > 0.7 * self.cold_s else 5), 1.0, "delivered"
        if o.mismatch: rating = min(rating, 2)
        if not o.box_ok: rating = min(rating, 3)
        if late: rating = min(rating, 4)
        pay = o.price * star_value(self.stars) * factor
        if state == "delivered" and not late: pay += o.price * o.tip_rate
        self.treasury += pay
        self.day.revenue += pay
        self.lifetime_gross += pay
        if o.rate_counts: self.day.ratings.append(rating)
        clean = state == "delivered" and not o.mismatch and o.box_ok and not late
        if clean:
            self.day.ok += 1
            self._extend_streak()
        else:
            self._break_streak()
        if state == "spoiled": self._waste(p, by)
        p.state, o.status = state, "done"
        self._stat(by, "delivered_" + state)
        self._log("deliver", order=order_id, by=by, state=state, pay=round(pay, 1))
        return round(pay, 1), rating

    # ---------------------------------------------------- team streak reward
    def _extend_streak(self):
        self.streak += 1
        if self.streak % STREAK_STEP == 0 and self.streak_rewards < STREAK_MAX_DAILY:
            self.streak_rewards += 1       # system-funded personal wallets, NOT the treasury
            for s in self.staff.values():
                if s.status == "active": self.wallets[s.user_id] += STREAK_REWARD
            self._log("streak", n=self.streak)

    def _break_streak(self): self.streak = 0

    # ------------------------------------------------------------ end of day
    @locked
    def settle_day(self, rng=random):
        if self.closed: raise GameError("المطعم مغلق")
        self.sweep_customers(); self.sweep_warmer()
        for uid, (_, ts) in list(self.pending_joins.items()):
            if self.clock() - ts > JOIN_TTL_S: del self.pending_joins[uid]
        d = self.day
        payroll = 0.0
        for s in self.staff.values():
            if s.status == "active":
                payroll += s.salary
                self.wallets[s.user_id] += s.salary
        fixed = self.rent() + UTILITIES + self.upkeep()
        self.treasury -= payroll + fixed
        net = d.revenue - d.purchases - d.bonuses - payroll - fixed

        tax = max(0.0, net - PROFIT_TAX_THRESHOLD) * PROFIT_TAX_RATE
        self.treasury -= tax
        repaid = 0.0
        if net > 0 and self.loan_debt > 0:             # loan repayment from profit only
            repaid = min(self.loan_debt, net * LOAN_REPAY_RATE, max(0.0, self.treasury))
            self.treasury -= repaid; self.loan_debt -= repaid

        Q = d.ok / d.confirmed if d.confirmed else 1
        A = 1 - d.angry_left / d.customers if d.customers else 1
        W = 1 - min(1, 4 * d.waste / d.revenue) if d.revenue else 1
        R = (sum(d.ratings) / len(d.ratings) - 1) / 4 if d.ratings else 0.5
        raw = 0.35 * Q + 0.25 * A + 0.15 * W + 0.25 * R
        target = 1 + 4 * max(0.0, min(1.0, (raw - STAR_FLOOR) / STAR_SPAN)) ** STAR_POWER
        before = self.stars
        self.stars = max(1, min(5, 0.7 * self.stars + 0.3 * target))
        if self.event == "inspector":                  # clean kitchen => +0.15, wasteful => -0.15
            clean = d.revenue > 0 and d.waste / d.revenue < 0.05
            self.stars = max(1, min(5, self.stars + (0.15 if clean else -0.15)))
        if self.treasury < 0: self.stars = max(1, self.stars - 0.2)
        if self.treasury < BANKRUPTCY_FLOOR:
            self.closed = True
            if self.registry:
                mgrs = [s.user_id for s in self.staff.values() if s.role == "manager"]
                self.registry.record_bankruptcy({*mgrs, *([self.owner_id] if self.owner_id else [])})
        report = dict(net=round(net, 1), stars_before=round(before, 2), stars_after=round(self.stars, 2),
                      rank_score=round(net + 0.1 * self.lifetime_gross + 150 * self.stars, 1),
                      treasury=round(self.treasury, 1), loan_debt=round(self.loan_debt, 1),
                      loan_repaid=round(repaid, 1), tax=round(tax, 1), event=self.event, closed=self.closed)
        self._log("settle", **report)
        self.day = DayStats(treasury_start=self.treasury)
        self.days_open += 1
        self.streak_rewards = 0
        self.ext_count.clear()
        return report

    def player_report(self):
        """Manager report: who produced / wasted what (original spec §3-و)."""
        return {uid: dict(c) for uid, c in self.stats.items()}


def poisson_customers(stars, rng=random, mult=1.0):
    limit, n, p = math.exp(-BASE_ORDERS_PER_HOUR * star_mult(stars) * mult / 60), 0, rng.random()
    while p > limit:
        n += 1
        p *= rng.random()
    return n
