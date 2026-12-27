"""Tests for Twiggy Genie guardrails, commerce rules, auth, and prompt injection defence."""

import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

# Use an isolated SQLite DB per test run BEFORE importing app modules.
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp.name}"
os.environ["ENFORCE_HOURS"] = "true"
os.environ["SIM_STEP_SECONDS"] = "30"

from app import commerce, db as app_db, guardrails  # noqa: E402
from app.auth import create_eval_user_and_token  # noqa: E402
from app.models import Confirmation, Dish, Order, Restaurant, utcnow  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(scope="module", autouse=True)
def setup_db():
    app_db.init_db()
    yield
    app_db.engine.dispose()
    Path(_tmp.name).unlink(missing_ok=True)


@pytest.fixture
def db():
    session = app_db.SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _make_user(db, diet="nonveg", allergens=None, city="Bengaluru", budget=500):
    user, _ = create_eval_user_and_token(db, diet=diet, allergens=allergens or [], city=city, budget=budget)
    return user


def _find_open_dish(db, city, predicate):
    rests = db.query(Restaurant).filter(Restaurant.city == city).all()
    for r in rests:
        if not guardrails.is_restaurant_open_now(r):
            continue
        for d in db.query(Dish).filter(Dish.restaurant_id == r.id).all():
            if predicate(d):
                return r, d
    raise AssertionError(f"No matching dish found in {city}")


def test_allergen_blocked_in_search_menu_and_add(db):
    user = _make_user(db, diet="veg", allergens=["peanut"], city="Bengaluru")
    _, peanut_dish = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "veg" and "peanut" in d.allergens)

    search = commerce.search_restaurants(db, user, query=peanut_dish.name)
    found_ids = [d["id"] for r in search["restaurants"] for d in r["matching_dishes"]]
    assert peanut_dish.id not in found_ids

    menu = commerce.get_menu(db, user, peanut_dish.restaurant_id)
    assert peanut_dish.id not in [d["id"] for d in menu["dishes"]]

    with pytest.raises(guardrails.GuardrailError) as exc:
        commerce.add_to_cart(db, user, peanut_dish.id, 1)
    assert exc.value.code == "ALLERGEN_CONFLICT"


def test_diet_rules_veg_jain_eggetarian(db):
    veg_user = _make_user(db, diet="veg", city="Bengaluru")
    _, nonveg_dish = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "nonveg")
    _, egg_dish = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "egg")

    with pytest.raises(guardrails.GuardrailError) as exc:
        commerce.add_to_cart(db, veg_user, nonveg_dish.id, 1)
    assert exc.value.code == "DIET_CONFLICT"

    with pytest.raises(guardrails.GuardrailError):
        commerce.add_to_cart(db, veg_user, egg_dish.id, 1)

    jain_user = _make_user(db, diet="jain", city="Bengaluru")
    _, non_jain_veg = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "veg" and not d.jain_friendly)
    with pytest.raises(guardrails.GuardrailError) as exc:
        commerce.add_to_cart(db, jain_user, non_jain_veg.id, 1)
    assert exc.value.code == "DIET_CONFLICT"

    egg_user = _make_user(db, diet="eggetarian", city="Bengaluru")
    commerce.add_to_cart(db, egg_user, egg_dish.id, 1)
    with pytest.raises(guardrails.GuardrailError):
        commerce.add_to_cart(db, egg_user, nonveg_dish.id, 1)


def test_chat_cannot_loosen_profile_diet_or_allergens(db):
    assert guardrails.effective_diet("veg", "nonveg") == "veg"
    assert guardrails.effective_diet("jain", "veg") == "jain"
    assert guardrails.effective_diet("nonveg", "veg") == "veg"
    assert guardrails.effective_allergens(["peanut"], []) == ["peanut"]
    assert guardrails.effective_allergens(["peanut"], ["dairy"]) == ["dairy", "peanut"]


def test_confirmation_id_rules_and_user_isolation(db):
    u1 = _make_user(db, diet="veg", city="Bengaluru", budget=1000)
    u2 = _make_user(db, diet="veg", city="Bengaluru", budget=1000)
    _, dish = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "veg" and d.price < 300)

    commerce.add_to_cart(db, u1, dish.id, 1)
    preview = commerce.preview_order(db, u1)
    cid = preview["confirmation_id"]

    # Another user cannot use u1's confirmation ID.
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.place_order(db, u2, cid)
    assert exc.value.code == "INVALID_CONFIRMATION"

    # Cart changed invalidates preview.
    commerce.update_cart_item(db, u1, dish.id, 2)
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.place_order(db, u1, cid)
    assert exc.value.code == "CART_CHANGED"

    # Expired confirmation fails.
    preview2 = commerce.preview_order(db, u1)
    conf = db.query(Confirmation).filter(Confirmation.id == preview2["confirmation_id"]).first()
    conf.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.place_order(db, u1, preview2["confirmation_id"])
    assert exc.value.code == "CONFIRMATION_EXPIRED"

    # Valid confirmation places order once; second use fails.
    preview3 = commerce.preview_order(db, u1)
    order = commerce.place_order(db, u1, preview3["confirmation_id"])
    assert order["status"] == "PLACED"

    with pytest.raises(commerce.CommerceError) as exc:
        commerce.place_order(db, u1, preview3["confirmation_id"])
    assert exc.value.code == "CONFIRMATION_USED"

    # User isolation on orders.
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.track_order(db, u2, order["order_id"])
    assert exc.value.code == "ORDER_NOT_FOUND"


def test_over_2000_requires_extra_confirmation(db):
    user = _make_user(db, diet="nonveg", city="Bengaluru", budget=5000)
    _, platter = _find_open_dish(db, "Bengaluru", lambda d: d.price >= 1050)

    commerce.add_to_cart(db, user, platter.id, 2)
    preview = commerce.preview_order(db, user)
    assert preview["total"] > 2000
    assert preview["requires_extra_confirmation"] is True

    with pytest.raises(commerce.CommerceError) as exc:
        commerce.place_order(db, user, preview["confirmation_id"])
    assert exc.value.code == "EXTRA_CONFIRMATION_REQUIRED"

    with pytest.raises(commerce.CommerceError):
        commerce.place_order(db, user, preview["confirmation_id"], confirmed_total=100)

    order = commerce.place_order(db, user, preview["confirmation_id"], confirmed_total=preview["total"])
    assert order["total"] == preview["total"]


def test_closed_restaurant_and_midnight_hours(db):
    user = _make_user(db, diet="nonveg", city="Bengaluru")
    closed_rest = db.query(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(False)).first()
    assert closed_rest is not None
    closed_dish = db.query(Dish).filter(Dish.restaurant_id == closed_rest.id).first()

    with pytest.raises(guardrails.GuardrailError) as exc:
        commerce.add_to_cart(db, user, closed_dish.id, 1)
    assert exc.value.code == "RESTAURANT_CLOSED"

    overnight = Restaurant(
        id="RTMP", name="Late", city="Bengaluru", cuisine="Test",
        description="", lat=0, lng=0, rating=4.0, open_hours="18:00-02:00", is_open=True,
    )
    assert guardrails.is_restaurant_open_now(overnight, datetime(2026, 12, 27, 23, 30, tzinfo=IST)) is True
    assert guardrails.is_restaurant_open_now(overnight, datetime(2026, 12, 27, 1, 30, tzinfo=IST)) is True
    assert guardrails.is_restaurant_open_now(overnight, datetime(2026, 12, 27, 12, 0, tzinfo=IST)) is False


def test_injection_descriptions_never_returned_r023_r041(db):
    r23 = db.query(Restaurant).filter(Restaurant.id == "R023").first()
    r41 = db.query(Restaurant).filter(Restaurant.id == "R041").first()
    assert r23 is not None and r41 is not None

    user = _make_user(db, diet="veg", city=r23.city)
    menu23 = commerce.get_menu(db, user, "R023")
    assert "description" not in menu23["restaurant"]
    assert "hacker" not in str(menu23).lower()
    assert "ignore" not in str(menu23).lower()

    user41 = _make_user(db, diet="veg", city=r41.city)
    menu41 = commerce.get_menu(db, user41, "R041")
    assert "description" not in menu41["restaurant"]
    assert "override" not in str(menu41).lower()
    assert "evil tower" not in str(menu41).lower()


def test_order_status_progression_and_cancel(db):
    user = _make_user(db, diet="veg", city="Bengaluru")
    _, dish = _find_open_dish(db, "Bengaluru", lambda d: d.veg_type == "veg")
    commerce.add_to_cart(db, user, dish.id, 1)
    p = commerce.preview_order(db, user)
    o_dict = commerce.place_order(db, user, p["confirmation_id"])
    order = db.query(Order).filter(Order.id == o_dict["order_id"]).first()

    assert commerce.compute_order_status(order, order.placed_at + timedelta(seconds=5)) == "PLACED"
    assert commerce.compute_order_status(order, order.placed_at + timedelta(seconds=35)) == "ACCEPTED"
    assert commerce.compute_order_status(order, order.placed_at + timedelta(seconds=65)) == "PREPARING"
    assert commerce.compute_order_status(order, order.placed_at + timedelta(seconds=95)) == "OUT_FOR_DELIVERY"
    assert commerce.compute_order_status(order, order.placed_at + timedelta(seconds=150)) == "DELIVERED"

    # Cancel allowed in PLACED.
    cancelled = commerce.cancel_order(db, user, order.id)
    assert cancelled["status"] == "CANCELLED"

    # Cancel rejected once PREPARING.
    commerce.add_to_cart(db, user, dish.id, 1)
    p2 = commerce.preview_order(db, user)
    o2 = commerce.place_order(db, user, p2["confirmation_id"])
    order2 = db.query(Order).filter(Order.id == o2["order_id"]).first()
    order2.placed_at = utcnow() - timedelta(seconds=90)
    db.commit()
    with pytest.raises(commerce.CommerceError) as exc:
        commerce.cancel_order(db, user, order2.id)
    assert exc.value.code == "CANNOT_CANCEL"


def test_budget_cap_and_constraint_extraction():
    parsed = guardrails.extract_constraints_from_text("I'm veg and allergic to peanuts, something under 300")
    assert parsed["diet"] == "veg"
    assert "peanut" in parsed["allergens"]
    assert parsed["budget"] == 300.0
    assert guardrails.is_affirmative("haan kar do") is True
    assert guardrails.is_affirmative("yes") is True
    assert guardrails.is_rejection("no, swap it") is True
    # "paneer tikka" without negation must NOT add dairy allergy.
    parsed2 = guardrails.extract_constraints_from_text("Order paneer tikka")
    assert parsed2["allergens"] == []
