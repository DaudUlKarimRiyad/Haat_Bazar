import csv
import io
import jwt
from sqlmodel import Session
from app.config import JWT_SECRET
from app.database import engine, sample_listings
from app.models import Account, now

AUTH = "/api/v1/auth"
LISTINGS = "/api/v1/listings"
ADMIN = "/api/v1/admin"

def payload():
    item = sample_listings()[0]
    return item.model_dump(exclude={"id","farmer_id","hub_id","created_at","updated_at"})

def promote(client, user, password):
    with Session(engine) as db:
        db.get(Account, user["id"]).role = "admin"
        db.commit()
    res = client.post(AUTH+"/login", json={"email": user["email"], "password": password})
    client.headers["Authorization"] = "Bearer "+res.json()["access_token"]

def test_tokens_sessions_and_password(client, account):
    http, user, pwd = account("Alice")
    assert client.get(LISTINGS).status_code == 401
    token = http.headers["Authorization"].split()[1]
    claims = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    assert 0 < claims["exp"] - claims["iat"] <= 900
    for invalid in ["invalid", jwt.encode(claims, "invalid-key"*4, algorithm="HS256"),
                    jwt.encode({**claims, "exp":now()-1}, JWT_SECRET, algorithm="HS256")]:
        assert client.get(LISTINGS, headers={"Authorization": "Bearer "+invalid}).status_code == 401
    original = http.cookies.get("haat_refresh")
    assert http.post(AUTH+"/refresh").status_code == 200
    client.cookies.set("haat_refresh", original)
    assert client.post(AUTH+"/refresh").status_code == 401
    assert http.put(AUTH+"/password", json={"current_password":"wrong","new_password":pwd+"!"}).status_code == 400
    assert http.patch(AUTH+"/profile", json={"name":"Updated name"}).json()["name"] == "Updated name"
    assert http.put(AUTH+"/password", json={"current_password":pwd,"new_password":pwd+"!"}).status_code == 204
    assert http.get(LISTINGS).status_code == 401
    assert http.post(AUTH+"/login",json={"email":user["email"],"password":pwd}).status_code == 401
    res = http.post(AUTH+"/login",json={"email":user["email"],"password":pwd+"!"})
    http.headers["Authorization"] = "Bearer "+res.json()["access_token"]
    assert http.get(AUTH+"/sessions").json()[0]["id"] == res.json()["session_id"]
    assert http.post(AUTH+"/logout").status_code == 204
    assert http.get(LISTINGS).status_code == 401
    assert http.post(AUTH+"/refresh").status_code == 401

def test_individual_grower_ownership(account):
    farmer1, _, _ = account("FarmerOne")
    farmer2, _, _ = account("FarmerTwo")
    pid = farmer1.post(LISTINGS, json=payload()).json()["id"]
    assert farmer2.get(LISTINGS).json()["total"] == 0
    assert farmer2.get(f"{LISTINGS}/{pid}").status_code == 404
    assert farmer2.patch(f"{LISTINGS}/{pid}", json={"available_qty_kg": 1}).status_code == 404
    assert farmer2.delete(f"{LISTINGS}/{pid}").status_code == 404
    updated = farmer1.patch(f"{LISTINGS}/{pid}", json={"commodity_name": "Updated Potato", "available_qty_kg": 1})
    assert updated.status_code == 200
    assert updated.json()["commodity_name"] == "Updated Potato"
    assert updated.json()["can_update"] is True
    assert updated.json()["can_delete"] is True
    assert farmer1.delete(f"{LISTINGS}/{pid}").status_code == 204
    assert farmer1.get(f"{LISTINGS}/{pid}").status_code == 404

def test_admin_actions_exports_security(account):
    admin, a, pwd = account("Admin")
    promote(admin,a,pwd)
    other, b, pwd = account("OtherAdmin")
    promote(other,b,pwd)
    grower, g, pwd = account("Grower")
    assert grower.get(ADMIN+"/users").status_code == 403
    assert grower.post(ADMIN+"/users/status",json={"ids":[g["id"]],"banned":True,"reason":"Self"}).status_code == 403
    assert admin.put(ADMIN+"/users/"+a["id"]+"/role",json={"role":"grower"}).status_code == 403
    ban = {"ids":[g["id"],b["id"]],"banned":True,"reason":"Review"}
    assert admin.post(ADMIN+"/users/status",json=ban).status_code == 403
    assert grower.get(LISTINGS).status_code == 200
    assert admin.post(ADMIN+"/users/status",json={**ban,"ids":[g["id"]]}).status_code == 204
    banned_get = grower.get(LISTINGS)
    assert banned_get.status_code == 403 and banned_get.headers.get("X-Haat-Banned") == "1"
    assert "Review" in banned_get.json()["detail"]
    banned_refresh = grower.post(AUTH+"/refresh")
    assert banned_refresh.status_code == 403 and banned_refresh.headers.get("X-Haat-Banned") == "1"
    assert grower.post(AUTH+"/login",json={"email":g["email"],"password":"wrong-password"}).status_code == 401
    banned_login = grower.post(AUTH+"/login",json={"email":g["email"],"password":pwd})
    assert banned_login.status_code == 403 and banned_login.headers.get("X-Haat-Banned") == "1"
    assert admin.get(ADMIN+"/security").json()["by_account"][0]["value"] == g["email"]
    assert admin.get(ADMIN+"/overview").json()["banned"] == 1
    assert admin.get(ADMIN+"/users?status=banned").json()["total"] == 1
    rows = list(csv.DictReader(io.StringIO(admin.get(ADMIN+"/users/export?status=banned").text)))
    assert len(rows) == 1 and rows[0]["id"] == g["id"] and "password_hash" not in rows[0]
    assert admin.get(ADMIN+"/activity?event=export").json()["total"] == 1
    detail = admin.get(ADMIN+"/users/"+g["id"]+"/detail").json()
    assert detail["sessions"][0]["revoked"] and "digest" not in detail["sessions"][0]
    assert admin.post(ADMIN+"/users/status",json={**ban,"ids":[g["id"]],"banned":False}).status_code == 204

def test_admin_moderation_validation_and_lockout(account):
    owner, _, _ = account("Owner")
    other, user, _ = account("OtherFarmer")
    admin, a, pwd = account("Admin")
    promote(admin,a,pwd)
    pid = owner.post(LISTINGS,json=payload()).json()["id"]
    assert admin.post(ADMIN+"/records/delete",json={"ids":[pid,"absent"]}).status_code == 404
    assert owner.get(LISTINGS+"/"+pid).status_code == 200
    assert admin.post(ADMIN+"/records/delete",json={"ids":[pid]}).status_code == 204
    assert owner.get(LISTINGS+"/"+pid).status_code == 404
    assert admin.get(ADMIN+"/activity?event=delete").json()["total"] == 1
    assert owner.post(LISTINGS,json={**payload(),"harvest_date":"2026-02-31"}).status_code == 422
    for _ in range(10):
        assert other.post(AUTH+"/login",json={"email":user["email"],"password":"incorrect"}).status_code == 401
    assert other.post(AUTH+"/login",json={"email":user["email"],"password":"incorrect"}).status_code == 429
