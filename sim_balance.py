"""Balance simulator: bots with skill profiles play N days against the v3 engine.
Pipelines are processed order-by-order with sampled delays (approximation of concurrency)."""
import random, statistics, sys
from pizza_engine import *

SKILL = {  # per-minute throughput per chef/cashier, mean delays (s), error probabilities
    "novice":  dict(chef=.5,  cash=1.1, pack=70, drive=240, burn=.20, wrong=.15, mis=.10, box=.20, house=.10),
    "average": dict(chef=.75, cash=2.0, pack=35, drive=150, burn=.08, wrong=.06, mis=.04, box=.08, house=.04),
    "expert":  dict(chef=1.0, cash=4.0, pack=20, drive=100, burn=.02, wrong=.01, mis=.01, box=.02, house=.01),
}
CREWS = {"small": dict(chef=1, cashier=1, packer=1, buyer=1, driver=1),
         "big":   dict(chef=2, cashier=2, packer=2, buyer=1, driver=2)}
ACTIVE_MIN = 360


def play(crew, skill, days, seed, upgrades=False):
    rng, S = random.Random(seed), SKILL[skill]
    t = [0.0]
    r = Restaurant("Sim", lambda: t[0]); uid = 1
    r.hire(uid, "manager")
    for role, n in CREWS[crew].items():
        for _ in range(n): uid += 1; r.hire(uid, role)
    nchef, ncash = CREWS[crew]["chef"], CREWS[crew]["cashier"]
    delivered = nets = 0
    chef_tok = cash_tok = 0.0

    def restock():
        for item in UNIT_PRICE:
            if r.stock[item] < 12:
                q = max(0, r.capacity(item) - r.stock[item]) + (6 if rng.random() < .15 else 0)  # sloppy overbuy
                try: r.finish_trip(r.start_trip(item, q))
                except GameError: pass

    def pipeline(o):
        base = t[0]
        try:
            for _ in range(3):
                if o.pizza is None: r.start_pizza(o.id)
                p = o.pizza
                steps = RECIPES[o.kind]["steps"]
                for i in (steps[:-1] if rng.random() < S["wrong"] else steps): r.add_layer(p, i)
                r.to_oven(p)
                bake = RECIPES[o.kind]["bake"]
                t[0] += bake + (BAKE_GRACE_S + rng.uniform(5, 40) if rng.random() < S["burn"] else rng.uniform(0, 45))
                res = r.take_out(p)
                if res != "baked": r.trash(p); continue
                t[0] += max(5, rng.gauss(S["pack"], S["pack"] / 3))
                if t[0] - p.out_ts > PACK_HOLD_S: r.trash_cold(o.id); continue
                if o.extras: r.send_extras(o.id)
                want = "large" if o.extras else "small"
                r.pack(o.id, want if rng.random() > S["box"] else ("small" if want == "large" else "large"))
                break
            if o.status != "ready": return False
            t[0] += max(30, rng.gauss(S["drive"], S["drive"] / 3))
            house = o.house if rng.random() > S["house"] else rng.choice(list(HOUSES))
            if t[0] - o.pizza.boxed_ts > r.spoil_s: r.abort_delivery(o.id)
            else: r.deliver(o.id, house)
            return True
        except GameError:
            return False
        finally:
            t[0] = base

    for day in range(days):
        base = day * 86400.0
        t[0] = base; r.roll_daily_event(rng)
        for m in range(ACTIVE_MIN):
            t[0] = base + m * 60
            r.tick_minute(rng); restock()
            cash_tok += ncash * S["cash"]
            for c in r.waiting_customers():
                if cash_tok < 1: break
                cash_tok -= 1
                kind = c.wanted_kind if rng.random() > S["mis"] else rng.choice(r.menu())
                try: r.confirm_order(c.id, kind, c.wanted_extras)
                except GameError: pass
            chef_tok += nchef * S["chef"]
            for o in r.kitchen_queue():
                if chef_tok < 1: break
                chef_tok -= 1
                delivered += pipeline(o)
            cash_tok, chef_tok = min(cash_tok, 3), min(chef_tok, 3)
        t[0] = base + ACTIVE_MIN * 60
        # manager reacts: take a rescue loan if broke, buy an oven when rich
        try:
            if r.treasury < LOAN_TRIGGER: r.request_rescue(1)
            elif upgrades and r.treasury > 6000: r.buy_upgrade(1, "oven")
        except GameError: pass
        rep = r.settle_day(rng); nets += rep["net"] - rep["tax"]
        if rep["closed"]: return dict(days=day + 1, stars=r.stars, treasury=r.treasury, net=nets / (day + 1),
                                       closed=True, delivered=delivered)
    return dict(days=days, stars=r.stars, treasury=r.treasury, net=nets / days, closed=False, delivered=delivered)


if __name__ == "__main__":
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 21
    print(f"{'crew':6} {'skill':8} {'stars':>6} {'treasury':>9} {'net/day':>8} {'orders/day':>10} {'bankrupt':>9}")
    for crew in CREWS:
        for skill in SKILL:
            runs = [play(crew, skill, days, seed) for seed in range(5)]
            f = lambda k: statistics.mean(x[k] for x in runs)
            print(f"{crew:6} {skill:8} {f('stars'):6.2f} {f('treasury'):9.0f} {f('net'):8.0f} "
                  f"{f('delivered')/days:10.1f} {sum(x['closed'] for x in runs):>6}/5")
