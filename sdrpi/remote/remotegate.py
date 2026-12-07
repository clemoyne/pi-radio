#!/usr/bin/env python3
"""Gate between the Cloudflare tunnel and both Pis' pages.

Every request must carry a valid Cloudflare Access token. Anyone Access lets in may read
(GET and HEAD); anything else, and live listening, which takes over the radio, is for
owners only. The pages link to each other by .local names, which only work at home, so
text replies have them swapped for the public names.

A site marked "friends" has no Access application in front of it. Each friend gets their
own link (remotegate.py add NAME), which sets a cookie; with it they may GET the paths in
the site's "allow" list and nothing else. Only a hash of each link is kept, in friends.json
next to config.json, and removing a friend takes effect on their next request. The house's
position ("home" in the flights API, "receiver" in garage_pi's) is rounded in its JSON replies.

With "owners_only": true in config.json, only owners get in at all: anyone else Access lets in
is refused, and friends sites answer 404 (friends.json is kept, so turning it off restores them).
"""
import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

import jwt
from aiohttp import ClientSession, ClientTimeout, TCPConnector, ThreadedResolver, WSMsgType, web
from multidict import CIMultiDict
from yarl import URL

CONFIG = Path(os.environ.get("REMOTEGATE_CONFIG", "/mnt/data/remotegate/config.json"))
PORT = int(os.environ.get("REMOTEGATE_PORT", "8097"))
READ_METHODS = {"GET", "HEAD"}
OWNER_ONLY_PATHS = {"/ws/listen"}  # a GET, but it retunes the HackRF
TEXT_TYPES = ("text/", "application/json", "application/javascript")
# Not passed on: hop-by-hop headers, Host (the upstream's own is used) and Accept-Encoding,
# so text arrives uncompressed and the .local names can be swapped
DROP_REQUEST = {"connection", "keep-alive", "proxy-authorization", "te", "trailer", "transfer-encoding",
                "upgrade", "host", "content-length", "accept-encoding"}
DROP_REPLY = {"connection", "keep-alive", "proxy-authenticate", "te", "trailer", "transfer-encoding",
              "upgrade", "content-length"}
DENIED = {"error": "Only the owner can do that from outside the house"}
FRIENDS = Path(os.environ.get("REMOTEGATE_FRIENDS", CONFIG.parent / "friends.json"))
FRIEND_COOKIE = "__Host-friend"
COOKIE_MAX_S = 400 * 86400  # the longest browsers keep a cookie
# Friends' paths are checked as sent, so nothing percent-encoded, no dot segments, no doubled slashes
SAFE_PATH = re.compile(r"(/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*/?")
FRIEND_RATE, FRIEND_BURST = 10, 300  # requests a second per friend; a page's first load makes a few dozen
FAIL_RATE, FAIL_BURST = 1 / 60, 20  # bad links or cookies per address
POSITION_KEYS = {"home", "receiver"}
POSITION_PLACES = 2  # about 1 km north-south, 0.8 km east-west here
NEED_LINK = ("<!doctype html><meta name=viewport content='width=device-width'><title>Invite needed</title>"
             "<p style='font:16px system-ui;margin:2em'>This page needs an invite link. "
             "Ask whoever sent you here for a new one.</p>")


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def round_positions(value):
    """Round every [lat, lon] under a POSITION_KEYS key, however deep."""
    if isinstance(value, dict):
        return {k: [round(x, POSITION_PLACES) for x in v]
                if k in POSITION_KEYS and isinstance(v, list) and all(isinstance(x, (int, float)) for x in v)
                else round_positions(v) for k, v in value.items()}
    if isinstance(value, list):
        return [round_positions(v) for v in value]
    return value


class Buckets:
    """A token bucket per key: rate a second, up to burst saved up."""

    def __init__(self, rate, burst):
        self.rate, self.burst, self.keys = rate, burst, {}

    def take(self, key):
        now = time.monotonic()
        if len(self.keys) > 10000:
            self.keys.clear()
        level, then = self.keys.get(key, (self.burst, now))
        level = min(self.burst, level + (now - then) * self.rate)
        if level < 1:
            self.keys[key] = (level, now)
            return False
        self.keys[key] = (level - 1, now)
        return True


class Friends:
    """friends.json: {"friends": [{name, hash, created, expires}]}, reread when it changes."""

    def __init__(self, path):
        self.path, self.mtime, self.by_hash = path, None, {}

    def find(self, token):
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            mtime, self.by_hash = None, {}
        if mtime != self.mtime and mtime is not None:
            self.by_hash = {f["hash"]: f for f in json.loads(self.path.read_text())["friends"]}
        self.mtime = mtime
        friend = self.by_hash.get(token_hash(token)) if token else None
        if friend and friend.get("expires") and friend["expires"] < time.time():
            return None
        return friend


class Gate:
    """config.json: team (https://<team>.cloudflareaccess.com), aud (the Access application's
    audience tag), owners (emails), owners_only (refuse everyone else), sites {public host: {upstream, local, also {path prefix: upstream}}}."""

    def __init__(self, cfg):
        self.team, self.aud = cfg["team"].rstrip("/"), cfg["aud"]
        self.owners = {e.lower() for e in cfg["owners"]}
        self.sites = cfg["sites"]
        self.owners_only = bool(cfg.get("owners_only"))
        self.keys = jwt.PyJWKClient(self.team + "/cdn-cgi/access/certs", cache_keys=True, lifespan=3600)
        signed_in = [(s["local"].encode(), ("https://" + host).encode())
                     for host, s in self.sites.items() if not s.get("friends")]
        # A friends site swaps every Pi's local name for itself, so its links stay on it
        self.swaps = {host: [(local.encode(), ("https://" + host).encode()) for local in s["locals"]]
                      if s.get("friends") else signed_in for host, s in self.sites.items()}
        self.friends = Friends(FRIENDS)
        self.friend_limit, self.fail_limit = Buckets(FRIEND_RATE, FRIEND_BURST), Buckets(FAIL_RATE, FAIL_BURST)
        self.friend_hour = {}
        self.session = None

    def email(self, token):
        key = self.keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=self.aud, issuer=self.team)
        return claims.get("email", "").lower()

    def swap(self, host, data):
        for local, public in self.swaps[host]:
            data = data.replace(local, public)
        return data

    def upstream(self, site, path):
        for prefix, upstream in site.get("also", {}).items():
            if path.startswith(prefix):
                return upstream
        return site["upstream"]

    async def handle(self, request):
        host = request.host.split(":")[0].lower()
        site = self.sites.get(host)
        if not site:
            raise web.HTTPNotFound()
        if site.get("friends"):
            if self.owners_only:
                raise web.HTTPNotFound()
            return await self.friend(request, host, site)
        try:
            email = await asyncio.to_thread(self.email, request.headers.get("Cf-Access-Jwt-Assertion", ""))
        except Exception as e:  # missing, expired or forged token, or the keys couldn't be fetched
            log("refused %s %s%s: %s" % (request.method, request.host, request.path, e))
            return web.json_response({"error": "Not signed in"}, status=403)
        if self.owners_only and email not in self.owners:
            log("owners only: %s %s %s%s" % (email, request.method, request.host, request.path))
            return web.json_response({"error": "Remote access is for the owner only"}, status=403)
        if email not in self.owners and (request.method not in READ_METHODS or request.path in OWNER_ONLY_PATHS):
            log("read only: %s %s %s%s" % (email, request.method, request.host, request.path))
            return web.json_response(DENIED, status=403)
        url = URL(self.upstream(site, request.path) + request.raw_path, encoded=True)
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self.socket(request, url.with_scheme("ws"))
        return await self.forward(request, url, host)

    async def friend(self, request, host, site):
        address = request.headers.get("Cf-Connecting-IP", "")
        path = request.raw_path.split("?")[0]
        if (request.method not in READ_METHODS or not SAFE_PATH.fullmatch(path)
                or request.headers.get("Upgrade")):
            raise web.HTTPNotFound()
        joining = path.startswith("/join/")
        token = path[len("/join/"):] if joining else request.cookies.get(FRIEND_COOKIE, "")
        friend = self.friends.find(token)
        if not friend:
            if not self.fail_limit.take(address):
                return web.Response(status=429, text="Too many tries; wait a while")
            if token:  # no cookie at all is just someone arriving at the site
                log("friends: bad %s from %s for %s" % ("link" if joining else "cookie", address, path))
            return web.Response(status=403, text=NEED_LINK, content_type="text/html")
        if not self.friend_limit.take(friend["name"]):
            return web.Response(status=429, text="Too many requests; wait a moment")
        hour = int(time.time() // 3600)
        if joining or self.friend_hour.get(friend["name"]) != hour:
            self.friend_hour[friend["name"]] = hour
            log("friends: %s %s from %s" % (friend["name"], "joined" if joining else "on " + path, address))
        if joining or path == "/":
            reply = web.Response(status=303, headers={"Location": site["home"], "Cache-Control": "no-store",
                                                      "Referrer-Policy": "no-referrer"})
            if joining:
                left = friend["expires"] - time.time() if friend.get("expires") else COOKIE_MAX_S
                reply.set_cookie(FRIEND_COOKIE, token, max_age=int(min(left, COOKIE_MAX_S)), path="/",
                                 secure=True, httponly=True, samesite="Lax")
            return reply
        if not any(path == p or (p.endswith("/") and path.startswith(p)) for p in site["allow"]):
            raise web.HTTPNotFound()
        url = URL(self.upstream(site, path) + request.raw_path, encoded=True)
        return await self.forward(request, url, host, drop={"cookie"}, rounded=True)

    async def forward(self, request, url, host, drop=frozenset(), rounded=False):
        headers = CIMultiDict((k, v) for k, v in request.headers.items()
                              if k.lower() not in DROP_REQUEST and k.lower() not in drop)
        headers["X-Forwarded-Host"] = request.host
        body = request.content if request.body_exists else None
        async with self.session.request(request.method, url, headers=headers, data=body,
                                        allow_redirects=False) as up:
            reply = CIMultiDict((k, v) for k, v in up.headers.items() if k.lower() not in DROP_REPLY)
            if "Location" in reply:
                reply["Location"] = self.swap(host, reply["Location"].encode()).decode()
            # A .json file counts whatever type its server gives it, so a position can't slip past unrounded
            json_reply = rounded and (up.content_type == "application/json" or url.path.endswith(".json"))
            if json_reply or (up.content_type.startswith(TEXT_TYPES) and "Content-Encoding" not in reply):
                body = await up.read()
                if json_reply:
                    try:
                        body = json.dumps(round_positions(json.loads(body)), separators=(",", ":")).encode()
                    except ValueError:
                        return web.Response(status=502, text="Unreadable reply")  # never pass on unrounded
                return web.Response(status=up.status, body=self.swap(host, body), headers=reply)
            resp = web.StreamResponse(status=up.status, headers=reply)
            if up.content_length is not None:
                resp.content_length = up.content_length
            await resp.prepare(request)
            async for chunk in up.content.iter_chunked(65536):
                await resp.write(chunk)
            await resp.write_eof()
            return resp

    async def socket(self, request, url):
        ours = web.WebSocketResponse(heartbeat=30)
        await ours.prepare(request)
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("cookie", "user-agent")}
        async with self.session.ws_connect(url, headers=headers, heartbeat=30) as theirs:
            async def pump(src, dst):
                async for msg in src:
                    if msg.type == WSMsgType.TEXT:
                        await dst.send_str(msg.data)
                    elif msg.type == WSMsgType.BINARY:
                        await dst.send_bytes(msg.data)
                    else:
                        break

            pumps = [asyncio.create_task(pump(ours, theirs)), asyncio.create_task(pump(theirs, ours))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for task in pumps:
                task.cancel()
            await theirs.close()
        await ours.close()
        return ours


async def on_start(app):
    # aiodns can't resolve .local names; the system resolver can (mDNS)
    app["gate"].session = ClientSession(connector=TCPConnector(resolver=ThreadedResolver()), auto_decompress=False,
                                        timeout=ClientTimeout(total=None, sock_connect=10))


async def on_stop(app):
    await app["gate"].session.close()


def friends_command(args):
    """add NAME [DAYS] prints NAME's link; list; remove NAME"""
    cfg = json.loads(CONFIG.read_text())
    host = next((h for h, s in cfg["sites"].items() if s.get("friends")), None)
    friends = json.loads(FRIENDS.read_text())["friends"] if FRIENDS.exists() else []
    if args[:1] == ["add"] and len(args) in (2, 3) and host:
        name = args[1]
        if any(f["name"] == name for f in friends):
            sys.exit("%s already has a link; remove it first to make a new one" % name)
        token = secrets.token_urlsafe(32)
        friends.append({"name": name, "hash": token_hash(token), "created": int(time.time()),
                        "expires": int(time.time() + float(args[2]) * 86400) if len(args) == 3 else None})
        print("https://%s/join/%s" % (host, token))
    elif args[:1] == ["remove"] and len(args) == 2:
        if not any(f["name"] == args[1] for f in friends):
            sys.exit("no friend called %s" % args[1])
        friends = [f for f in friends if f["name"] != args[1]]
    elif args == ["list"]:
        for f in friends:
            print("%-20s added %s  %s" % (f["name"], time.strftime("%Y-%m-%d", time.localtime(f["created"])),
                  "expires " + time.strftime("%Y-%m-%d", time.localtime(f["expires"])) if f["expires"] else "no expiry"))
        return
    else:
        sys.exit("usage: remotegate.py add NAME [DAYS] | list | remove NAME (needs a friends site in config.json)")
    tmp = FRIENDS.with_suffix(".tmp")
    tmp.write_text(json.dumps({"friends": friends}, indent=1) + "\n")
    tmp.chmod(0o600)
    tmp.replace(FRIENDS)


def main():
    if sys.argv[1:]:
        return friends_command(sys.argv[1:])
    gate = Gate(json.loads(CONFIG.read_text()))
    app = web.Application(client_max_size=0)
    app["gate"] = gate
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    app.router.add_route("*", "/{tail:.*}", gate.handle)
    log("listening on 127.0.0.1:%d for %s" % (PORT, ", ".join(gate.sites)))
    web.run_app(app, host="127.0.0.1", port=PORT, print=None, access_log=None)


if __name__ == "__main__":
    main()
