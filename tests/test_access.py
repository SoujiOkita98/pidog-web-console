"""The password, and the checks that keep other web pages off the dog."""
import importlib
import os
import stat

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import access
from test_console import wait_for

PASSWORD = "correct-horse"


@pytest.fixture()
def locked(monkeypatch):
    monkeypatch.setenv("PIDOG_PASSWORD", PASSWORD)
    monkeypatch.setattr(access, "FAILED_LOGIN_S", 0.0)
    import server as srv
    srv = importlib.reload(srv)
    with TestClient(srv.app, follow_redirects=False) as client:
        yield srv, client


def log_in(client, password=PASSWORD, **kw):
    return client.post("/login", data={"password": password}, **kw)


def refused(client, **headers):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers=headers):
            pass
    return True


def test_nothing_works_without_the_password(locked):
    srv, client = locked
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    for path in ("/index.html", "/app.js", "/guide.html", "/video", "/docs", "/openapi.json",
                 "/vendor/../app.js", "/vendor/%2e%2e/app.js"):
        assert client.get(path).status_code in (401, 404), path
    assert refused(client) and not srv.clients
    assert client.get("/login").status_code == 200
    assert client.get("/healthz").json()["ok"]          # deploy.sh reads this one


def test_right_password_opens_everything(locked):
    _, client = locked
    r = log_in(client)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and PASSWORD not in cookie
    assert client.get("/").status_code == 200
    with client.websocket_connect("/ws") as ws:
        wait_for(ws, lambda m: m.get("role") == "driver")


def test_wrong_password_and_forged_cookie(locked):
    _, client = locked
    for wrong in ("", "nope", "密码", PASSWORD + "x"):
        r = log_in(client, wrong)
        assert r.status_code == 401 and "set-cookie" not in r.headers
    assert "Wrong password" in r.text
    client.cookies.set(access.COOKIE, "0" * 64)
    assert client.get("/app.js").status_code == 401 and refused(client)
    assert client.post("/login", content=b"x" * 9000).status_code == 413


def test_other_web_pages_are_refused_even_when_logged_in(locked):
    srv, client = locked
    log_in(client)
    for origin in ("http://evil.example", "null", "http://testserver:9999"):
        assert refused(client, origin=origin), origin
        assert log_in(client, headers={"origin": origin}).status_code == 403
    assert not srv.clients
    with client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
        wait_for(ws, lambda m: m.get("role") == "driver")


def test_foreign_domain_pointed_at_the_dog_is_refused(locked):
    _, client = locked
    log_in(client)
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    assert refused(client, host="evil.example", origin="http://evil.example")


@pytest.mark.parametrize("host, ok", [
    ("raspberrypi.local:8080", True), ("RaspberryPi.local", True), ("raspberrypi", True),
    ("localhost:8080", True), ("192.168.1.20:8080", True), ("[fe80::1]:8080", True),
    ("dog.example.com", True), ("evil.example", False), ("local.evil.example", False),
    ("192.168.1.20.evil.example", False), ("", False), ("[bad", False)])
def test_host_names(host, ok):
    assert access.local_host(host, {"dog.example.com"}) is ok


def test_password_is_made_once_and_kept_private(tmp_path):
    path = tmp_path / "conf" / "password"
    first = access.load_password({}, path)
    assert len(first) == 14 and access.load_password({}, path) == first
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert access.load_password({"PIDOG_PASSWORD": "mine"}, path) == "mine"
    assert access.load_password({"PIDOG_NO_PASSWORD": "1"}, path) is None
    assert access.load_password({"PIDOG_MOCK": "1"}, path) is None


def test_responses_carry_the_safety_headers(locked):
    _, client = locked
    for path in ("/login", "/healthz", "/app.js"):
        h = client.get(path).headers
        assert h["cache-control"] == "no-cache"
        assert h["content-security-policy"] == "frame-ancestors 'self'"


def test_camera_is_behind_the_password(locked, monkeypatch):
    srv, client = locked
    assert client.get("/video").status_code == 401
    log_in(client)
    assert client.get("/video").status_code == 503          # the mock has no camera
    pictures = iter([b"JPEG", None])
    monkeypatch.setattr(srv.camera, "frame", lambda: object())
    monkeypatch.setattr(srv.video, "jpeg", lambda frame: next(pictures))
    r = client.get("/video")
    assert r.headers["content-type"].startswith("multipart/x-mixed-replace")
    assert r.content.count(b"JPEG") == 1
