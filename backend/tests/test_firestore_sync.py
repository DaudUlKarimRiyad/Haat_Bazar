from sqlmodel import Session, select

from app import database, firebase
from app.database import engine
from app.listings.models import ProductListing
from app.models import Account, LoginSession, Order, OrderItem


class _FakeDocSnap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return dict(self._data)


class _FakeDocRef:
    def __init__(self, store, doc_id):
        self._store = store
        self.id = doc_id


class _FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return _FakeDocRef(self._store, doc_id)

    def stream(self, **kwargs):
        return [_FakeDocSnap(k, v) for k, v in self._store.items()]


class _FakeBatch:
    def __init__(self):
        self._ops = []

    def set(self, ref, data):
        self._ops.append(("set", ref, data))

    def delete(self, ref):
        self._ops.append(("delete", ref, None))

    def commit(self, **kwargs):
        for action, ref, data in self._ops:
            if action == "set":
                ref._store[ref.id] = dict(data)
            else:
                ref._store.pop(ref.id, None)


class _FakeFirestore:
    def __init__(self):
        self.collections_data = {}

    def collection(self, name):
        return _FakeCollection(self.collections_data.setdefault(name, {}))

    def batch(self):
        return _FakeBatch()


def test_clean_private_key_repairs_pem():
    raw = "-----BEGIN PRIVATE \n KEY-----\\nYWJj\\nZGVm\\n-----END PRIVATE\n KEY-----"
    cleaned = firebase.clean_private_key(raw)
    assert cleaned.startswith("-----BEGIN PRIVATE KEY-----\n")
    assert cleaned.endswith("\n-----END PRIVATE KEY-----\n")
    assert "YWJjZGVm" in cleaned


def test_migrate_and_hydrate_full_database(monkeypatch, account):
    fake_db = _FakeFirestore()
    monkeypatch.setattr(firebase, "FIRESTORE_SYNC_ENABLED", True)
    monkeypatch.setattr(firebase, "get_firestore_client", lambda: fake_db)

    grower, g_user, _ = account("SyncGrower", role="grower")
    pid = grower.post("/api/v1/listings", json={
        "commodity_name": "Sync Potato",
        "category": "Tubers",
        "farmer_name": "SyncGrower",
        "hub_name": "Bogura Central Hub",
        "total_yield_kg": 100.0,
        "available_qty_kg": 80.0,
        "farmer_unit_price": 30.0,
        "b2c_moq_kg": 2.0,
        "b2b_moq_kg": 20.0,
        "grade": "GRADE_A",
        "harvest_date": "2026-11-10",
        "is_active": True,
    }).json()["id"]

    with Session(engine) as db:
        counts = firebase.migrate_sql_to_firestore(db)

    assert counts["account"] == 1
    assert counts[firebase.FIRESTORE_COLLECTION] == 1
    assert pid in fake_db.collections_data[firebase.FIRESTORE_COLLECTION]

    # Clear SQL tables and hydrate back from fake Firestore
    with Session(engine) as db:
        for model, _ in reversed(firebase.SYNC_MODELS):
            for row in db.exec(select(model)).all():
                db.delete(row)
        db.commit()
        assert db.exec(select(Account)).first() is None
        restored = firebase.hydrate_sql_from_firestore(db)

    assert restored["account"] == 1
    assert restored[firebase.FIRESTORE_COLLECTION] == 1
    with Session(engine) as db:
        assert db.get(Account, g_user["id"]) is not None
        assert db.get(ProductListing, pid) is not None


def test_hydrate_skips_orphaned_records_and_deduplicates_accounts(monkeypatch, account):
    fake_db = _FakeFirestore()
    monkeypatch.setattr(firebase, "FIRESTORE_SYNC_ENABLED", True)
    monkeypatch.setattr(database, "FIRESTORE_SYNC_ENABLED", True)
    monkeypatch.setattr(firebase, "get_firestore_client", lambda: fake_db)

    grower, _, _ = account("SoloGrower", role="grower")
    admin, a_user, a_pwd = account("SoloAdmin", role="grower")
    with Session(engine) as db:
        db.get(Account, a_user["id"]).role = "admin"
        db.commit()
    a_login = admin.post("/api/v1/auth/login", json={"email": a_user["email"], "password": a_pwd}).json()
    admin.headers["Authorization"] = "Bearer " + a_login["access_token"]

    payload = {
        "commodity_name": "Fresh Tomato",
        "category": "Vegetables",
        "farmer_name": "SoloGrower",
        "hub_name": "Bogura Central Hub",
        "total_yield_kg": 100.0,
        "available_qty_kg": 80.0,
        "farmer_unit_price": 30.0,
        "b2c_moq_kg": 2.0,
        "b2b_moq_kg": 20.0,
        "grade": "GRADE_A",
        "harvest_date": "2026-11-10",
        "is_active": True,
    }
    pid = grower.post("/api/v1/listings", json=payload).json()["id"]
    pid2 = grower.post("/api/v1/listings", json={**payload, "commodity_name": "Admin Deleted Tomato"}).json()["id"]

    assert grower.delete(f"/api/v1/listings/{pid}").status_code == 204
    assert pid not in fake_db.collections_data[firebase.FIRESTORE_COLLECTION]
    assert admin.post("/api/v1/admin/records/delete", json={"ids": [pid2]}).status_code == 204
    assert pid2 not in fake_db.collections_data[firebase.FIRESTORE_COLLECTION]

    # Inject duplicate email accounts and an orphaned FK record into fake Firestore.
    fake_db.collections_data["account"]["demo-admin1"] = {
        "id": "demo-admin1",
        "email": "admin1@haat.example",
        "name": "Admin One",
        "password_hash": "hashed-admin",
        "role": "admin",
        "banned": False,
        "ban_reason": "",
        "created": 100,
    }
    fake_db.collections_data["account"]["dup-old"] = {
        "id": "dup-old",
        "email": "dup@example.test",
        "name": "Old Dup",
        "password_hash": "old-hash",
        "role": "consumer",
        "banned": False,
        "ban_reason": "",
        "created": 10,
    }
    fake_db.collections_data["account"]["dup-new"] = {
        "id": "dup-new",
        "email": "dup@example.test",
        "name": "New Dup",
        "password_hash": "new-hash",
        "role": "consumer",
        "banned": False,
        "ban_reason": "",
        "created": 20,
    }
    fake_db.collections_data.setdefault("orders", {})["ord-1"] = {
        "id": "ord-1",
        "receipt_number": "RCP-TEST-1",
        "consumer_id": "dup-old",
        "consumer_name": "Old Dup",
        "consumer_email": "dup@example.test",
        "order_tier": "B2C",
        "fulfillment_type": "pickup",
        "distance_km": 0.0,
        "notes": "",
        "subtotal": 100.0,
        "service_fee": 20.0,
        "delivery_fee": 0.0,
        "total_amount": 120.0,
        "status": "confirmed",
        "created_at": 30,
    }
    fake_db.collections_data.setdefault("order_items", {})["orphan-item"] = {
        "id": "orphan-item",
        "order_id": "missing-order",
        "listing_id": None,
        "farmer_id": None,
        "farmer_name": "Ghost",
        "commodity_name": "Ghost Item",
        "category": "Vegetables",
        "hub_name": "Bogura Central Hub",
        "quantity_kg": 2.0,
        "unit_price": 10.0,
        "moq_kg": 1.0,
        "line_total": 20.0,
    }

    with Session(engine) as db:
        db.info["skip_firestore_sync"] = True
        for model, _ in reversed(firebase.SYNC_MODELS):
            for row in db.exec(select(model)).all():
                db.delete(row)
        db.commit()
        db.info.pop("skip_firestore_sync", None)
        restored = firebase.hydrate_sql_from_firestore(db)

    assert restored["account"] == 4
    assert restored["orders"] == 1
    assert restored["order_items"] == 0
    with Session(engine) as db:
        assert db.get(Account, "demo-admin1") is not None
        assert db.get(Account, "dup-new") is not None
        assert db.get(Account, "dup-old") is None
        assert db.get(Order, "ord-1").consumer_id == "dup-new"
        assert db.get(OrderItem, "orphan-item") is None
