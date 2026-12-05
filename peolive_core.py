"""Shared PEO TV backend: sign-in tokens, channel list, package/premium filter.

Used by both front ends: peotv-live.py (Qt, Linux / TV boxes) and
peolive_win.py (Edge WebView2, Windows desktop)."""

import base64
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

__version__ = "1.2.0"

DEBUG = bool(os.environ.get("PEOLIVE_DEBUG"))

# --------------------------------------------------------------------------
# peomobile.com backend (reverse-engineered from the web app)
# --------------------------------------------------------------------------
SITE = "https://peomobile.com"
SIGNIN_URL = SITE + "/auth/signin"
AUTH_API = "https://auth.peotv.lk"
SCREEN_API = "https://screen.peotv.lk"
CONTENT_API = "https://content.peotv.lk"
PAYMENT_API = "https://payment.peotv.lk"
TENANT_ID = "100101118"
LS_TOKENS = "derana-plus-auth-tokens"
LS_USER_ID = "derana-plus-user-id"
LIVE_TYPES = {"LIVE_CHANNEL", "LIVE_CHANNELS", "LIVE_EVENT", "LIVE_EVENTS", "LIVE",
              "CHANNEL", "CHANNELS"}
DEFAULT_UA = ("Mozilla/5.0 ("
              + ("Windows NT 10.0; Win64; x64" if sys.platform == "win32" else "X11; Linux x86_64")
              + ") AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")

APP_ID = "peotv-live"
RECENT_MAX = 5   # channels shown in "Recently watched"

# Built once, before Qt WebEngine loads: creating SSL contexts later from worker
# threads crashed (OpenSSL vs. Chromium init race).
SSL_CTX = ssl.create_default_context()


IS_WINDOWS = sys.platform == "win32"


def data_dir():
    """Login, settings and browser data. Linux: ~/.local/share/peotv-live,
    Windows: %LOCALAPPDATA%\\peotv-live."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    d = os.path.join(base, APP_ID)
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def cache_dir():
    if IS_WINDOWS:
        return os.path.join(data_dir(), "cache")
    return os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), APP_ID)


def dbg(*a):
    if not DEBUG:
        return
    if sys.stderr is not None and not getattr(sys, "frozen", False):
        print("[peolive]", *a, file=sys.stderr, flush=True)
        return
    # Packaged Windows app: no console, so log to a file instead.
    try:
        with open(os.path.join(data_dir(), "debug.log"), "a", encoding="utf-8") as f:
            print(time.strftime("%H:%M:%S"), "[peolive]", *a, file=f)
    except OSError:
        pass


class AuthError(Exception):
    """The saved login is missing or no longer accepted: sign in again."""


class RateLimited(Exception):
    """The site's firewall (SafeLine) blocked this IP for sending requests too fast."""


def is_api_rejection(e):
    """True only when an HTTP error came from the PEO TV API itself (a JSON error
    body). A captive portal, router page or proxy that answers 401/403 while the
    device has no real internet must not be taken as "signed out"."""
    body = getattr(e, "body", b"") or b""
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return False
    return isinstance(d, dict)


def is_block_page(code, body):
    """True for the firewall's "Access Forbidden / Blocked for Access Too Fast" reply."""
    if code == 429:
        return True
    text = body.decode("utf-8", "replace").lower() if isinstance(body, bytes) else str(body).lower()
    return "too fast" in text or ("safeline" in text and "forbidden" in text)


# Waits before retrying after the firewall blocked us: 5, 10, 20, then 30 min.
# Reloading sooner extends the block.
BLOCK_RETRY_S = (300, 600, 1200, 1800)

# Page scripts run on peomobile.com pages by both front ends.
JS_READ_SESSION = ("JSON.stringify({t: localStorage.getItem(%r), u: localStorage.getItem(%r)})"
                   % (LS_TOKENS, LS_USER_ID))
JS_IS_BLOCKED = (r"(function(){var h=(document.documentElement?document.documentElement.outerHTML:'')"
                 r".toLowerCase();return h.indexOf('too fast')>=0||"
                 r"(h.indexOf('safeline')>=0&&h.indexOf('forbidden')>=0)})()")
JS_CLEAR_SESSION = ("(function(){try{Object.keys(localStorage).forEach(function(k){"
                    "if(k.indexOf('derana-plus-')===0)localStorage.removeItem(k)});"
                    "sessionStorage.clear()}catch(e){}})()")


# Parallel channel-detail requests. Kept low: bursts trip the site's rate limit.
DETAIL_WORKERS = 2


def jwt_claims(token):
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}


def parse_time(s):
    if not s or not isinstance(s, str):
        return None
    from datetime import datetime
    try:
        s = re.sub(r"\.(\d{3})\d+", r".\1", s.strip()).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            from datetime import timezone
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


class Api:
    """Talks to the PEO TV APIs with the tokens captured from the sign-in page."""

    def __init__(self, ua):
        self.ua = ua
        self.path = os.path.join(data_dir(), "auth.json")
        self.lock = threading.Lock()
        self.tokens = None
        self.user_id = None
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.tokens, self.user_id = d.get("tokens"), d.get("userId")
        except (OSError, ValueError):
            pass

    # ---------- session
    @property
    def signed_in(self):
        return bool(self.tokens and self.tokens.get("refreshToken"))

    def set_session(self, tokens, user_id):
        if not user_id:
            c = jwt_claims(tokens.get("accessToken", ""))
            user_id = c.get("userId") or c.get("sub")
        self.tokens, self.user_id = tokens, str(user_id) if user_id else None
        self._save()

    def clear(self):
        self.tokens = self.user_id = None
        try:
            os.remove(self.path)
        except OSError:
            pass

    def _save(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"tokens": self.tokens, "userId": self.user_id}, f)
        os.replace(tmp, self.path)

    def _expired(self):
        t = self.tokens or {}
        exp = parse_time(t.get("accessTokenExpiresAt")) or jwt_claims(
            t.get("accessToken", "")).get("exp")
        return not exp or time.time() >= float(exp) - 120

    def refresh(self):
        with self.lock:
            if not self.signed_in:
                raise AuthError("not signed in")
            try:
                d = self._raw("POST", AUTH_API + "/auth/v2/token",
                              {"refreshToken": self.tokens["refreshToken"]}, auth=False)
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403) and is_api_rejection(e):
                    raise AuthError(f"token refresh rejected ({e.code})")
                raise
            t = d.get("tokens", d)
            if not t.get("accessToken"):
                raise AuthError("token refresh returned no token")
            self.tokens = {k: t.get(k) for k in ("accessToken", "refreshToken",
                                                 "accessTokenExpiresAt",
                                                 "refreshTokenExpiresAt")}
            self.tokens["refreshToken"] = self.tokens["refreshToken"] or t.get("refreshToken")
            self._save()
            dbg("access token refreshed")

    # ---------- HTTP
    def _raw(self, method, url, body=None, auth=True):
        h = {"Accept": "application/json", "X-Tenant-Id": TENANT_ID, "X-Platform": "web",
             "Origin": SITE, "Referer": SITE + "/", "User-Agent": self.ua}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if auth:
            h["Authorization"] = "Bearer " + self.tokens["accessToken"]
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                e.body = e.read()   # kept for is_api_rejection
            except Exception:
                e.body = b""
            # Checked first so a firewall 403 is never taken for a rejected login.
            if e.code in (403, 429, 503) and is_block_page(e.code, e.body):
                raise RateLimited(f"rate-limited by the site (HTTP {e.code})") from None
            raise
        return json.loads(raw) if raw else None

    def get(self, url, params=None):
        if params:
            url += "?" + urllib.parse.urlencode(params)
        if not self.signed_in:
            raise AuthError("not signed in")
        if self._expired():
            self.refresh()
        try:
            return self._raw("GET", url)
        except urllib.error.HTTPError as e:
            if e.code != 401 or not is_api_rejection(e):
                raise
        self.refresh()
        try:
            return self._raw("GET", url)
        except urllib.error.HTTPError as e:
            if e.code == 401 and is_api_rejection(e):
                raise AuthError("session rejected")
            raise


# --------------------------------------------------------------------------
# Package / premium logic (mirrors the site's resolveMonetizationCtas: a crown
# is shown when a title is protected and the user's package doesn't unlock it)
# --------------------------------------------------------------------------
def _fmt_wait(seconds):
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"


def _num(v):
    try:
        n = float(v)
        return int(n) if n == n else None
    except (TypeError, ValueError):
        return None


def _pkg_id(e):
    if not isinstance(e, dict):
        return None
    for v in (e.get("id"), e.get("packageId"), e.get("clientPackageId"),
              e.get("freeClientPackageId"),
              *(e.get(k, {}).get("id") if isinstance(e.get(k), dict) else None
                for k in ("clientPackageId", "freeClientPackageId",
                          "payToWatchClientPackageId", "clientPackage",
                          "freeClientPackage"))):
        n = _num(v)
        if n is not None:
            return n
    return None


def _active(ent, now):
    exp = ent.get("expiresAt") if isinstance(ent, dict) else None
    if not exp:
        return isinstance(ent, dict)
    t = parse_time(exp)
    return t is not None and t > now


class Entitlements:
    def __init__(self, payment, addons):
        self.known = payment is not None
        p = payment or {}
        self.package_id = _num((p.get("currentPackage") or {}).get("id"))
        now = time.time()
        self.media = [e for e in (p.get("mediaEntitlements") or []) if _active(e, now)]
        # Add-on purchases unlock the channels listed in that add-on.
        by_id = {a.get("id"): a for a in (addons or []) if isinstance(a, dict)}
        for ent in p.get("addOnEntitlements") or []:
            if not _active(ent, now):
                continue
            for slug in ent.get("lineupSlugs") or []:
                self.media.append({"slug": slug})
            a = by_id.get(ent.get("addOnId")) or {}
            for cid in a.get("liveChannelIds") or []:
                self.media.append({"mediaId": cid})
            for lineup in a.get("lineups") or []:
                for ch in (lineup or {}).get("liveChannels") or []:
                    if isinstance(ch, str):
                        self.media.append({"slug": ch})
                    elif isinstance(ch, dict):
                        self.media.append({"mediaId": ch.get("mediaId") or ch.get("id"),
                                           "slug": ch.get("slug") or ch.get("mediaSlug")})

    def unlocked(self, media):
        """True/False, or None when the user's package couldn't be loaded."""
        mon = media.get("monetization") or {}
        free = [e for e in mon.get("freeClientPackage") or []]
        free_ids = {i for i in map(_pkg_id, free) if i and i > 0}
        ptw = (mon.get("payToWatchPackageResDTOs") or []) + (mon.get("payToWatchPackageResDTOS") or [])
        ptw_ids = {i for i in (_pkg_id(e.get("payToWatchClientPackageId") or e)
                               for e in ptw if isinstance(e, dict)) if i and i > 0}
        open_to_all = any(not _pkg_id(e) for e in free)
        if not (free_ids or ptw_ids) or open_to_all:
            return True
        if not self.known:
            return None
        mid, slug = _num(media.get("id")), (media.get("slug") or "").strip().lower()
        for e in self.media:
            if mid is not None and _num(e.get("mediaId")) == mid:
                return True
            if slug and (e.get("slug") or "").strip().lower() == slug:
                return True
        return self.package_id is not None and self.package_id in (free_ids - ptw_ids)


def live_now(media, now):
    start, end = parse_time(media.get("startTimeUtc")), parse_time(media.get("endTimeUtc"))
    return (start is None or now >= start) and (end is None or now <= end)


def load_live_channels(api):
    """Returns (channels, notes). Raises AuthError if the login is gone."""
    notes = []
    screens = api.get(SCREEN_API + "/screen") or []
    sid = next((s["id"] for s in screens if str(s.get("name", "")).strip().lower()
                in ("channels", "live tv", "live")), None)
    candidates = [sid] if sid is not None else [s["id"] for s in screens]
    params = {"orientation": "LANDSCAPE", "maxSliderGraphics": 0, "page": 0, "size": 100,
              "maxMediaPerCategory": 500, "sliderOrientation": "LANDSCAPE",
              "mr": "NC_17", "includeMonetization": "true",
              "withMonetization": "true", "monetization": "true"}
    if api.user_id:
        params["userId"] = api.user_id

    items, seen = [], set()
    for screen_id in candidates:
        d = api.get(f"{SCREEN_API}/screen/{screen_id}", params) or {}
        for cat in (d.get("categories") or {}).get("content") or []:
            for m in cat.get("mediaList") or []:
                if str(m.get("mediaType", "")).upper() not in LIVE_TYPES or m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                items.append((str(cat.get("name") or "Channels").strip(), m))
    dbg(f"{len(items)} live items on screen(s) {candidates}")

    payment = addons = None
    if api.user_id:
        try:
            payment = api.get(f"{PAYMENT_API}/api/payment/user/{api.user_id}/details")
        except (AuthError, RateLimited):
            raise
        except Exception as e:
            dbg("payment details failed:", e)
        if payment and payment.get("addOnEntitlements"):
            try:
                addons = api.get(PAYMENT_API + "/addOns", {"posterOrientation": "LANDSCAPE"})
            except RateLimited:
                raise
            except Exception as e:
                dbg("add-ons failed:", e)
    ent = Entitlements(payment, addons)
    if not ent.known:
        notes.append("Couldn't read your package; premium channels are filtered by DRM only.")
    dbg("current package:", ent.package_id)

    now = time.time()
    keep = []
    for cat, m in items:
        if not live_now(m, now):
            continue
        ok = ent.unlocked(m)
        if ok is False:
            dbg("premium (crown), skipped:", m.get("slug"))
            continue
        keep.append((cat, m))

    stop = threading.Event()   # set on rate limit: don't send the queued requests

    def details(entry):
        cat, m = entry
        if stop.is_set():
            return None
        try:
            d = api.get(f"{CONTENT_API}/api/content-details/by-slug/"
                        + urllib.parse.quote(m["slug"]))
        except (AuthError, RateLimited):
            stop.set()
            raise
        except Exception as e:
            dbg("details failed:", m.get("slug"), e)
            return None
        url = next((d.get(k) for k in ("cdnUrl", "cdnURL", "videoUrl", "videoURL",
                                       "hlsUrl", "hlsURL") if d.get(k)), None)
        if not url or d.get("drmEnabled") is True or ".m3u8" not in url:
            dbg("not playable without DRM, skipped:", m.get("slug"), url)
            return None
        t = m.get("title") or {}
        title = t.get("titleEn") or t.get("titleSi") or m.get("slug") if isinstance(t, dict) else str(t)
        return {"id": m.get("id"), "slug": m.get("slug"), "title": title.strip(),
                "category": cat, "url": url,
                "image": m.get("posterUrl") or m.get("posterLandScapeTitleUrl")
                or m.get("posterTitleUrl") or ""}

    with ThreadPoolExecutor(DETAIL_WORKERS) as pool:
        channels = [c for c in pool.map(details, keep) if c]
    return channels, notes
