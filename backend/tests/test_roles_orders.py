import csv
import io
import secrets
from datetime import datetime, timezone

from sqlmodel import Session
from app.database import engine, sample_listings
from app.models import Account

AUTH = "/api/v1/auth"
LISTINGS = "/api/v1/listings"
ORDERS = "/api/v1/orders"
MEMOS = "/api/v1/memos"
ADMIN = "/api/v1/admin"


def listing_payload(**overrides):
    item = sample_listings()[0]
    data = item.model_dump(exclude={"id", "farmer_id", "hub_id", "created_at", "updated_at"})
    data.update(overrides)
    return data


def promote_admin(client, user, password):
    with Session(engine) as db:
        db.get(Account, user["id"]).role = "admin"
        db.commit()
    res = client.post(AUTH + "/login", json={"email": user["email"], "password": password})
    client.headers["Authorization"] = "Bearer " + res.json()["access_token"]


def test_signup_roles_and_rbac_boundaries(client, account):
    # Public signup defaults to consumer and rejects admin
    pwd = secrets.token_urlsafe(16)
    res = client.post(AUTH + "/signup", json={"name": "DefaultBuyer", "email": "buyer0@example.test", "password": pwd})
    assert res.status_code == 201
    assert res.json()["user"]["role"] == "consumer"

    admin_attempt = client.post(
        AUTH + "/signup",
        json={"name": "Hack", "email": "hack@example.test", "password": pwd, "role": "admin"},
    )
    assert admin_attempt.status_code == 422

    grower, _, _ = account("GrowerOne", role="grower")
    consumer, _, _ = account("ConsumerOne", role="consumer")

    created = grower.post(LISTINGS, json=listing_payload(is_active=True)).json()
    inactive = grower.post(LISTINGS, json=listing_payload(commodity_name="Hidden Product", is_active=False)).json()

    # Consumer cannot mutate listings, access grower memos, or admin endpoints
    assert consumer.post(LISTINGS, json=listing_payload()).status_code == 403
    assert consumer.patch(f"{LISTINGS}/{created['id']}", json={"farmer_unit_price": 10}).status_code == 403
    assert consumer.delete(f"{LISTINGS}/{created['id']}").status_code == 403
    assert consumer.get(MEMOS).status_code == 403
    assert consumer.get(ADMIN + "/transactions").status_code == 403

    # Consumer sees active marketplace listings, not inactive ones
    listed = consumer.get(LISTINGS).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == created["id"]
    assert listed["items"][0]["can_update"] is False
    assert listed["items"][0]["can_delete"] is False
    assert consumer.get(f"{LISTINGS}/{inactive['id']}").status_code == 404


def test_consumer_checkout_moq_receipts_and_admin_memos(account):
    grower1, g1, _ = account("GrowerAlpha", role="grower")
    grower2, g2, _ = account("GrowerBeta", role="grower")
    consumer1, c1, _ = account("ConsumerAlpha", role="consumer")
    consumer2, _, _ = account("ConsumerBeta", role="consumer")
    admin, admin_user, admin_pwd = account("AdminBoss", role="grower")
    promote_admin(admin, admin_user, admin_pwd)

    # Note: promote_admin needs user dict; let's verify role change via admin
    p1 = grower1.post(LISTINGS, json=listing_payload(
        commodity_name="Fresh Tomato",
        category="Vegetables",
        available_qty_kg=50.0,
        total_yield_kg=50.0,
        farmer_unit_price=40.0,
        b2c_moq_kg=5.0,
        b2b_moq_kg=25.0,
    )).json()

    # Grower cannot checkout as consumer
    assert grower2.post(ORDERS, json={"items": [{"listing_id": p1["id"], "quantity_kg": 5.0}]}).status_code == 403

    # Below grower MOQ is rejected
    low_qty = consumer1.post(ORDERS, json={
        "items": [{"listing_id": p1["id"], "quantity_kg": 3.0}],
        "order_tier": "B2C",
        "fulfillment_type": "pickup",
    })
    assert low_qty.status_code == 422
    assert "minimum" in low_qty.json()["detail"].lower()

    # Exceeding available stock is rejected
    over_stock = consumer1.post(ORDERS, json={
        "items": [{"listing_id": p1["id"], "quantity_kg": 60.0}],
        "order_tier": "B2C",
        "fulfillment_type": "pickup",
    })
    assert over_stock.status_code == 409

    # Valid checkout succeeds and deducts stock
    checkout = consumer1.post(ORDERS, json={
        "items": [{"listing_id": p1["id"], "quantity_kg": 10.0}],
        "order_tier": "B2C",
        "fulfillment_type": "pickup",
        "notes": "Morning pickup",
    })
    assert checkout.status_code == 201, checkout.text
    order = checkout.json()
    assert order["consumer_id"] == c1["id"]
    assert order["subtotal"] == 400.0
    assert order["service_fee"] == 20.0
    assert order["delivery_fee"] == 0.0
    assert order["total_amount"] == 420.0
    assert order["items"][0]["quantity_kg"] == 10.0

    # Available stock updated from 50 -> 40
    updated_product = grower1.get(f"{LISTINGS}/{p1['id']}").json()
    assert updated_product["available_qty_kg"] == 40.0

    # Consumer history & receipt isolation
    assert len(consumer1.get(ORDERS).json()) == 1
    assert consumer1.get(f"{ORDERS}/{order['id']}").status_code == 200
    assert consumer2.get(f"{ORDERS}/{order['id']}").status_code == 404
    assert len(consumer2.get(ORDERS).json()) == 0

    # Grower sees their sales
    sales = grower1.get(ORDERS + "/sales/grower").json()
    assert sales["total_orders"] == 1
    assert sales["total_qty_kg"] == 10.0
    assert sales["total_revenue"] == 400.0
    assert grower2.get(ORDERS + "/sales/grower").json()["total_orders"] == 0

    # Admin monitors transactions, exports CSV, and monitors activity
    tx_page = admin.get(ADMIN + "/transactions?search=Tomato").json()
    assert tx_page["total"] == 1
    assert tx_page["items"][0]["receipt_number"] == order["receipt_number"]
    assert admin.get(f"{ORDERS}/{order['id']}").status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(admin.get(ADMIN + "/transactions/export").text)))
    assert len(csv_rows) == 1 and csv_rows[0]["receipt_number"] == order["receipt_number"]
    assert admin.get(ADMIN + "/activity?event=checkout").json()["total"] == 1

    # Admin previews and creates daily and monthly memos for grower1
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    month = today[:7]
    preview = admin.get(f"{ADMIN}/memos/preview?farmer_id={g1['id']}&period_type=daily&period_key={today}").json()
    assert preview["total_orders"] == 1
    assert preview["total_qty_kg"] == 10.0
    assert preview["gross_sales"] == 400.0

    daily_memo = admin.post(ADMIN + "/memos", json={
        "farmer_id": g1["id"],
        "period_type": "daily",
        "period_key": today,
        "notes": "Daily settlement",
    })
    assert daily_memo.status_code == 201, daily_memo.text
    memo_id = daily_memo.json()["id"]

    monthly_memo = admin.post(ADMIN + "/memos", json={
        "farmer_id": g1["id"],
        "period_type": "monthly",
        "period_key": month,
        "notes": "Monthly summary",
    })
    assert monthly_memo.status_code == 201

    # Grower1 sees their memos; Grower2 does not
    assert len(grower1.get(MEMOS).json()) == 2
    assert grower1.get(f"{MEMOS}/{memo_id}").status_code == 200
    assert len(grower2.get(MEMOS).json()) == 0
    assert grower2.get(f"{MEMOS}/{memo_id}").status_code == 404

    # Admin can change user role across all 3 roles and delete a memo
    assert admin.put(f"{ADMIN}/users/{g2['id']}/role", json={"role": "consumer"}).status_code == 204
    assert admin.delete(f"{ADMIN}/memos/{memo_id}").status_code == 204
    assert len(grower1.get(MEMOS).json()) == 1


def test_banning_farmer_and_customer_with_rbac_denials(account):
    farmer, f_user, f_pwd = account("FarmerBan", role="grower")
    customer, c_user, c_pwd = account("CustomerBan", role="consumer")
    active_customer, _, _ = account("ActiveCustomer", role="consumer")
    admin, a_user, a_pwd = account("BanAdmin", role="grower")
    promote_admin(admin, a_user, a_pwd)

    product = farmer.post(LISTINGS, json=listing_payload(
        commodity_name="Ban Test Mango",
        category="Fruits",
        available_qty_kg=40.0,
        total_yield_kg=40.0,
        farmer_unit_price=60.0,
        b2c_moq_kg=2.0,
        b2b_moq_kg=20.0,
    )).json()

    # Non-admins and admin self-ban attempts are denied by RBAC (403)
    assert customer.post(ADMIN + "/users/status", json={"ids": [f_user["id"]], "banned": True, "reason": "Nope"}).status_code == 403
    assert farmer.post(ADMIN + "/users/status", json={"ids": [c_user["id"]], "banned": True, "reason": "Nope"}).status_code == 403
    assert admin.post(ADMIN + "/users/status", json={"ids": [a_user["id"]], "banned": True, "reason": "Self"}).status_code == 403

    # Admin bans both farmer and customer
    res = admin.post(ADMIN + "/users/status", json={
        "ids": [f_user["id"], c_user["id"]],
        "banned": True,
        "reason": "Policy violation",
    })
    assert res.status_code == 204

    # Banned customer is denied with 403 across actions and login
    checkout_denied = customer.post(ORDERS, json={"items": [{"listing_id": product["id"], "quantity_kg": 5.0}]})
    assert checkout_denied.status_code == 403 and checkout_denied.headers.get("X-Haat-Banned") == "1"
    assert customer.get(ORDERS).status_code == 403
    assert customer.post(AUTH + "/login", json={"email": c_user["email"], "password": c_pwd}).status_code == 403

    # Banned farmer is denied with 403 across product CRUD, sales, memos, and login
    assert farmer.post(LISTINGS, json=listing_payload()).status_code == 403
    assert farmer.patch(f"{LISTINGS}/{product['id']}", json={"farmer_unit_price": 70.0}).status_code == 403
    assert farmer.delete(f"{LISTINGS}/{product['id']}").status_code == 403
    assert farmer.get(ORDERS + "/sales/grower").status_code == 403
    assert farmer.get(MEMOS).status_code == 403
    farmer_login_denied = farmer.post(AUTH + "/login", json={"email": f_user["email"], "password": f_pwd})
    assert farmer_login_denied.status_code == 403 and "Policy violation" in farmer_login_denied.json()["detail"]

    # Banned farmer's existing active product remains purchasable unless admin deletes it
    active_buy = active_customer.post(ORDERS, json={
        "items": [{"listing_id": product["id"], "quantity_kg": 5.0}],
        "order_tier": "B2C",
        "fulfillment_type": "pickup",
    })
    assert active_buy.status_code == 201

    # Unban both accounts and verify restored role access + cross-role RBAC denials
    assert admin.post(ADMIN + "/users/status", json={
        "ids": [f_user["id"], c_user["id"]],
        "banned": False,
        "reason": "Cleared",
    }).status_code == 204

    f_login = farmer.post(AUTH + "/login", json={"email": f_user["email"], "password": f_pwd})
    assert f_login.status_code == 200
    farmer.headers["Authorization"] = "Bearer " + f_login.json()["access_token"]
    assert farmer.patch(f"{LISTINGS}/{product['id']}", json={"farmer_unit_price": 65.0}).status_code == 200
    assert farmer.post(ORDERS, json={"items": [{"listing_id": product["id"], "quantity_kg": 5.0}]}).status_code == 403
    assert farmer.get(ADMIN + "/users").status_code == 403

    c_login = customer.post(AUTH + "/login", json={"email": c_user["email"], "password": c_pwd})
    assert c_login.status_code == 200
    customer.headers["Authorization"] = "Bearer " + c_login.json()["access_token"]
    assert customer.post(ORDERS, json={"items": [{"listing_id": product["id"], "quantity_kg": 5.0}]}).status_code == 201
    assert customer.post(LISTINGS, json=listing_payload()).status_code == 403
