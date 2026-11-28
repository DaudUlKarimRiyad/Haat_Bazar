from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from typing import Any, Iterable

from sqlmodel import Session, select

from app.config import (
    FIREBASE_CREDENTIALS_PATH,
    FIREBASE_JSON_CONTENT,
    FIRESTORE_COLLECTION,
    FIRESTORE_SYNC_ENABLED,
)
from app.listings.models import ProductListing
from app.models import (
    Account,
    Activity,
    LoginSession,
    Order,
    OrderItem,
    SalesMemo,
)

logger = logging.getLogger("haat_bazar.firebase")

_firestore_client = None
_firebase_init_error = None
_sync_lock = threading.Lock()
_last_sync_at = 0.0

# Ordered by foreign-key dependencies for clean restore/hydration.
SYNC_MODELS = [
    (Account, "account"),
    (LoginSession, "loginsession"),
    (Activity, "activity"),
    (ProductListing, FIRESTORE_COLLECTION),
    (Order, "orders"),
    (OrderItem, "order_items"),
    (SalesMemo, "sales_memos"),
]
MODEL_TO_COLLECTION = {model: name for model, name in SYNC_MODELS}


def get_firebase_status() -> dict[str, Any]:
    return {
        "enabled": FIRESTORE_SYNC_ENABLED,
        "active": _firestore_client is not None,
        "error": _firebase_init_error,
        "has_credentials": bool(FIREBASE_CREDENTIALS_PATH or FIREBASE_JSON_CONTENT),
        "source": "JSON env" if FIREBASE_JSON_CONTENT else ("File path" if FIREBASE_CREDENTIALS_PATH else "None"),
    }


def clean_private_key(pk: str) -> str:
    """Repair PEM private keys distorted by env-var escaping or clipboard wrapping."""
    if not isinstance(pk, str):
        return pk
    pk = pk.replace("\\n", "\n")
    pk = re.sub(r"-----BEGIN[\s\r\n]+PRIVATE[\s\r\n]+KEY-----", "-----BEGIN PRIVATE KEY-----", pk)
    pk = re.sub(r"-----END[\s\r\n]+PRIVATE[\s\r\n]+KEY-----", "-----END PRIVATE KEY-----", pk)
    match = re.search(r"-----BEGIN PRIVATE KEY-----(.*?)-----END PRIVATE KEY-----", pk, re.DOTALL)
    if match:
        body_clean = "".join(match.group(1).split())
        lines = [body_clean[i : i + 64] for i in range(0, len(body_clean), 64)]
        pk = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"
    return pk


def get_firestore_client():
    global _firestore_client, _firebase_init_error
    if not FIRESTORE_SYNC_ENABLED:
        return None
    if _firestore_client is not None:
        return _firestore_client

    try:
        import firebase_admin
        from firebase_admin import credentials, firestore

        cred = None
        if FIREBASE_JSON_CONTENT:
            try:
                content = FIREBASE_JSON_CONTENT.strip()
                if (content.startswith("'") and content.endswith("'")) or (
                    content.startswith('"') and content.endswith('"')
                ):
                    content = content[1:-1]
                if not content.startswith("{"):
                    try:
                        content = base64.b64decode(content).decode("utf-8")
                    except Exception:
                        pass
                try:
                    cred_dict = json.loads(content, strict=False)
                except Exception:
                    sanitized = re.sub(r"(?<!\\)\r?\n", r"\\n", content)
                    cred_dict = json.loads(sanitized, strict=False)
                if "private_key" in cred_dict:
                    cred_dict["private_key"] = clean_private_key(cred_dict["private_key"])
                cred = credentials.Certificate(cred_dict)
            except Exception as exc:
                _firebase_init_error = f"Failed to parse FIREBASE_CREDENTIALS_JSON: {exc}"
                logger.warning(_firebase_init_error)

        if not cred and FIREBASE_CREDENTIALS_PATH:
            try:
                cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            except Exception as exc:
                _firebase_init_error = f"Failed to load credentials file: {exc}"
                logger.warning(_firebase_init_error)

        if not cred:
            if not _firebase_init_error:
                _firebase_init_error = "No Firebase credentials configured."
            return None

        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred)
        _firestore_client = firestore.client()
        _firebase_init_error = None
        return _firestore_client
    except Exception as exc:
        _firebase_init_error = f"Firebase Firestore connection failed: {exc}"
        logger.warning(_firebase_init_error)
        return None


def doc_id_for(instance: Any) -> str:
    return str(instance.id)


def collection_for(instance: Any) -> str | None:
    return MODEL_TO_COLLECTION.get(type(instance))


def serialize_instance(instance: Any) -> dict[str, Any]:
    return instance.model_dump()


def _retry_kwargs() -> dict[str, Any]:
    try:
        from google.api_core.retry import Retry
        return {"retry": Retry(deadline=8.0), "timeout": 8.0}
    except Exception:
        return {}


def sync_operations(ops: Iterable[tuple[str, str, str, dict[str, Any] | None]]) -> int:
    ops_list = list(ops)
    if not ops_list or not FIRESTORE_SYNC_ENABLED:
        return 0
    client = get_firestore_client()
    if client is None:
        return 0
    try:
        written = 0
        for i in range(0, len(ops_list), 400):
            batch = client.batch()
            for action, collection, doc_id, data in ops_list[i : i + 400]:
                ref = client.collection(collection).document(doc_id)
                if action == "delete":
                    batch.delete(ref)
                else:
                    batch.set(ref, data or {})
                written += 1
            try:
                batch.commit(timeout=8.0)
            except TypeError:
                batch.commit()
        return written
    except Exception as exc:
        logger.warning("Firestore live sync skipped due to error: %s", exc)
        return 0


def migrate_sql_to_firestore(session: Session) -> dict[str, int]:
    """Copy all rows from every SQL table into its corresponding Firestore collection."""
    client = get_firestore_client()
    if client is None:
        raise RuntimeError(_firebase_init_error or "Firestore client unavailable.")

    ops: list[tuple[str, str, str, dict[str, Any]]] = []
    counts: dict[str, int] = {}
    for model, collection in SYNC_MODELS:
        rows = session.exec(select(model)).all()
        counts[collection] = len(rows)
        for row in rows:
            ops.append(("set", collection, doc_id_for(row), serialize_instance(row)))

    for i in range(0, len(ops), 400):
        batch = client.batch()
        for _, collection, doc_id, data in ops[i : i + 400]:
            batch.set(client.collection(collection).document(doc_id), data)
        batch.commit()

    return counts


_ACCOUNT_FK_FIELDS: dict[type, tuple[str, ...]] = {
    LoginSession: ("user_id",),
    ProductListing: ("farmer_id",),
    Order: ("consumer_id",),
    OrderItem: ("farmer_id",),
    SalesMemo: ("farmer_id", "created_by"),
}


def _account_priority(data: dict[str, Any]) -> tuple[int, int, str]:
    uid = str(data.get("id") or "")
    return (1 if uid.startswith("demo-") else 0, int(data.get("created") or 0), uid)


def _prepare_account_docs(docs: list[Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Deduplicate Firestore accounts by email, preferring demo accounts and newest signups."""
    by_email: dict[str, dict[str, Any]] = {}
    all_valid: list[dict[str, Any]] = []
    for doc in docs:
        data = doc.to_dict() or {}
        if "id" not in data:
            data["id"] = doc.id
        email = str(data.get("email") or "").strip().lower()
        if not email:
            continue
        data["email"] = email
        if data.get("role") == "user":
            data["role"] = "grower"
        all_valid.append(data)
        current = by_email.get(email)
        if current is None or _account_priority(data) > _account_priority(current):
            by_email[email] = data

    remap: dict[str, str] = {}
    for data in all_valid:
        canonical = by_email[data["email"]]
        if data["id"] != canonical["id"]:
            remap[data["id"]] = canonical["id"]
    return list(by_email.values()), remap


def _merge_firestore_collections(session: Session, delete_missing: bool = False) -> dict[str, int]:
    """Merge Firestore collections into SQL, isolating invalid or conflicting rows."""
    client = get_firestore_client()
    if client is None:
        return {}

    restored: dict[str, int] = {}
    account_remap: dict[str, str] = {}
    seen_ids: dict[str, set[str]] = {}
    try:
        session.info["skip_firestore_sync"] = True
        rk = _retry_kwargs()
        with session.no_autoflush:
            for model, collection in SYNC_MODELS:
                try:
                    docs = list(client.collection(collection).stream(**rk))
                except TypeError:
                    docs = list(client.collection(collection).stream())
                except Exception as exc:
                    logger.warning("Failed to stream Firestore collection %s: %s", collection, exc)
                    continue

                if model is Account:
                    records, account_remap = _prepare_account_docs(docs)
                else:
                    records = []
                    fk_fields = _ACCOUNT_FK_FIELDS.get(model, ())
                    for doc in docs:
                        data = doc.to_dict() or {}
                        if "id" not in data:
                            data["id"] = doc.id
                        if model is ProductListing and "farmer_id" not in data:
                            data["farmer_id"] = None
                        for field in fk_fields:
                            val = data.get(field)
                            if isinstance(val, str) and val in account_remap:
                                data[field] = account_remap[val]
                        records.append(data)

                count = 0
                collection_ids: set[str] = set()
                for data in records:
                    try:
                        row = model.model_validate(data)
                    except Exception:
                        continue
                    try:
                        with session.begin_nested():
                            session.merge(row)
                            session.flush()
                        collection_ids.add(str(row.id))
                        count += 1
                    except Exception as exc:
                        logger.warning("Skipping conflicting Firestore doc in %s: %s", collection, exc)
                seen_ids[collection] = collection_ids
                restored[collection] = count

            if delete_missing:
                for model, collection in reversed(SYNC_MODELS):
                    if model is Account or collection not in seen_ids:
                        continue
                    keep = seen_ids[collection]
                    for existing in session.exec(select(model)).all():
                        if str(existing.id) not in keep:
                            try:
                                with session.begin_nested():
                                    session.delete(existing)
                                    session.flush()
                            except Exception as exc:
                                logger.warning("Skipping delete reconcile in %s: %s", collection, exc)
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.warning("Firestore sync failed: %s", exc)
        return {}
    finally:
        session.info.pop("skip_firestore_sync", None)
    return restored


def hydrate_sql_from_firestore(session: Session) -> dict[str, int]:
    """Populate an empty SQL database from Firestore collections on startup."""
    global _last_sync_at
    if not FIRESTORE_SYNC_ENABLED:
        return {}
    if session.exec(select(Account.id).limit(1)).first() is not None:
        return {}
    restored = _merge_firestore_collections(session, delete_missing=False)
    if restored:
        _last_sync_at = time.monotonic()
    return restored


def sync_sql_from_firestore_if_stale(engine: Any, max_age_seconds: float = 3.0) -> bool:
    """Periodically sync ephemeral SQLite state from Firestore across serverless instances."""
    global _last_sync_at
    if not FIRESTORE_SYNC_ENABLED:
        return False
    if time.monotonic() - _last_sync_at < max_age_seconds:
        return False
    with _sync_lock:
        if time.monotonic() - _last_sync_at < max_age_seconds:
            return False
        with Session(engine) as sync_db:
            restored = _merge_firestore_collections(sync_db, delete_missing=True)
        _last_sync_at = time.monotonic()
        return bool(restored)


def _merge_auth_docs(session: Session, account_data: dict[str, Any] | None, session_data: dict[str, Any] | None) -> bool:
    """Merge a single Account and LoginSession fetched from Firestore into the active SQL session."""
    if not session_data:
        return False
    try:
        session.info["skip_firestore_sync"] = True
        with session.no_autoflush:
            if account_data:
                if account_data.get("email"):
                    account_data["email"] = str(account_data["email"]).strip().lower()
                if account_data.get("role") == "user":
                    account_data["role"] = "grower"
                account_row = Account.model_validate(account_data)
                with session.begin_nested():
                    session.merge(account_row)
                    session.flush()
            session_row = LoginSession.model_validate(session_data)
            with session.begin_nested():
                session.merge(session_row)
                session.flush()
        session.commit()
        return True
    except Exception as exc:
        session.rollback()
        logger.warning("Firestore auth doc sync failed: %s", exc)
        return False
    finally:
        session.info.pop("skip_firestore_sync", None)


def sync_session_and_account(session: Session, session_id: str, user_id: str | None = None) -> bool:
    """Fetch a single LoginSession and its Account directly from Firestore."""
    if not FIRESTORE_SYNC_ENABLED or not session_id:
        return False
    client = get_firestore_client()
    if client is None:
        return False
    try:
        sess_snap = client.collection("loginsession").document(session_id).get()
        if not getattr(sess_snap, "exists", False):
            return False
        sess_data = sess_snap.to_dict() or {}
        if "id" not in sess_data:
            sess_data["id"] = sess_snap.id
        uid = user_id or str(sess_data.get("user_id") or "")
        account_data = None
        if uid:
            acc_snap = client.collection("account").document(uid).get()
            if getattr(acc_snap, "exists", False):
                account_data = acc_snap.to_dict() or {}
                if "id" not in account_data:
                    account_data["id"] = acc_snap.id
        return _merge_auth_docs(session, account_data, sess_data)
    except Exception as exc:
        logger.warning("Firestore session lookup failed: %s", exc)
        return False


def sync_session_by_digest(session: Session, token_digest: str) -> bool:
    """Fetch a LoginSession matching a refresh token digest and its Account from Firestore."""
    if not FIRESTORE_SYNC_ENABLED or not token_digest:
        return False
    client = get_firestore_client()
    if client is None:
        return False
    try:
        col = client.collection("loginsession")
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter
            docs = list(col.where(filter=FieldFilter("digest", "==", token_digest)).limit(1).stream())
        except Exception:
            docs = list(col.where("digest", "==", token_digest).limit(1).stream())
        if not docs:
            return False
        sess_snap = docs[0]
        sess_data = sess_snap.to_dict() or {}
        if "id" not in sess_data:
            sess_data["id"] = sess_snap.id
        uid = str(sess_data.get("user_id") or "")
        account_data = None
        if uid:
            acc_snap = client.collection("account").document(uid).get()
            if getattr(acc_snap, "exists", False):
                account_data = acc_snap.to_dict() or {}
                if "id" not in account_data:
                    account_data["id"] = acc_snap.id
        return _merge_auth_docs(session, account_data, sess_data)
    except Exception as exc:
        logger.warning("Firestore refresh session lookup failed: %s", exc)
        return False
