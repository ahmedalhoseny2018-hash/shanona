import random
import pytest
from pizza_engine import *


def make(**kw):
    t = [0.0]
    r = Restaurant("T", lambda: t[0], **kw)
    r.hire(1, "manager")
    return r, t


def cook(r, t, oid, kind=None, by=None, wait=None):
    p = r.start_pizza(oid)
    for i in RECIPES[p.kind]["steps"]: r.add_layer(p, i)
    r.to_oven(p); t[0] += wait if wait is not None else RECIPES[p.kind]["bake"] + 1
    return p, r.take_out(p, by)


def order(r, cid, kind="margherita", extras=(), patience=100, **kw):
    r.spawn_customer(cid, kind, list(extras), 2, patience, **kw)
    return r.confirm_order(cid, kind, list(extras))


def test_role_limits_and_vacation_cap():
    r, t = make()
    r.hire(2, "chef"); r.hire(3, "chef")
    with pytest.raises(GameError): r.hire(4, "chef")
    for uid in range(100, 110): r.staff[uid] = Staff(uid, "driver", status="vacation")
    with pytest.raises(GameError, match="10"): r.set_vacation(1, 2)


def test_bake_window_raw_ok_burned():
    r, t = make(); order(r, 1, "pepperoni")
    assert cook(r, t, 1, wait=30)[1] == "raw"
    r.trash(r.ovens[0] if r.ovens else r.orders[1].pizza)
    p = r.start_pizza(1)
    for i in RECIPES["pepperoni"]["steps"]: r.add_layer(p, i)
    r.to_oven(p); t[0] += 60 + BAKE_GRACE_S + 1
    assert r.take_out(p) == "burned"


def test_wrong_recipe_to_warmer_and_match():
    r, t = make(); order(r, 1, "pepperoni")
    p = r.start_pizza(1)
    for i in ["dough", "sauce", "cheese"]: r.add_layer(p, i)
    r.to_oven(p); t[0] += 61
    assert r.take_out(p) == "baked_wrong"
    r.to_warmer(p)
    assert r.kitchen_queue()[0].id == 1               # pepperoni order re-queued
    o2 = order(r, 2, "margherita")
    assert o2.pizza is p and p.state == "baked"
    r.pack(2, "small")


def test_warmer_spoils():
    r, t = make()
    p = r.start_prebake("margherita")
    for i in RECIPES["margherita"]["steps"]: r.add_layer(p, i)
    r.to_oven(p); t[0] += 46
    assert r.take_out(p) == "warmed"
    t[0] += WARMER_SPOIL_S + 1
    r.sweep_warmer()
    assert not r.warmer and r.day.waste > 0


def test_cold_trash_requeues_with_seniority():
    r, t = make(); order(r, 1); t[0] += 5; order(r, 2)
    cook(r, t, 2)
    t[0] += PACK_HOLD_S + 1
    with pytest.raises(GameError, match="باردة"): r.pack(2, "small")
    r.trash_cold(2)
    assert [o.id for o in r.kitchen_queue()] == [1, 2]   # oldest first


def test_angry_customer_blocked_and_mood_tip():
    r, t = make()
    r.spawn_customer(1, "margherita", [], 2, patience=100)
    t[0] += 60
    r.spawn_customer(2, "margherita", [], 2, patience=100)
    assert r.confirm_order(2, "margherita", []).tip_rate == TIP_RATE      # calm
    t[0] += 150
    with pytest.raises(GameError, match="غادر"): r.confirm_order(1, "margherita", [])
    r.spawn_customer(3, "margherita", [], 2, patience=100); t[0] += 70
    assert r.confirm_order(3, "margherita", []).tip_rate == 0              # tense


def test_urgent_badge_and_late_rating():
    r, t = make(); order(r, 1)
    assert not r.queue_view()[0][1]
    t[0] += ORDER_WAIT_S * 0.8
    assert r.queue_view()[0][1]


def test_full_delivery_tip_and_streak_reward():
    r, t = make(); r.hire(2, "chef")
    for n in range(STREAK_STEP):
        order(r, n + 1); cook(r, t, n + 1); r.pack(n + 1, "small")
        pay, rating = r.deliver(n + 1, 2)
        assert rating == 5
    assert r.wallets[2] == STREAK_REWARD and r.treasury > START_TREASURY


def test_vip_price_and_patience():
    r, t = make()
    r.spawn_customer(1, "margherita", [], 2, 100, vip=True)
    assert r.customers[1].deadline == pytest.approx(100 * VIP_PATIENCE)
    assert r.confirm_order(1, "margherita", []).price == 55 * VIP_MULT


def test_abort_delivery():
    r, t = make(); order(r, 1); cook(r, t, 1); r.pack(1, "small")
    with pytest.raises(GameError): r.abort_delivery(1)
    t[0] += SPOIL_S + 1
    r.abort_delivery(1)
    assert r.orders[1].status == "cancelled" and r.day.ratings == [2]


def test_star_gated_menu():
    r, t = make()
    with pytest.raises(GameError): r.spawn_customer(1, "quattro", [], 2, 90); r.confirm_order(1, "quattro", [])
    r.stars = 4.2
    assert "quattro" in r.menu() and "special" not in r.menu()


def test_rescue_loan_and_repayment():
    r, t = make(); r.treasury = 100
    r.request_rescue(1)
    assert r.treasury == 1100 and r.loan_debt == pytest.approx(1200)
    with pytest.raises(GameError): r.request_rescue(1)
    r.treasury = 100; t[0] += LOAN_COOLDOWN_S
    r.request_rescue(1)                               # cooldown passed
    r.day.revenue = 2000
    rep = r.settle_day()
    assert rep["loan_repaid"] > 0


def test_bankruptcy_cooldown():
    t = [0.0]; reg = Registry(lambda: t[0])
    r = Restaurant("X", lambda: t[0], owner_id=7, registry=reg); r.hire(7, "manager")
    r.treasury = -200
    assert r.settle_day()["closed"]
    with pytest.raises(GameError, match="7 أيام"): reg.can_create(7)
    t[0] += RESTART_COOLDOWN_S + 1
    reg.can_create(7)


def test_upgrades_and_upkeep():
    r, t = make()
    r.buy_upgrade(1, "oven")
    assert r.oven_slots == OVEN_SLOTS + 1 and r.upkeep() == 20
    r.treasury = 1000
    with pytest.raises(GameError): r.buy_upgrade(1, "oven")        # reserve rule
    r.treasury = 3000
    r.buy_upgrade(1, "bike"); assert r.sec_per_block == 9


def test_bonus_cap_and_treasury_funded():
    r, t = make(); r.hire(2, "chef")
    cap = BONUS_CAP * START_TREASURY
    r.bonus(1, 2, cap)
    assert r.treasury == START_TREASURY - cap
    with pytest.raises(GameError, match="سقف"): r.bonus(1, 2, 1)


def test_external_gating():
    r, t = make()
    r.spawn_customer(1, "margherita", [], 2, 100, external_uid=9, account_age=60)
    assert not r.customers[1].rated
    for n in range(2, 6): r.spawn_customer(n, "margherita", [], 2, 100, external_uid=9)
    with pytest.raises(GameError): r.spawn_customer(6, "margherita", [], 2, 100, external_uid=9)


def test_events_and_shortage_price():
    r, t = make(); rng = random.Random(1)
    r.event, r.event_item = "shortage", "cheese"
    assert r.purchase_price("cheese") == 3 * SHORTAGE_MULT
    trip = r.start_trip("cheese", 10)
    assert r.treasury == START_TREASURY - 45 and trip["price"] == 4.5


def test_backlog_and_tick():
    r, t = make(); rng = random.Random(3)
    assert r.tick_minute(rng) == []                      # no cashier
    r.hire(2, "cashier")
    assert len(r.on_cashier_online(rng)) == 2
    assert r.on_cashier_online(rng) == []                # queue not empty


def test_resign_and_join_approval():
    r, t = make(); r.hire(2, "chef")
    r.request_join(5, "cashier"); r.approve_join(1, 5)
    assert r.resign(1) == ("promoted", 2)
    assert r.resign(5)[0] == "left"
    assert r.resign(2)[0] == "deleted"


def test_player_report_and_log():
    r, t = make(); order(r, 1)
    p, res = cook(r, t, 1, by=2)
    r.pack(1, "small", by=3); r.deliver(1, 2, by=4)
    rep = r.player_report()
    assert rep[2]["baked"] == 1 and rep[3]["packed"] == 1 and rep[4]["delivered_delivered"] == 1
    assert any(k == "deliver" for _, k, _ in r.log)
