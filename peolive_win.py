"""
PEO Live TV for Windows desktop.

Same app as peotv-live.py, with a different front end: Edge WebView2 (through
pywebview) instead of Qt WebEngine. The Qt WebEngine builds available on
Windows can't decode H.264/AAC, which PEO TV streams use. WebView2 can, with
hardware decoding. The channel list, premium filter and player page
(ui/app.html + hls.js) are shared with the Linux build.

Keyboard: arrows move, Enter plays, PgUp/PgDn zap, digits tune a channel,
Esc goes back, F1 or right-click opens the menu, F11 or double-click toggles
full screen. The mouse works everywhere.
"""

import argparse
import json
import os
import sys
import threading
import time
from urllib.parse import urlparse

import peolive_core as core
from peolive_core import (APP_ID, BLOCK_RETRY_S, DEFAULT_UA, JS_CLEAR_SESSION, JS_IS_BLOCKED,
                          JS_READ_SESSION, RECENT_MAX, SIGNIN_URL, SITE, Api, AuthError,
                          RateLimited, _fmt_wait, _num, data_dir, dbg, load_live_channels)

parser = argparse.ArgumentParser(description="PEO Live TV")
parser.add_argument("--fullscreen", action="store_true",
                    help="start in full screen (otherwise it opens the way it was last left)")
parser.add_argument("--user-agent", default=None, help="override the User-Agent")
parser.add_argument("--debug", action="store_true",
                    help="log to %%LOCALAPPDATA%%\\peotv-live\\debug.log and enable DevTools")
args, _unknown = parser.parse_known_args()
if args.debug:
    core.DEBUG = True

# Read by WebView2 when it starts. pywebview sets its own flags, so keep its one.
_flags = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").split()
for _f in ("--disable-features=ElasticOverscroll", "--autoplay-policy=no-user-gesture-required"):
    if _f not in _flags:
        _flags.append(_f)
os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = " ".join(_flags)

import webview  # noqa: E402  (after the environment is set)

HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(HERE, "ui")
ICON = next((p for p in (os.path.join(HERE, "peotv-live.ico"),
                         os.path.join(HERE, "icons", "peotv-live.ico")) if os.path.isfile(p)), None)

# The player page is served at this address (never fetched from the network) so
# that it has the peomobile.com origin, the only one the stream CDN accepts.
TV_URL = SITE + "/live-tv"
BG = "#070D1F"
SPLASH = ("<html><body style='margin:0;height:100vh;display:flex;align-items:center;"
          "justify-content:center;background:#070d1f;color:#8d97b8;"
          "font:20px Segoe UI,sans-serif'>PEO Live</body></html>")

JS_TOAST = r"""(function (text, ms) {
  var id = '__peolive_toast', t = document.getElementById(id);
  if (!t) {
    t = document.createElement('div'); t.id = id;
    t.style.cssText = 'position:fixed;left:50%;bottom:48px;transform:translateX(-50%);' +
      'z-index:2147483647;max-width:80vw;background:rgba(20,20,20,.94);color:#fff;' +
      'font:17px/1.45 "Segoe UI",sans-serif;padding:14px 28px;border-radius:12px;' +
      'text-align:center;white-space:pre-line;pointer-events:none;box-shadow:0 8px 32px rgba(0,0,0,.45)';
    (document.body || document.documentElement).appendChild(t);
  }
  t.textContent = text; t.style.display = 'block';
  clearTimeout(window.__peoliveToastTimer);
  window.__peoliveToastTimer = setTimeout(function () { t.style.display = 'none'; }, ms);
})(%s, %d)"""

# Keys on the real sign-in page (WebView2's own F5 etc. are switched off).
JS_SIGNIN_KEYS = r"""(function () {
  if (window.__peoliveKeys) return; window.__peoliveKeys = true;
  window.addEventListener('keydown', function (e) {
    if (e.key === 'F11') { e.preventDefault(); window.pywebview.api.toggle_fullscreen(); }
    else if (e.key === 'F5') { e.preventDefault(); location.reload(); }
  }, true);
})()"""


def build_tv_html():
    def read(name):
        with open(os.path.join(UI_DIR, name), encoding="utf-8") as f:
            return f.read()
    html = read("app.html")
    desktop = read("desktop.js").replace("</script", "<\\/script")
    hls = read("hls.min.js").replace("</script", "<\\/script")
    html = html.replace("</head>", "<script>\n" + desktop + "\n</script>\n</head>", 1)
    return html.replace("/*__HLS_JS__*/", hls).encode("utf-8")


class Settings:
    """Small JSON settings file (the Qt build uses QSettings)."""

    def __init__(self):
        self.path = os.path.join(data_dir(), "settings.json")
        self.lock = threading.Lock()
        try:
            with open(self.path, encoding="utf-8") as f:
                self.d = json.load(f)
            if not isinstance(self.d, dict):
                self.d = {}
        except (OSError, ValueError):
            self.d = {}

    def get(self, key, default=None):
        return self.d.get(key, default)

    def set(self, key, value):
        with self.lock:
            self.d[key] = value
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.d, f)
                os.replace(tmp, self.path)
            except OSError as e:
                dbg("settings not saved:", e)


class Bridge:
    """Methods the page can call through window.pywebview.api. Attributes that
    start with "_" are not exposed to the page."""

    def __init__(self, app):
        self._app = app

    def ui_message(self, type, data=None):
        self._app.on_ui_message(type, data or {})

    def back(self):
        self._app.back_to_quit()

    def toggle_fullscreen(self):
        self._app.toggle_fullscreen()

    def menu_state(self):
        return {"autoplay": bool(self._app.settings.get("autoplay", False)),
                "fullscreen": self._app.fullscreen}

    def menu_action(self, name):
        self._app.menu_action(name)


class DesktopApp:
    def __init__(self):
        self.settings = Settings()
        self.api = Api(args.user_agent or DEFAULT_UA)
        self.tv_html = build_tv_html()
        self.window = None
        self.started = False
        self.mode = None            # "login" or "tv"
        self.ui_ready = False
        self.channels = []
        self.playing = False
        self.fullscreen = args.fullscreen or bool(self.settings.get("fullscreen", False))
        self.pending_toast = None
        self.autoplay_done = False
        self.last_back_t = 0.0
        self.load_lock = threading.Lock()
        self.loading = False
        self.retry_timer = None
        self.fail_count = 0         # consecutive failed loads, for back-off
        self.auth_fail_count = 0    # consecutive "signed out" replies
        self.limit_count = 0        # consecutive rate-limit blocks
        self.purge = False          # drop the site's stale session before signing in
        self.block_count = 0
        self.block_timer = None
        self.poll_gen = 0           # bumping it stops the session poll thread

    # ---------- window
    def run(self):
        self.window = webview.create_window(
            "PEO Live", html=SPLASH, js_api=Bridge(self), width=1280, height=760,
            min_size=(640, 400), background_color=BG, fullscreen=self.fullscreen,
            text_select=True)
        self.window.events.loaded += self.on_loaded
        webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False
        webview.start(gui="edgechromium", private_mode=False, debug=core.DEBUG, icon=ICON,
                      storage_path=os.path.join(data_dir(), "webview2"),
                      user_agent=args.user_agent)
        for t in (self.retry_timer, self.block_timer):
            if t:
                t.cancel()

    def on_loaded(self):
        if not self.started:
            self.started = True
            self.install_tv_page()
            if not args.user_agent:
                ua = self.eval("navigator.userAgent")
                if ua:
                    self.api.ua = ua
            if self.api.signed_in:
                self.show_tv()
                self.load_channels()
            else:
                self.show_login(purge=False)
            return
        if self.mode == "login":
            self.on_login_loaded()

    def install_tv_page(self):
        """Answer requests for TV_URL with the player page, inside WebView2."""
        from System import Action
        from System.IO import MemoryStream
        from Microsoft.Web.WebView2.Core import CoreWebView2WebResourceContext

        def on_request(sender, e):
            try:
                uri = str(e.Request.Uri).split("#")[0].split("?")[0]
                if uri != TV_URL:
                    return
                e.Response = sender.Environment.CreateWebResourceResponse(
                    MemoryStream(self.tv_html), 200, "OK",
                    "Content-Type: text/html; charset=utf-8\r\nCache-Control: no-store")
            except Exception as ex:
                dbg("serving the player page failed:", ex)

        wv = self.window.native.browser.webview

        def attach():
            cw = wv.CoreWebView2
            cw.AddWebResourceRequestedFilter(TV_URL, CoreWebView2WebResourceContext.Document)
            cw.WebResourceRequested += on_request

        wv.Invoke(Action(attach))

    def eval(self, code):
        try:
            return self.window.evaluate_js(code)
        except Exception as e:
            dbg("js failed:", type(e).__name__, e)
            return None

    def js(self, code):
        """Run code in the player page, if it's the one showing."""
        if self.mode == "tv" and self.ui_ready:
            self.eval(code)

    def toast(self, text, ms=2500):
        self.eval(JS_TOAST % (json.dumps(text), ms))

    def current_host(self):
        try:
            return urlparse(str(self.window.get_current_url() or "")).hostname or ""
        except ValueError:
            return ""

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        self.settings.set("fullscreen", self.fullscreen)   # next start opens the same way
        self.window.toggle_fullscreen()

    # ---------- screens
    def show_tv(self):
        self.mode = "tv"
        self.poll_gen += 1
        if self.block_timer:
            self.block_timer.cancel()
        self.ui_ready = False
        self.playing = False
        self.window.set_title("PEO Live")
        self.window.load_url(TV_URL)

    def show_login(self, purge):
        self.mode = "login"
        self.purge = purge
        self.ui_ready = False
        self.playing = False
        self.window.set_title("PEO Live - sign in to PEO TV")
        self.window.load_url(SIGNIN_URL)
        self.poll_gen += 1
        threading.Thread(target=self.poll_session, args=(self.poll_gen,), daemon=True).start()

    # ---------- sign-in page
    def on_login_loaded(self):
        if not self.current_host().endswith("peomobile.com"):
            return
        if self.purge:
            # The saved login stopped working: drop the site's stale session first.
            self.purge = False
            self.eval(JS_CLEAR_SESSION)
            self.window.clear_cookies()
            time.sleep(0.3)
            self.window.load_url(SIGNIN_URL)
            return
        self.eval(JS_SIGNIN_KEYS)
        if not self.eval(JS_IS_BLOCKED):
            self.block_count = 0
            return
        # Wait before trying again: reloading straight away extends the block.
        delay = BLOCK_RETRY_S[min(self.block_count, len(BLOCK_RETRY_S) - 1)]
        self.block_count += 1
        at = time.strftime("%H:%M", time.localtime(time.time() + delay))
        self.toast("PEO TV is rate-limiting this connection (\"Access Too Fast\").\n"
                   f"Retrying automatically at {at} - please wait, reloading now makes it longer.",
                   delay * 1000)
        self.block_timer = self.timer(delay, self.reload_login)

    def reload_login(self):
        if self.mode == "login":
            self.window.load_url(SIGNIN_URL)

    def poll_session(self, gen):
        """The site keeps its session in localStorage. Take it once it appears."""
        while gen == self.poll_gen:
            time.sleep(1.5)
            if gen != self.poll_gen or self.purge or not self.current_host().endswith("peomobile.com"):
                continue
            raw = self.eval(JS_READ_SESSION)
            if gen != self.poll_gen or not raw:
                continue
            try:
                d = json.loads(raw)
                tokens = json.loads(d["t"]) if d.get("t") else None
            except (ValueError, TypeError):
                continue
            if tokens and tokens.get("accessToken") and tokens.get("refreshToken"):
                user = d.get("u")
                try:
                    user = json.loads(user) if user else None
                except ValueError:
                    pass
                self.on_signed_in(tokens, user)
                return

    def on_signed_in(self, tokens, user_id):
        self.api.set_session(tokens, user_id)
        self.auth_fail_count = 0
        self.pending_toast = "Signed in"
        self.show_tv()
        self.load_channels()

    # ---------- channel list
    def load_channels(self):
        with self.load_lock:
            if self.loading:
                return
            self.loading = True
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            chans, notes = load_live_channels(self.api)
        except AuthError as e:
            self.loading = False
            self.on_auth_failed(str(e))
        except RateLimited as e:
            self.loading = False
            self.on_rate_limited(str(e))
        except Exception as e:
            self.loading = False
            self.on_load_failed(f"{type(e).__name__}: {e}"[:200])
        else:
            self.loading = False
            self.on_channels(chans, notes)

    def timer(self, seconds, fn):
        t = threading.Timer(seconds, fn)
        t.daemon = True
        t.start()
        return t

    def retry_in(self, seconds):
        if self.retry_timer:
            self.retry_timer.cancel()
        self.retry_timer = self.timer(seconds, self.load_channels)

    def push_channels(self):
        if self.ui_ready:
            self.js(f"App.setChannels({json.dumps(self.channels)}, "
                    f"{json.dumps(_num(self.settings.get('last_channel')))}, "
                    f"{json.dumps(self.recent_channels())})")
            self.maybe_autoplay()

    def maybe_autoplay(self):
        if self.autoplay_done or not self.channels or self.playing:
            return
        self.autoplay_done = True
        if not self.settings.get("autoplay", False):
            return
        last = _num(self.settings.get("last_channel"))
        idx = next((i for i, c in enumerate(self.channels) if c["id"] == last), None)
        if idx is not None:
            self.js(f"App.focus({idx}, true); App.play({idx})")

    def recent_channels(self):
        ids = self.settings.get("recent_channels", [])
        if not isinstance(ids, list):
            return []
        return [i for i in ids if isinstance(i, (int, str))][:RECENT_MAX]

    def on_channels(self, chans, notes):
        self.fail_count = self.limit_count = self.auth_fail_count = 0
        self.channels = chans
        self.push_channels()
        if notes and self.ui_ready:
            self.toast("\n".join(notes), 5000)

    def on_auth_failed(self, why):
        dbg("auth failed:", why)
        self.auth_fail_count += 1
        if self.auth_fail_count < 2:
            # Check once more before dropping the saved login: right after boot the
            # network may still be coming up, and its answers can't be trusted yet.
            self.retry_in(10)
            return
        self.auth_fail_count = 0
        self.api.clear()
        self.channels = []
        self.show_login(purge=True)

    def on_load_failed(self, why):
        dbg("load failed:", why)
        delay = min(15 * 2 ** self.fail_count, 600)   # 15 s, 30 s, ... up to 10 min
        self.fail_count += 1
        if self.channels:
            self.toast("Couldn't refresh channels; retrying…")
        else:
            msg = f"Could not load channels ({why}). Retrying in {_fmt_wait(delay)}…"
            self.js(f"App.setStatus({json.dumps(msg)})")
        self.retry_in(delay)

    def on_rate_limited(self, why):
        dbg("rate-limited:", why)
        delay = BLOCK_RETRY_S[min(self.limit_count, len(BLOCK_RETRY_S) - 1)]
        self.limit_count += 1
        msg = f"PEO TV is rate-limiting this connection. Retrying in {_fmt_wait(delay)}…"
        if self.channels:
            self.toast(msg, 6000)
        else:
            self.js(f"App.setStatus({json.dumps(msg)})")
        self.retry_in(delay)

    # ---------- messages from the page
    def on_ui_message(self, typ, data):
        if self.mode != "tv":
            return
        if typ == "ready":
            self.ui_ready = True
            if self.channels:
                self.push_channels()
            elif self.loading:
                self.js("App.setStatus('Loading channels…')")
            if self.pending_toast:
                self.toast(self.pending_toast)
                self.pending_toast = None
        elif typ == "playing":
            self.playing = True
            cid = data.get("id")
            self.settings.set("last_channel", cid)
            recent = [cid] + [r for r in self.recent_channels() if r != cid]
            self.settings.set("recent_channels", recent[:RECENT_MAX])
        elif typ == "stopped":
            self.playing = False

    def menu_action(self, name):
        if name == "refresh":
            self.toast("Refreshing channels…")
            if self.retry_timer:
                self.retry_timer.cancel()
            self.load_channels()
        elif name == "autoplay":
            v = not self.settings.get("autoplay", False)
            self.settings.set("autoplay", v)
            self.toast("Start on last channel: " + ("on" if v else "off"))
        elif name == "signout":
            if self.retry_timer:
                self.retry_timer.cancel()
            self.auth_fail_count = 0
            self.api.clear()
            self.channels = []
            self.show_login(purge=True)
        elif name == "exit":
            self.window.destroy()

    def back_to_quit(self):
        if self.fullscreen:
            self.toggle_fullscreen()
            return
        now = time.monotonic()
        if now - self.last_back_t < 2.0:
            self.window.destroy()
        else:
            self.last_back_t = now
            self.toast("Press Back again to exit")


WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"


def webview2_ready():
    """True if pywebview will use Edge WebView2. Otherwise it would fall back to
    the old IE engine, which can't run this app (and isn't bundled)."""
    try:
        from webview.platforms import winforms
        return winforms.renderer == "edgechromium"
    except Exception as e:   # no .NET Framework, or the IE fallback isn't there
        dbg("WebView2 check failed:", type(e).__name__, e)
        return False


def main():
    import ctypes
    # Lets the installer see that the app is running before it replaces files.
    try:
        main.mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "PEOLiveTV.AppMutex")
    except Exception:
        pass
    dbg("starting", APP_ID, core.__version__)
    if not webview2_ready():
        ctypes.windll.user32.MessageBoxW(
            None,
            "PEO Live TV needs the Microsoft Edge WebView2 Runtime and .NET Framework "
            "4.7.2 or later, and one of them wasn't found.\n\n"
            f"Install the WebView2 Runtime from:\n{WEBVIEW2_URL}\n\n"
            "then start PEO Live TV again.",
            "PEO Live TV", 0x10)
        sys.exit(1)
    DesktopApp().run()


if __name__ == "__main__":
    main()
