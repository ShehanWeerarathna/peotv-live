# PEO Live TV

A TV-remote app for [peomobile.com](https://peomobile.com) that skips the
site's browse → preview → *Open player* → *Go live* routine. It shows **only
the live channels your package includes** (premium "crown" channels are left
out) and plays them straight away in a built-in player.

Python + PyQt6 WebEngine, for Plasma Bigscreen or any TV-style Linux box.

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
| Anywhere | Menu / F1 | Refresh list, *Start on last channel*, Sign out, Exit |

## How it works

* **Sign-in:** peomobile.com keeps its session as tokens in localStorage
  (`derana-plus-auth-tokens`), not in cookies. After you sign in, the app reads
  them from the page and saves them to `~/.local/share/peotv-live/auth.json`
  (mode 600). It refreshes them through `auth.peotv.lk/auth/v2/token`. If the
  refresh is rejected, the sign-in page opens again.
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
* **Background loading:** API calls run in a short-lived child process
  (`peotv-live --fetch-json`). Python networking in a thread next to Qt
  WebEngine stalled and crashed.

## Options

```
--windowed            don't start fullscreen
--gpu safe|full|off   safe (default): GPU rendering, software video decode
--user-agent UA       override User-Agent
--list                print the playable channels for the saved login and exit
```

`PEOLIVE_DEBUG=1` logs API decisions (premium / DRM skips) and page console
output to stderr.
