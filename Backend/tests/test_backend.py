"""Run from the Backend folder with:  python -m pytest"""
import base64
import json
import os
import sys
import tempfile

import pytest

os.environ["YAACC_DATA_DIR"] = tempfile.mkdtemp()
os.environ["YAACC_ADMIN_SECRET"] = "test-secret"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend  # noqa: E402

ADMIN = {"X-Admin-Secret": "test-secret"}


@pytest.fixture
def client():
    with backend.app.app_context():
        db = backend.get_db()
        db.execute("PRAGMA foreign_keys=OFF")
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            db.execute(f"DELETE FROM {table}")
        db.commit()
    return backend.app.test_client()


@pytest.fixture
def economy(monkeypatch):
    monkeypatch.setattr(backend, "UNLIMITED_MODE", "never")


class Player:
    def __init__(self, client, name):
        self.client, self.name = client, name
        res = client.post(f"/v2/account/authenticate/custom?username={name}", json={"id": f"device-{name}"})
        assert res.status_code == 200, res.json
        self.session = res.json
        self.headers = {"Authorization": f"Bearer {res.json['token']}"}
        self.id = backend.verify_jwt(res.json["token"])

    def call(self, method, path, **kw):
        return self.client.open(path, method=method, headers=self.headers, **kw)

    def rpc(self, name, payload=None):
        # The game sends RPC bodies as a JSON string containing JSON.
        res = self.call("POST", f"/v2/rpc/{name}", json=json.dumps(payload or {}))
        assert res.status_code == 200
        return json.loads(res.json["payload"])

    def wallet(self):
        return json.loads(self.call("GET", "/v2/account").json["wallet"])

    def friends(self):
        return {f["user"]["username"]: f["state"] for f in self.call("GET", "/v2/friend").json["friends"]}


def test_forged_and_refresh_tokens_are_rejected(client):
    p = Player(client, "Ann")
    head, body, sig = p.session["token"].split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    claims["uid"] = "someone-else"
    forged = f"{head}.{backend.b64url(claims)}.{sig}"
    for token in (forged, "junk", "a.b.é", p.session["refresh_token"]):
        assert backend.verify_jwt(token) is None
    assert client.get("/v2/account", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_session_refresh(client):
    p = Player(client, "Ann")
    res = client.post("/v2/account/session/refresh", json={"token": p.session["refresh_token"]},
                      headers={"Authorization": "Basic ZGVmYXVsdGtleTo="})
    assert backend.verify_jwt(res.json["token"]) == p.id
    assert client.post("/v2/account/session/refresh", json={"token": "bad"}).status_code == 401


def test_dev_endpoints_closed_without_secret(client):
    body = {"oculus_username": "x", "discord_id": "1"}
    assert client.post("/AddUserToDevMenu", json=body).status_code == 401
    assert client.post("/AddUserToDevMenu", json=body, headers={"X-Dev-Secret": ""}).status_code == 401
    assert client.get("/canIuseDevMenu").json == {"allowed": False}


def test_friend_request_accept_block(client):
    a, b = Player(client, "Ann"), Player(client, "Bob")
    a.call("POST", f"/v2/friend?ids={b.id}")
    assert (a.friends(), b.friends()) == ({"Bob": 1}, {"Ann": 2})
    b.call("POST", "/v2/friend?usernames=Ann")
    assert (a.friends(), b.friends()) == ({"Bob": 0}, {"Ann": 0})
    codes = [n["code"] for n in a.call("GET", "/v2/notification").json["notifications"]]
    assert -3 in codes
    b.call("POST", f"/v2/friend/block?ids={a.id}")
    assert (a.friends(), b.friends()) == ({}, {"Ann": 3})
    a.call("POST", f"/v2/friend?ids={b.id}")
    a.call("DELETE", f"/v2/friend?ids={b.id}")
    assert (a.friends(), b.friends()) == ({}, {"Ann": 3})


def test_user_lookup_hides_private_fields(client):
    a = Player(client, "Ann")
    user = a.call("GET", f"/v2/user?ids={a.id}").json["users"][0]
    assert user["online"] and not {"ip", "custom_id"} & set(user)


def test_notifications_cursor_and_delete(client):
    a = Player(client, "Ann")
    first = a.call("GET", "/v2/notification").json
    assert len(first["notifications"]) == 1
    again = a.call("GET", f"/v2/notification?cacheable_cursor={first['cacheable_cursor']}").json
    assert again["notifications"] == []
    a.call("DELETE", f"/v2/notification?ids={first['notifications'][0]['id']}")
    assert a.call("GET", "/v2/notification").json["notifications"] == []


def test_login_streak(client, economy):
    p = Player(client, "Ann")
    start = p.wallet()["hardCurrency"]
    assert start == backend.WEEKDAY_STARTING_HARD + 100
    Player(client, "Ann")
    assert p.wallet()["hardCurrency"] == start
    yesterday = (backend.datetime.now(backend.timezone.utc) - backend.timedelta(days=1)).strftime("%Y-%m-%d")
    for last_day, streak in ((yesterday, 2), ("2020-01-01", 1)):
        with backend.app.app_context():
            backend.get_db().execute("UPDATE login_streaks SET last_day = ?", (last_day,))
            backend.get_db().commit()
        Player(client, "Ann")
        with backend.app.app_context():
            row = backend.get_db().execute("SELECT streak, best FROM login_streaks").fetchone()
        assert tuple(row) == (streak, 2)


def test_negative_amounts_cannot_mint_currency(client, economy):
    p = Player(client, "Ann")
    before = p.wallet()
    p.rpc("store.buy", {"price": -9999, "currency": "hard"})
    p.rpc("store.buyAvatar", {"price": -9999})
    p.rpc("purchase.researchPoints", {"amount": -500})
    p.rpc("mining.sell", {"items": [{"value": -5}, {"value": "junk"}]})
    assert p.wallet() == before


def test_research_and_upgrades_cost_points(client, economy):
    p = Player(client, "Ann")
    assert p.rpc("research.skill", {"nodeId": "skill_auto_reload_crossbow"})["wallet"]["researchPoints"] == 5
    assert p.rpc("research.skill", {"nodeId": "skill_auto_reload_crossbow"})["wallet"]["researchPoints"] == 5
    assert p.rpc("purchase.upgrade", {"upgradeID": "bp_1"})["wallet"]["researchPoints"] == 4
    assert p.rpc("purchase.upgrade", {"upgradeID": "bp_10"})["errorCode"] == "InsufficientFunds"


@pytest.mark.parametrize("mode", ["always", "never"])
def test_daily_mission_can_be_collected(client, monkeypatch, mode):
    monkeypatch.setattr(backend, "UNLIMITED_MODE", mode)
    p = Player(client, "Ann")
    p.rpc("dailyMission.reportProgress", {"missionID": "daily_reward", "progress": "1", "completed": True})
    assert p.rpc("dailyMission.collect", {"missionID": "daily_reward"})["succeeded"]
    assert p.rpc("dailyMission.collect", {"missionID": "daily_reward"})["errorCode"] == "MissionAlreadyCollected"


def test_scavenger_hunt_completes(client, monkeypatch):
    monkeypatch.setitem(backend.SCAVENGER_HUNT_SIZES, "hunt", 2)
    p = Player(client, "Ann")
    done = [p.rpc("scavengerHunt.report", {"scavengerHuntID": "hunt", "scavengerHuntItemID": i})["completed"] for i in "ab"]
    assert done == [False, True]
    assert p.rpc("scavengerHunt.collect", {"scavengerHuntID": "hunt"})["succeeded"]


def test_private_room_permissions(client):
    owner, member, stranger = (Player(client, n) for n in ("Own", "Mem", "Str"))
    owner.rpc("privateRooms.purchase", {"roomCode": "R"})
    assert owner.rpc("privateRooms.addMember", {"roomCode": "R", "targetUserID": member.id})["succeeded"]
    for action in ("addMember", "removeMember", "kickUser", "banUser"):
        args = {"roomCode": "R", "targetUserID": owner.id}
        assert stranger.rpc(f"privateRooms.{action}", args)["errorCode"] == "NotOwner"
    owner.rpc("privateRooms.update", {"roomCode": "R", "settings": {"membersCanModerate": True}})
    assert member.rpc("privateRooms.banUser", {"roomCode": "R", "targetUserID": stranger.id})["bannedUsers"] == [stranger.id]
    assert not member.rpc("privateRooms.banUser", {"roomCode": "R", "targetUserID": owner.id})["succeeded"]


def test_storage_privacy(client):
    a, b = Player(client, "Ann"), Player(client, "Bob")
    assert b.call("GET", f"/v2/storage/user_inventory/{a.id}").json["objects"] == []
    assert len(b.call("GET", f"/v2/storage/user_avatar/{a.id}").json["objects"]) == 1
    assert len(a.call("GET", f"/v2/storage/user_inventory/{a.id}").json["objects"]) > 1


def test_admin_needs_secret(client, monkeypatch):
    assert client.get("/admin/players").status_code == 401
    assert client.get("/admin/players", headers={"X-Admin-Secret": "é"}).status_code == 401
    monkeypatch.setattr(backend, "ADMIN_SECRET", "")
    assert client.get("/admin/players", headers={"X-Admin-Secret": ""}).status_code == 401
    assert b"Admin is off" in client.get("/admin").data


def test_admin_ban_and_unban(client):
    p = Player(client, "Ann")
    ban = lambda **kw: client.post("/admin/ban", json={"player": "ann", **kw}, headers=ADMIN)
    assert ban(hours="1.5").status_code == 400
    assert ban(hours="2", reason="cheating").status_code == 200
    assert p.call("GET", "/v2/account").status_code == 403
    res = client.post("/v2/account/authenticate/custom?username=Ann", json={"id": "device-Ann"})
    assert res.status_code == 403 and "cheating" in res.json["message"]
    client.post("/admin/unban", json={"player": "Ann"}, headers=ADMIN)
    assert p.call("GET", "/v2/account").status_code == 200


def test_admin_gift_promo_announce(client, economy):
    p = Player(client, "Ann")
    before = p.wallet()["hardCurrency"]
    client.post("/admin/gift", json={"player": "Ann", "hard": "50", "soft": ""}, headers=ADMIN)
    assert p.wallet()["hardCurrency"] == before + 50
    assert client.post("/admin/promo", json={"code": "x", "avatarItems": "nope"}, headers=ADMIN).status_code == 400
    client.post("/admin/promo", json={"code": "seal", "hard": 25, "maxRedemptions": ""}, headers=ADMIN)
    assert p.rpc("promo.redeem", {"code": "SEAL"})["rewardHardCurrency"] == 25
    assert p.rpc("promo.redeem", {"code": "SEAL"})["errorCode"] == "AlreadyRedeemed"
    client.post("/admin/promo/disable", json={"code": "seal"}, headers=ADMIN)
    assert Player(client, "Bob").rpc("promo.redeem", {"code": "SEAL"})["errorCode"] == "PromoCodeNotFound"
    assert client.post("/admin/announce", json={"message": "hi"}, headers=ADMIN).json["sentTo"] == 2
    p.rpc("report.user", {"targetUserID": p.id, "reason": "test"})
    assert client.get("/admin/reports", headers=ADMIN).json["reports"][0]["target"] == "Ann"
    assert len(client.get("/admin/players?q=an", headers=ADMIN).json["players"]) == 1


def test_public_pages(client):
    Player(client, "%3Cb%3Eevil")
    page = client.get("/").data
    assert b"&lt;b&gt;evil" in page and b"<b>evil" not in page
    assert client.get("/api/status").json["playersOnline"] == 1
    for board in backend.LEADERBOARDS:
        assert len(client.get(f"/api/leaderboard/{board}").json["entries"]) == 1
    assert client.get("/api/leaderboard/nope").status_code == 404


def test_game_data(client):
    boot = json.loads(client.get("/v2/rpc/clientBootstrap", headers={"X-Forwarded-Proto": "https"}).json["payload"])
    assert boot["gameDataURL"] == "https://localhost/game-data-prod.zip"
    assert client.get("/game-data-prod.zip").status_code == 200
    assert len(json.loads(client.get("/v2/storage/econ_gameplay_items").json["payload"])) > 400
