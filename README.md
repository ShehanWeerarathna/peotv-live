# PEO Live TV

A TV-remote app for [peomobile.com](https://peomobile.com) that skips the
site's browse → preview → *Open player* → *Go live* routine. It shows **only
the live channels your package includes** (premium "crown" channels are left
out) and plays them straight away in a built-in player.

Python + PyQt6 WebEngine, for Plasma Bigscreen or any TV-style Linux box.
There is also a [Windows desktop build](#windows) with an installer, and a
native Android TV app in its own repo,
[peotv-live-androidtv](https://github.com/ShehanWeerarathna/peotv-live-androidtv).

## Install

```sh
sudo apt install python3-pyqt6.qtwebengine
sudo ./install.sh          # system-wide; or ./install.sh for current user only
```

## First run

The app opens the real peomobile.com sign-in page. Move the cursor with the
D-pad and press OK to click. When a text field is focused, type normally and
press Back to leave it. As soon as you are signed in, the app takes the
session from the page and switches to the channel grid. You only do this
once: the session is saved and refreshed automatically.

## Remote controls

| Where | Button | Action |
|---|---|---|
| Grid | Arrows | Move between channels |
| Grid | OK | Play |
| Grid | Ch+/Ch− (PgUp/PgDn) | Previous / next channel |
| Grid | Digits | Jump to channel number |
| Player | Up/Down, Ch+/Ch− | Zap to previous / next channel |
| Player | Digits | Tune channel number |
| Player | OK (or `i`) | Show channel info and jump to the live edge |
| Player | Back | Back to the grid |
| Grid | Back ×2 | Quit |
| Anywhere | Menu / F1 | *Stretch picture* (while playing), Refresh list, *Start on last channel*, Sign out, Exit |

**Stretch picture:** some channels (e.g. Ada Derana 24) send a 16:9 picture
squeezed to about 4:3, with black bars at the sides. While such a channel is
playing, choose *Stretch picture* in the menu to fill the width again. The
app remembers the setting for each channel.

## How it works

* **Sign-in:** peomobile.com keeps its session as tokens in localStorage
  (`derana-plus-auth-tokens`), not in cookies. After you sign in, the app reads
  them from the page and saves them to `~/.local/share/peotv-live/auth.json`
  (mode 600). It refreshes them through `auth.peotv.lk/auth/v2/token`. If the
  PEO TV API itself rejects the refresh (a JSON error reply) twice, 10 s
  apart, the sign-in page opens again. An error page from a captive portal,
  router or proxy while the network is still coming up doesn't sign you out.
* **Channel list:** comes from the *Channels* screen (`screen.peotv.lk`).
  Every live channel shows the site's red LIVE badge. A scheduled live event
  shows LIVE only between its start and end times, so the app applies the
  same rule.
* **Premium/crown filter:** uses the site's own rule. A channel gets a crown
  when its `freeClientPackage` list doesn't contain your `currentPackage`, and
  no media or add-on entitlement covers it
  (`payment.peotv.lk/api/payment/user/<id>/details`). Crowned channels are
  hidden. Channels flagged `drmEnabled` are hidden too.
* **Playback:** stream URLs come from `content.peotv.lk/api/content-details`.
  They are plain HLS and are played with [hls.js](https://github.com/video-dev/hls.js)
  (vendored in `ui/`, Apache-2.0). The player starts at the live edge and
  jumps back to it after a stall. If the stream breaks, it retries with
  back-off. The stream CDN only accepts browser requests from the
  `https://peomobile.com` origin, so the player page is loaded with that base
  URL.
* **Rate limits:** the site's firewall (SafeLine) blocks an IP that sends
  requests too fast, with an "Access Forbidden / Blocked for Access Too Fast"
  page. The app recognises that page and waits before retrying (5, 10, 20,
  then 30 min) instead of reloading. A firewall 403 is never treated as a
  rejected login. Channel details are fetched two at a time, and failed
  channel loads back off from 15 s up to 10 min.
* **Background loading (Linux):** API calls run in a short-lived child process
  (`peotv-live --fetch-json`). Python networking in a thread next to Qt
  WebEngine stalled and crashed.
* **Code layout:** `peolive_core.py` holds the shared backend (sign-in tokens,
  channel list, premium filter). `peotv-live.py` is the Qt front end (Linux)
  and `peolive_win.py` is the WebView2 front end (Windows). Both use the same
  player page, `ui/app.html`.

## Options

```
--windowed            don't start fullscreen
--gpu safe|full|off   safe (default): GPU rendering, software video decode
--user-agent UA       override User-Agent
--list                print the playable channels for the saved login and exit
```

`PEOLIVE_DEBUG=1` logs API decisions (premium / DRM skips) and page console
output to stderr.

## Windows

A desktop build for Windows 10/11 (x64), including Windows 10 LTSC, with a
standard installer.

**Requirements**

* Microsoft Edge **WebView2 Runtime**. It's built into Windows 11. On
  Windows 10 / LTSC, install it from
  <https://go.microsoft.com/fwlink/p/?LinkId=2124703> if it isn't there yet.
* **.NET Framework 4.7.2** or later. Windows 10 LTSC 2019 and 2021 include it;
  LTSB 2016 needs an update to 4.8.

The installer checks for both and tells you if one is missing. On an "N"
edition of Windows (no media components), install the Media Feature Pack if
channels list but video won't play.

**Install:** run `PEO-Live-TV-Setup-<version>.exe`. By default it installs for
the current user only, so no admin rights are needed. It can also install for
all users. It adds a Start menu entry, and a desktop icon if you choose. The
installer isn't code-signed, so Windows SmartScreen may show "Windows protected
your PC": choose *More info → Run anyway*.

**First run:** the PEO TV sign-in page opens in the app window. Sign in with
mouse and keyboard as usual; the app switches to the channel grid by itself.

**Controls**

| Key / mouse | Action |
|---|---|
| Arrows, Enter | Move, play |
| PgUp / PgDn | Previous / next channel |
| Digits | Tune channel number |
| Esc / Backspace | Back to the grid; on the grid, leave full screen, or press twice to quit |
| F1, right-click, ☰ button | Menu: *Stretch picture* (while playing), Refresh, *Start on last channel*, Full screen, Sign out, Exit |
| F11, `f`, double-click video | Toggle full screen (remembered for next start) |
| Click a channel | Play it; move the mouse during playback for on-screen buttons |

Remote controls that send these keys (or media/channel keys) also work.

**Data:** `%LOCALAPPDATA%\peotv-live` (login, settings, browser data). The
uninstaller asks whether to delete it. Start the app with `--debug` to write
`debug.log` there.

**Why WebView2:** the Qt WebEngine builds available on Windows (pip/PyPI)
come without the H.264/AAC codecs that PEO TV streams use, so video wouldn't
play. Edge WebView2 has them, with hardware decoding. `peolive_win.py` serves
the same `ui/app.html` player at a `peomobile.com` address inside WebView2,
without fetching it from the network, so the stream CDN accepts its requests,
just as in the Qt build.

### Building the installer

On a Windows PC with Python 3.10+ (64-bit) and
[Inno Setup 6](https://jrsoftware.org/isinfo.php) (`winget install JRSoftware.InnoSetup`):

```powershell
powershell -ExecutionPolicy Bypass -File windows\build.ps1
```

This creates `build\venv`, installs `windows\requirements.txt` (pywebview,
PyInstaller), and writes:

* `dist\PEOLiveTV\` — the app folder (portable; run `PEOLiveTV.exe`)
* `dist\PEO-Live-TV-Setup-<version>.exe` — the installer

The version comes from `__version__` in `peolive_core.py`. Use `-SkipInstaller`
to build only the app folder.
