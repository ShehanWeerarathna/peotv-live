#!/usr/bin/env python3
"""
PEO Live - remote-friendly live TV player for peomobile.com (PEO TV).

  1. Sign in once on the real peomobile.com sign-in page (D-pad cursor).
  2. The app takes the session tokens the site stores after sign-in.
  3. You get a grid of only the channels that are LIVE and included in your
     package (no crown / premium channels), and they play directly in the
     built-in HLS player - no preview, no "Open player", no "Go live".

Remote / keyboard
  Channel grid:  arrows move, OK plays, Ch+/Ch- (PgUp/PgDn) step, digits jump
  Player:        Up/Down or Ch+/Ch- zap, OK shows info & jumps to live,
                 digits tune a channel number, Back returns to the grid
  Anywhere:      Menu/F1 options, Back twice on the grid quits
"""

import argparse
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

parser = argparse.ArgumentParser(description="PEO Live TV")
parser.add_argument("--windowed", action="store_true", help="don't start fullscreen")
parser.add_argument("--gpu", choices=("safe", "full", "off"),
                    default=os.environ.get("PEOLIVE_GPU", "safe"),
                    help="safe: GPU rendering, software video decode (default); "
                         "full: hardware video decode too; off: no GPU")
parser.add_argument("--user-agent", default=None, help="override the User-Agent")
parser.add_argument("--list", action="store_true",
                    help="print the playable channel list (uses the saved login) and exit")
parser.add_argument("--fetch-json", action="store_true", help=argparse.SUPPRESS)
args, qt_argv = parser.parse_known_args()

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
DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/134.0.0.0 Safari/537.36")

APP_ID = "peotv-live"
RECENT_MAX = 5   # channels shown in "Recently watched"

# Built once, before Qt WebEngine loads: creating SSL contexts later from worker
# threads crashed (OpenSSL vs. Chromium init race).
SSL_CTX = ssl.create_default_context()


def data_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    d = os.path.join(base, APP_ID)
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def dbg(*a):
    if DEBUG:
        print("[peolive]", *a, file=sys.stderr, flush=True)


class AuthError(Exception):
    """The saved login is missing or no longer accepted: sign in again."""


class RateLimited(Exception):
    """The site's firewall (SafeLine) blocked this IP for sending requests too fast."""


def is_block_page(code, body):
    """True for the firewall's "Access Forbidden / Blocked for Access Too Fast" reply."""
    if code == 429:
        return True
    text = body.decode("utf-8", "replace").lower() if isinstance(body, bytes) else str(body).lower()
    return "too fast" in text or ("safeline" in text and "forbidden" in text)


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
                if e.code in (400, 401, 403):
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
            # Checked first so a firewall 403 is never taken for a rejected login.
            if e.code in (403, 429, 503):
                try:
                    body = e.read()
                except Exception:
                    body = b""
                if is_block_page(e.code, body):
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
            if e.code != 401:
                raise
        self.refresh()
        try:
            return self._raw("GET", url)
        except urllib.error.HTTPError as e:
            if e.code == 401:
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


if args.fetch_json:
    # Used by the GUI: network work runs in this separate process, because
    # Python sockets/SSL in threads next to Chromium's in-process network
    # service stalled and crashed.
    # Exit 3 = sign in again, 4 = rate-limited by the site, 2 = other failure.
    _api = Api(args.user_agent or DEFAULT_UA)
    try:
        _c, _n = load_live_channels(_api)
    except AuthError as _e:
        print(_e, file=sys.stderr)
        sys.exit(3)
    except RateLimited as _e:
        print(_e, file=sys.stderr)
        sys.exit(4)
    except Exception as _e:
        print(f"{type(_e).__name__}: {_e}", file=sys.stderr)
        sys.exit(2)
    json.dump({"channels": _c, "notes": _n}, sys.stdout)
    sys.exit(0)

if args.list:
    _api = Api(args.user_agent or DEFAULT_UA)
    try:
        chans, _notes = load_live_channels(_api)
    except AuthError as _e:
        sys.exit(f"Not signed in ({_e}). Start the app and sign in first.")
    except RateLimited as _e:
        sys.exit(f"PEO TV is rate-limiting this connection ({_e}). Wait a while and try again.")
    for _n in _notes:
        print("note:", _n, file=sys.stderr)
    for _i, _c in enumerate(chans, 1):
        print(f"{_i:>3}  {_c['title']:<24} {_c['category']:<24} {_c['url']}")
    sys.exit(0)

# --------------------------------------------------------------------------
# Qt application
# --------------------------------------------------------------------------
chromium_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
GPU_FLAGS = {
    "safe": ["--disable-accelerated-video-decode", "--disable-gpu-memory-buffer-video-frames"],
    "full": [],
    "off": ["--disable-gpu", "--disable-gpu-compositing"],
}
for _f in GPU_FLAGS[args.gpu] + ["--autoplay-policy=no-user-gesture-required"]:
    if _f not in chromium_flags:
        chromium_flags.append(_f)
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(chromium_flags)

from PyQt6.QtCore import (QEvent, QObject, QPoint, QPointF, QProcess, QSettings, Qt,
                          QTimer, QUrl, pyqtSignal)
from PyQt6.QtGui import (QAction, QColor, QGuiApplication, QIcon, QMouseEvent,
                         QPainter, QRegion, QWheelEvent)
from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                   QWebEngineScript, QWebEngineSettings)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QApplication, QLabel, QMainWindow, QMenu,
                             QStackedWidget, QWidget)

HERE = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(HERE, "ui")

K = Qt.Key
KEYMAP = {K.Key_Up: "up", K.Key_Down: "down", K.Key_Left: "left", K.Key_Right: "right",
          K.Key_Return: "ok", K.Key_Enter: "ok", K.Key_Select: "ok", K.Key_Space: "ok",
          K.Key_Escape: "back", K.Key_Back: "back", K.Key_Backspace: "back",
          K.Key_PageUp: "chup", K.Key_PageDown: "chdown",
          K.Key_Menu: "menu", K.Key_F1: "menu", K.Key_I: "info"}
for _name, _v in (("Key_ChannelUp", "chup"), ("Key_ChannelDown", "chdown")):
    if hasattr(K, _name):
        KEYMAP[getattr(K, _name)] = _v
for _d in range(10):
    KEYMAP[getattr(K, f"Key_{_d}")] = str(_d)

MSG_TAG = "__peolive:"
FOCUS_TAG = "__peolive_focus:"

# Reports text-field focus changes on the sign-in page (so typing works).
JS_FOCUS_TRACKER = r"""
(function () {
  if (window.__peoliveFocus) return; window.__peoliveFocus = true;
  function deep() { var e = document.activeElement;
    while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
    return e; }
  function editable(e) {
    if (!e) return false; if (e.isContentEditable) return true;
    var t = (e.tagName || '').toLowerCase();
    if (t === 'textarea') return !e.readOnly && !e.disabled;
    if (t === 'input') { var ty = (e.getAttribute('type') || 'text').toLowerCase();
      return ['button','submit','reset','checkbox','radio','file','image','range',
              'color','hidden'].indexOf(ty) < 0 && !e.readOnly && !e.disabled; }
    return false; }
  var last = null;
  function report() { var e = deep(), t = e && (e.tagName || '').toLowerCase();
    if (t === 'iframe' || t === 'frame') return;
    var v = editable(e) ? 1 : 0;
    if (v !== last || v === 1) { last = v; console.debug('""" + FOCUS_TAG + """' + v); } }
  document.addEventListener('focusin', report, true);
  document.addEventListener('focusout', function () { setTimeout(report, 0); }, true);
  if (document.readyState !== 'loading') report();
  else document.addEventListener('DOMContentLoaded', report);
})();
"""

JS_READ_SESSION = ("JSON.stringify({t: localStorage.getItem(%r), u: localStorage.getItem(%r)})"
                   % (LS_TOKENS, LS_USER_ID))
JS_IS_BLOCKED = (r"(function(){var h=(document.documentElement?document.documentElement.outerHTML:'')"
                 r".toLowerCase();return h.indexOf('too fast')>=0||"
                 r"(h.indexOf('safeline')>=0&&h.indexOf('forbidden')>=0)})()")
JS_CLEAR_SESSION = ("(function(){try{Object.keys(localStorage).forEach(function(k){"
                    "if(k.indexOf('derana-plus-')===0)localStorage.removeItem(k)});"
                    "sessionStorage.clear()}catch(e){}})()")


class Toast(QLabel):
    def __init__(self, parent, scale):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setStyleSheet(
            "QLabel { background: rgba(20,20,20,235); color: white; border-radius: 12px;"
            f" padding: 14px 28px; font-size: {int(22 * scale)}px; }}")
        self.hide()
        self._timer = QTimer(self, singleShot=True, timeout=self.hide)

    def show_message(self, text, ms=2500):
        self.setText(text)
        pw = self.parentWidget()
        self.setMaximumWidth(int(pw.width() * 0.8))
        self.adjustSize()
        self.move((pw.width() - self.width()) // 2, pw.height() - self.height() - 60)
        self.show()
        self.raise_()
        self._timer.start(ms)


class CursorWidget(QWidget):
    def __init__(self, parent, size):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(size, size)
        self.setMask(QRegion(0, 0, size, size, QRegion.RegionType.Ellipse))
        self.text_mode = False

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s, b = self.width(), max(2, self.width() // 8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(20, 20, 20))
        p.drawEllipse(0, 0, s, s)
        p.setBrush(QColor(255, 196, 0) if self.text_mode else QColor(255, 255, 255))
        p.drawEllipse(b, b, s - 2 * b, s - 2 * b)
        p.setBrush(QColor(20, 20, 20))
        dot = max(2, s // 6)
        p.drawEllipse(s // 2 - dot // 2, s // 2 - dot // 2, dot, dot)


class Page(QWebEnginePage):
    message = pyqtSignal(str, object)   # from the TV UI
    focus_changed = pyqtSignal(bool)    # from the sign-in page

    def javaScriptConsoleMessage(self, level, msg, line, source):
        if msg.startswith(MSG_TAG):
            try:
                d = json.loads(msg[len(MSG_TAG):])
                self.message.emit(d.get("type", ""), d.get("data"))
            except ValueError:
                pass
            return
        if msg.startswith(FOCUS_TAG):
            self.focus_changed.emit(msg[len(FOCUS_TAG):] == "1")
            return
        dbg(f"[js] {msg}")


class View(QWebEngineView):
    def createWindow(self, _type):
        return self   # popups / target=_blank open in place


class LoginView(QWidget):
    """The real peomobile.com sign-in page driven by an on-screen D-pad cursor.
    Polls the page's localStorage and emits the tokens once the user is in."""

    signed_in = pyqtSignal(dict, object)
    blocked = pyqtSignal(int)          # seconds until the automatic retry
    IDLE_HIDE_MS = 6000
    BLOCK_RETRY_S = (300, 600, 1200, 1800)

    def __init__(self, profile, scale, toast):
        super().__init__()
        self.scale, self.toast = scale, toast
        self.view = View(self)
        self.page = Page(profile, self.view)
        self.view.setPage(self.page)
        self.page.focus_changed.connect(self.on_page_focus)
        self.page.loadFinished.connect(self.on_load_finished)
        self.cursor = CursorWidget(self, int(30 * scale))
        self.idle = QTimer(self, singleShot=True, timeout=self.cursor.hide)
        self.poll = QTimer(self, interval=1500, timeout=self.check_session)
        self.pos = None
        self.speed = 0.0
        self.last_t = 0.0
        self.last_dir = (0, 0)
        self.text_mode = False
        self.last_click_t = 0.0
        self.purge = False
        self.active = False
        self.block_count = 0
        self.block_retry = QTimer(self, singleShot=True, timeout=self.reload)

    def reload(self):
        self.block_retry.stop()
        if self.active:
            self.view.load(QUrl(SIGNIN_URL))

    def start(self, purge_old_session):
        self.purge = purge_old_session
        self.active = True
        self.view.load(QUrl(SIGNIN_URL))
        self.poll.start()
        QTimer.singleShot(0, self.center)

    def stop(self):
        self.active = False
        self.poll.stop()
        self.block_retry.stop()
        self.set_text_mode(False)
        self.view.setUrl(QUrl("about:blank"))

    def resizeEvent(self, e):
        self.view.setGeometry(self.rect())
        if self.pos is not None:
            self.pos = QPoint(min(self.pos.x(), self.width() - 1),
                              min(self.pos.y(), self.height() - 1))
            self.place()

    def on_load_finished(self, ok):
        if not self.active:
            return
        if self.purge:
            # The saved login stopped working: drop the site's stale session first.
            self.purge = False
            self.page.runJavaScript(JS_CLEAR_SESSION)
            self.page.profile().cookieStore().deleteAllCookies()
            QTimer.singleShot(300, lambda: self.view.load(QUrl(SIGNIN_URL)))
            return
        # Checked even when ok is False: the firewall's block page arrives as an
        # HTTP 429, which Qt reports as a failed load.
        if self.page.url().host().endswith("peomobile.com"):
            self.page.runJavaScript(JS_IS_BLOCKED, 0,
                                    lambda blocked: self._check_blocked(blocked, ok))
        elif not ok:
            self.toast.show_message("Couldn't load the sign-in page. Menu → Reload.", 4000)

    def _check_blocked(self, is_blocked, ok=True):
        if not self.active:
            return
        if not is_blocked:
            self.block_count = 0
            if not ok:
                self.toast.show_message("Couldn't load the sign-in page. Menu → Reload.", 4000)
            return
        # Wait before trying again: reloading straight away extends the block.
        delay = self.BLOCK_RETRY_S[min(self.block_count, len(self.BLOCK_RETRY_S) - 1)]
        self.block_count += 1
        self.block_retry.start(delay * 1000)
        self.blocked.emit(delay)

    def check_session(self):
        if not self.active or self.purge or not self.page.url().host().endswith("peomobile.com"):
            return
        self.page.runJavaScript(JS_READ_SESSION, 0, self._got_session)

    def _got_session(self, raw):
        if not self.active or not raw:
            return
        try:
            d = json.loads(raw)
            tokens = json.loads(d["t"]) if d.get("t") else None
        except (ValueError, TypeError):
            return
        if tokens and tokens.get("accessToken") and tokens.get("refreshToken"):
            user = d.get("u")
            try:
                user = json.loads(user) if user else None
            except ValueError:
                pass
            self.poll.stop()
            self.signed_in.emit(tokens, user)

    # ---------- cursor
    def center(self):
        self.pos = QPoint(self.width() // 2, self.height() // 2)
        self.place()

    def place(self):
        if self.pos is None:
            return
        self.cursor.move(self.pos - QPoint(self.cursor.width() // 2, self.cursor.height() // 2))
        self.cursor.show()
        self.cursor.raise_()
        self.idle.start(self.IDLE_HIDE_MS)

    def target(self):
        return self.view.focusProxy() or self.view

    def _points(self, tgt):
        g = self.view.mapToGlobal(self.pos)
        return QPointF(tgt.mapFromGlobal(g)), QPointF(g)

    def _mouse(self, typ, button, buttons):
        tgt = self.target()
        local, glob = self._points(tgt)
        QApplication.sendEvent(tgt, QMouseEvent(typ, local, glob, button, buttons,
                                                Qt.KeyboardModifier.NoModifier))

    def click(self):
        L, N = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
        self._mouse(QEvent.Type.MouseMove, N, N)
        self._mouse(QEvent.Type.MouseButtonPress, L, L)
        self._mouse(QEvent.Type.MouseButtonRelease, L, N)
        self.view.setFocus()
        self.last_click_t = time.monotonic()

    def scroll(self, sx, sy):
        tgt = self.target()
        local, glob = self._points(tgt)
        QApplication.sendEvent(tgt, QWheelEvent(
            local, glob, QPoint(0, 0), QPoint(int(-120 * sx), int(-120 * sy)),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False))

    def move_cursor(self, dx, dy, rep):
        if self.pos is None:
            self.center()
        if not self.cursor.isVisible():
            self.place()
            return
        now = time.monotonic()
        if (rep or now - self.last_t < 0.25) and (dx, dy) == self.last_dir:
            self.speed = min(55 * self.scale, self.speed * 1.18 + 1.5 * self.scale)
        else:
            self.speed = 10 * self.scale
        self.last_t, self.last_dir = now, (dx, dy)
        w, h, m = self.width(), self.height(), int(4 * self.scale)
        nx, ny = self.pos.x() + int(dx * self.speed), self.pos.y() + int(dy * self.speed)
        sx = -1 if nx < m else 1 if nx > w - m else 0
        sy = -1 if ny < m else 1 if ny > h - m else 0
        self.pos = QPoint(min(max(nx, m), w - m), min(max(ny, m), h - m))
        self.place()
        self._mouse(QEvent.Type.MouseMove, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton)
        if sx or sy:
            self.scroll(sx, sy)

    def on_page_focus(self, editable):
        self.set_text_mode(editable, show_keyboard=time.monotonic() - self.last_click_t < 1.5)

    def set_text_mode(self, on, show_keyboard=True):
        if on == self.text_mode:
            return
        self.text_mode = on
        self.cursor.text_mode = on
        self.cursor.update()
        im = QGuiApplication.inputMethod()
        if on:
            if show_keyboard:
                self.view.setFocus()
                im.show()
            self.toast.show_message("Typing — Back/Esc when done")
        else:
            im.hide()

    def handle_key(self, event, action):
        """Returns True if consumed."""
        key = event.key()
        if self.text_mode:
            if key in (K.Key_Escape, K.Key_Back):
                self.page.runJavaScript("document.activeElement&&document.activeElement.blur()")
                self.set_text_mode(False)
                return True
            if action in ("up", "down"):
                self.page.runJavaScript("document.activeElement&&document.activeElement.blur()")
                self.set_text_mode(False)
            else:
                return False   # typing, Backspace, Enter, Left/Right go to the field
        rep = event.isAutoRepeat()
        if action in ("up", "down", "left", "right"):
            dx = {"left": -1, "right": 1}.get(action, 0)
            dy = {"up": -1, "down": 1}.get(action, 0)
            self.move_cursor(dx, dy, rep)
        elif action == "ok":
            if not rep:
                was = self.cursor.isVisible()
                self.place()
                if was:
                    self.click()
        elif action == "back":
            if not rep and self.view.history().canGoBack():
                self.view.back()
        elif action == "chup":
            self.scroll(0, -5)
        elif action == "chdown":
            self.scroll(0, 5)
        else:
            return False
        return True


class Loader(QObject):
    done = pyqtSignal(list, list)
    auth_failed = pyqtSignal(str)
    rate_limited = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, ua):
        super().__init__()
        self.ua = ua
        self.proc = None

    @property
    def busy(self):
        return self.proc is not None

    def start(self):
        if self.proc is not None:
            return
        self.proc = p = QProcess(self)
        p.finished.connect(self._finished)
        p.errorOccurred.connect(lambda _e: p.state() == QProcess.ProcessState.NotRunning
                                and self._finished(-1, None))
        p.start(sys.executable, [os.path.abspath(__file__), "--fetch-json",
                                 "--user-agent", self.ua])
        QTimer.singleShot(120000, lambda: self.proc is p and p.kill())

    def _finished(self, code, _status):
        p, self.proc = self.proc, None
        if p is None:
            return
        out = bytes(p.readAllStandardOutput()).decode("utf-8", "replace")
        err = bytes(p.readAllStandardError()).decode("utf-8", "replace").strip()
        if err:
            dbg(err)
        p.deleteLater()
        if code == 0:
            try:
                d = json.loads(out)
                self.done.emit(d["channels"], d["notes"])
                return
            except (ValueError, KeyError) as e:
                err = f"bad loader output: {e}"
        if code == 3:
            self.auth_failed.emit(err.splitlines()[-1] if err else "signed out")
        elif code == 4:
            self.rate_limited.emit(err.splitlines()[-1] if err else "rate-limited")
        else:
            self.failed.emit((err.splitlines() or ["loader failed"])[-1][:200])


class MainWindow(QMainWindow):
    def __init__(self, profile, settings, api):
        super().__init__()
        self.settings, self.api = settings, api
        self.profile = profile   # must outlive the pages that use it
        self.setWindowTitle("PEO Live")
        screen = QGuiApplication.primaryScreen()
        self.scale = max(0.5, (screen.availableGeometry().height() if screen else 1080) / 1080)

        self.stack = QStackedWidget(self)
        self.setCentralWidget(self.stack)
        self.toast = Toast(self.stack, self.scale)

        # TV UI. Loaded with a peomobile.com base URL so the stream CDN, which only
        # answers CORS requests from that origin, accepts the player's requests.
        self.tv = View()
        self.tv_page = Page(profile, self.tv)
        self.tv.setPage(self.tv_page)
        self.tv_page.message.connect(self.on_ui_message)
        self.tv_page.renderProcessTerminated.connect(self.on_ui_crash)
        self.stack.addWidget(self.tv)

        self.login = LoginView(profile, self.scale, self.toast)
        self.login.signed_in.connect(self.on_signed_in)
        self.login.blocked.connect(self.on_login_blocked)
        self.stack.addWidget(self.login)

        self.loader = Loader(api.ua)
        self.loader.done.connect(self.on_channels)
        self.loader.auth_failed.connect(self.on_auth_failed)
        self.loader.rate_limited.connect(self.on_rate_limited)
        self.loader.failed.connect(self.on_load_failed)

        self.ui_ready = False
        self.channels = []
        self.playing = False
        self.last_back_t = 0.0
        self.retry_timer = QTimer(self, singleShot=True, timeout=self.loader.start)
        self.fail_count = 0    # consecutive failed loads, for back-off
        self.limit_count = 0   # consecutive rate-limit blocks

        self.load_ui()
        if api.signed_in:
            self.show_tv()
            self.loader.start()
        else:
            self.show_login(purge=False)

    # ---------- screens
    def load_ui(self):
        with open(os.path.join(UI_DIR, "app.html"), encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(UI_DIR, "hls.min.js"), encoding="utf-8") as f:
            hls = f.read().replace("</script", "<\\/script")
        self.ui_ready = False
        self.tv.setHtml(html.replace("/*__HLS_JS__*/", hls), QUrl(SITE + "/live-tv"))

    def show_tv(self):
        self.login.stop()
        self.stack.setCurrentWidget(self.tv)
        self.tv.setFocus()

    def show_login(self, purge):
        self.js("window.App && document.body.classList.contains('playing') && App.stop()")
        self.stack.setCurrentWidget(self.login)
        self.login.start(purge)
        self.toast.show_message("Sign in to PEO TV. Use the arrows to move, OK to click.", 5000)

    def js(self, code, cb=None):
        if cb:
            self.tv_page.runJavaScript(code, 0, cb)
        else:
            self.tv_page.runJavaScript(code)

    def recent_channels(self):
        """Most recently watched channel ids, newest first."""
        try:
            ids = json.loads(self.settings.value("recent_channels", "[]") or "[]")
            return [i for i in ids if isinstance(i, (int, str))][:RECENT_MAX]
        except (TypeError, ValueError):
            return []

    def push_channels(self):
        if self.ui_ready:
            last = self.settings.value("last_channel")
            self.js(f"App.setChannels({json.dumps(self.channels)}, {json.dumps(_num(last))}, "
                    f"{json.dumps(self.recent_channels())})")

    # ---------- events
    def on_signed_in(self, tokens, user_id):
        self.api.set_session(tokens, user_id)
        self.toast.show_message("Signed in")
        self.show_tv()
        self.js("App.setStatus('Loading channels…')")
        self.loader.start()

    def on_channels(self, chans, notes):
        self.fail_count = self.limit_count = 0
        self.channels = chans
        self.push_channels()
        if notes:
            self.toast.show_message("\n".join(notes), 5000)
        if (chans and not self.playing and self.settings.value("autoplay", False, type=bool)):
            last = _num(self.settings.value("last_channel"))
            idx = next((i for i, c in enumerate(chans) if c["id"] == last), None)
            if idx is not None:
                self.js(f"App.focus({idx}, true); App.play({idx})")

    def on_auth_failed(self, why):
        dbg("auth failed:", why)
        self.api.clear()
        self.show_login(purge=True)

    def on_load_failed(self, why):
        dbg("load failed:", why)
        delay = min(15 * 2 ** self.fail_count, 600)   # 15 s, 30 s, … up to 10 min
        self.fail_count += 1
        if self.channels:
            self.toast.show_message("Couldn't refresh channels; retrying…")
        else:
            msg = f"Could not load channels ({why}). Retrying in {_fmt_wait(delay)}…"
            self.js(f"App.setStatus({json.dumps(msg)})")
        self.retry_timer.start(delay * 1000)

    def on_rate_limited(self, why):
        dbg("rate-limited:", why)
        delay = LoginView.BLOCK_RETRY_S[min(self.limit_count, len(LoginView.BLOCK_RETRY_S) - 1)]
        self.limit_count += 1
        msg = (f"PEO TV is rate-limiting this connection. "
               f"Retrying in {_fmt_wait(delay)}…")
        if self.channels:
            self.toast.show_message(msg, 6000)
        else:
            self.js(f"App.setStatus({json.dumps(msg)})")
        self.retry_timer.start(delay * 1000)

    def on_login_blocked(self, delay):
        at = time.strftime("%H:%M", time.localtime(time.time() + delay))
        self.toast.show_message(
            "PEO TV is rate-limiting this connection (\"Access Too Fast\").\n"
            f"Retrying automatically at {at} - please wait, reloading now makes it longer.",
            delay * 1000)

    def on_ui_message(self, typ, data):
        if typ == "ready":
            self.ui_ready = True
            if self.channels:
                self.push_channels()
            elif self.loader.busy:
                self.js("App.setStatus('Loading channels…')")
        elif typ == "playing":
            self.playing = True
            self.settings.setValue("last_channel", data.get("id"))
            cid = data.get("id")
            recent = [cid] + [r for r in self.recent_channels() if r != cid]
            self.settings.setValue("recent_channels", json.dumps(recent[:RECENT_MAX]))
        elif typ == "stopped":
            self.playing = False

    def on_ui_crash(self, *_):
        self.toast.show_message("Player crashed — restarting…")
        self.playing = False
        QTimer.singleShot(1000, self.load_ui)

    # ---------- menu
    def show_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ font-size: {int(24 * self.scale)}px; padding: 8px; }}"
            f" QMenu::item {{ padding: {int(12 * self.scale)}px {int(40 * self.scale)}px; }}"
            " QMenu::item:selected { background: #2d7be5; color: white; }")

        def add(text, fn):
            a = QAction(text, menu)
            a.triggered.connect(fn)
            menu.addAction(a)

        if self.stack.currentWidget() is self.login:
            add("Reload sign-in page", self.login.reload)
        else:
            add("Refresh channel list", self.refresh_channels)
            auto = self.settings.value("autoplay", False, type=bool)
            add(("✓ " if auto else "    ") + "Start on last channel", self.toggle_autoplay)
            add("Sign out", self.sign_out)
        add("Exit", self.close)
        menu.popup(self.mapToGlobal(QPoint(self.width() // 2 - 150, self.height() // 4)))
        menu.setActiveAction(menu.actions()[0])

    def refresh_channels(self):
        self.toast.show_message("Refreshing channels…")
        self.retry_timer.stop()
        self.loader.start()

    def toggle_autoplay(self):
        v = not self.settings.value("autoplay", False, type=bool)
        self.settings.setValue("autoplay", v)
        self.toast.show_message("Start on last channel: " + ("on" if v else "off"))

    def sign_out(self):
        self.api.clear()
        self.channels = []
        self.push_channels()
        self.show_login(purge=True)

    # ---------- keys
    def handle_key(self, event):
        action = KEYMAP.get(event.key())
        if action is None:
            return False
        if self.login.isVisible() and self.stack.currentWidget() is self.login:
            if action == "menu" and not self.login.text_mode:
                self.show_menu()
                return True
            if action == "back" and not self.login.text_mode and not event.isAutoRepeat() \
                    and not self.login.view.history().canGoBack():
                return self.back_to_quit()
            return self.login.handle_key(event, action)
        if action == "menu":
            if not event.isAutoRepeat():
                self.show_menu()
            return True
        if action == "info":
            action = "ok" if self.playing else action
        if event.isAutoRepeat() and action in ("ok", "back"):
            return True
        self.js(f"App.key({json.dumps(action)})",
                lambda handled: (not handled and action == "back") and self.back_to_quit())
        return True

    def back_to_quit(self):
        now = time.monotonic()
        if now - self.last_back_t < 2.0:
            self.close()
        else:
            self.last_back_t = now
            self.toast.show_message("Press Back again to exit")
        return True


class KeyRouter(QObject):
    def __init__(self, win):
        super().__init__()
        self.win = win

    def eventFilter(self, obj, event):
        t = event.type()
        if t not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride):
            return False
        if QApplication.activePopupWidget() or QApplication.activeModalWidget():
            return False
        if not self.win.isActiveWindow() or event.key() not in KEYMAP:
            return False
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier |
                                Qt.KeyboardModifier.AltModifier):
            return False
        on_login = self.win.stack.currentWidget() is self.win.login
        if t == QEvent.Type.KeyPress:
            return self.win.handle_key(event)
        if on_login and self.win.login.text_mode:
            return False
        return True


def build_profile(ua):
    profile = QWebEngineProfile(APP_ID)   # named => stored on disk
    root = data_dir()
    profile.setPersistentStoragePath(os.path.join(root, "webengine"))
    profile.setCachePath(os.path.join(os.path.expanduser("~/.cache"), APP_ID))
    profile.setPersistentCookiesPolicy(
        QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
    profile.setHttpUserAgent(ua)
    s = QWebEngineScript()
    s.setName("peolive-focus")
    s.setSourceCode(JS_FOCUS_TRACKER)
    s.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
    s.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    s.setRunsOnSubFrames(True)
    profile.scripts().insert(s)
    st = profile.settings()
    WA = QWebEngineSettings.WebAttribute
    st.setAttribute(WA.FullScreenSupportEnabled, True)
    st.setAttribute(WA.LocalStorageEnabled, True)
    st.setAttribute(WA.PlaybackRequiresUserGesture, False)
    st.setAttribute(WA.JavascriptCanOpenWindows, True)
    return profile


def main():
    QApplication.setApplicationName(APP_ID)
    QApplication.setOrganizationName(APP_ID)
    QGuiApplication.setDesktopFileName(APP_ID)
    app = QApplication([sys.argv[0]] + qt_argv)
    app.setWindowIcon(QIcon.fromTheme(APP_ID))

    probe = QWebEngineProfile()
    ua = args.user_agent or re.sub(r"QtWebEngine/\S+\s*", "", probe.httpUserAgent())
    del probe
    settings = QSettings(APP_ID, APP_ID)
    api = Api(ua)
    profile = build_profile(ua)

    win = MainWindow(profile, settings, api)
    router = KeyRouter(win)
    app.installEventFilter(router)
    if args.windowed:
        win.resize(1280, 720)
        win.show()
    else:
        win.showFullScreen()
    rc = app.exec()
    app.removeEventFilter(router)
    del router, win
    del profile
    return rc


if __name__ == "__main__":
    sys.exit(main())
