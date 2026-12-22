"""Who may reach the console.

The page moves a real robot and shows its camera, so every address needs the
password (kept in a cookie after one login). Two more checks stop another web
page, open in the same browser, from driving the dog behind your back:

- Host: only local names and plain IP addresses are answered, so a foreign
  domain pointed at the dog's address gets nothing.
- Origin: a control link or login must come from this console's own page.

This is plain HTTP: anyone who can record the network's traffic can read the
password. Keep the console on a network you trust, never on the internet.
"""
import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.websockets import WebSocketClose

log = logging.getLogger("pidog-console")

COOKIE = "pidog_console"
COOKIE_DAYS = 30
PASSWORD_FILE = Path("~/.config/pidog-console/password").expanduser()
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"     # no 0/o, 1/l/i
FAILED_LOGIN_S = 1.0
MAX_BODY = 4096
# whole addresses, not prefixes: "/vendor/%2e%2e/app.js" starts with /vendor/ too
OPEN_PATHS = {"/healthz", "/vendor/barlow-latin-300-normal.woff2",
              "/vendor/barlow-latin-400-normal.woff2"}
SAFE_HEADERS = {
    "Cache-Control": "no-cache",       # or browsers reuse an old page after a deploy
    "Content-Security-Policy": "frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def load_password(env=os.environ, path=PASSWORD_FILE):
    """The password, or None for "no password". PIDOG_PASSWORD wins; otherwise
    one is made up on the first start and kept in PASSWORD_FILE."""
    if env.get("PIDOG_PASSWORD"):
        return env["PIDOG_PASSWORD"]
    if env.get("PIDOG_NO_PASSWORD") == "1":
        log.warning("PIDOG_NO_PASSWORD=1: anyone on this network can drive the dog")
        return None
    if env.get("PIDOG_MOCK") == "1":
        return None                    # no robot and no camera to protect
    if path.exists():
        saved = path.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    word = "-".join("".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(3))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(word + "\n")
    log.info("made a console password; read it with: cat %s", path)
    return word


def local_host(host, extra=()):
    """Is this Host header a name for a machine on the local network?"""
    try:
        name = (urlsplit("//" + host).hostname or "").rstrip(".")
    except ValueError:
        return False
    if not name:
        return False
    if name in extra or "." not in name and ":" not in name or name.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def same_origin(headers):
    """Browsers always send Origin with a WebSocket or a form post. Without
    one the caller is not a web page, and still needs the password."""
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc.lower() == headers.get("host", "").lower()


class Guard:
    def __init__(self, app, password, extra_hosts=()):
        self.app, self.password = app, password
        self.extra_hosts = {h.strip().lower() for h in extra_hosts if h.strip()}
        self.token = password and hmac.new(password.encode(), b"pidog-console login",
                                           hashlib.sha256).hexdigest()
        self._one_at_a_time = asyncio.Lock()

    def logged_in(self, headers):
        if self.password is None:
            return True
        try:
            morsel = SimpleCookie(headers.get("cookie", "")).get(COOKIE)
        except Exception:
            return False
        return morsel is not None and hmac.compare_digest(
            morsel.value.encode(), self.token.encode())

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if not local_host(headers.get("host", ""), self.extra_hosts):
            return await self._refuse(scope, receive, send, "Unknown host name. Open the "
                                      "console by its .local name or IP address.")
        if scope["type"] == "websocket":
            if not same_origin(headers) or not self.logged_in(headers):
                log.warning("control link refused: %s", "not logged in" if same_origin(headers)
                            else "it came from another web page")
                return await self._refuse(scope, receive, send)
            return await self.app(scope, receive, send)

        async def send_safe(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(SAFE_HEADERS)
            await send(message)

        path = scope["path"]
        if path == "/login":
            response = await self._login(Request(scope, receive))
            return await response(scope, receive, send_safe)
        if path in OPEN_PATHS or self.logged_in(headers):
            return await self.app(scope, receive, send_safe)
        response = (RedirectResponse("/login", 303) if path == "/"
                    else PlainTextResponse("Log in first", 401))
        await response(scope, receive, send_safe)

    @staticmethod
    async def _refuse(scope, receive, send, why="Refused"):
        if scope["type"] == "websocket":
            await WebSocketClose(1008, why)(scope, receive, send)
        else:
            await PlainTextResponse(why, 403)(scope, receive, send)

    async def _login(self, request):
        if self.password is None:
            return RedirectResponse("/", 303)
        if request.method == "GET":
            return HTMLResponse(login_page())
        if request.method != "POST":
            return PlainTextResponse("Method not allowed", 405)
        if not same_origin(request.headers):
            return PlainTextResponse("Refused", 403)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return PlainTextResponse("Too long", 413)
        typed = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0].strip()
        # one try at a time, and a wrong one costs a second: guessing is hopeless
        async with self._one_at_a_time:
            if not hmac.compare_digest(typed.encode(), self.password.encode()):
                log.warning("wrong console password")
                await asyncio.sleep(FAILED_LOGIN_S)
                return HTMLResponse(login_page("Wrong password. Try again."), 401)
        response = RedirectResponse("/", 303)
        response.set_cookie(COOKIE, self.token, max_age=COOKIE_DAYS * 86400,
                            httponly=True, samesite="lax")
        return response


def login_page(error=""):
    note = f'<p class="bad" role="alert">{error}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>PiDog Console: log in</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
@font-face {{ font-family: Barlow; font-weight: 400; src: url(/vendor/barlow-latin-400-normal.woff2) format("woff2"); }}
@font-face {{ font-family: Barlow; font-weight: 300; src: url(/vendor/barlow-latin-300-normal.woff2) format("woff2"); }}
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #050607; color: #fff; font: 400 16px/1.4 Barlow, sans-serif; }}
form {{ width: 320px; display: grid; gap: 14px; }}
h1 {{ font-weight: 300; font-size: 34px; margin: 0; }}
p {{ margin: 0; color: #a3a9af; }} .bad {{ color: #ff5a4a; }}
input, button {{ font: inherit; padding: 11px 14px; border: 0; border-radius: 4px; }}
input {{ background: #1b1e21; color: #fff; }}
button {{ background: #fff; color: #050607; cursor: pointer; }}
</style></head><body>
<form method="post" action="/login">
<h1>PiDog Console</h1>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" autofocus required>
{note}
<button type="submit">Log in</button>
<p>The password is stored on the dog, in ~/.config/pidog-console/password</p>
</form></body></html>"""
