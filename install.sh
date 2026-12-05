#!/bin/sh
# Install PEO Live TV.
#   sudo ./install.sh  -> system-wide (/opt, /usr/local/bin, /usr/share)
#   ./install.sh       -> current user only (~/.local)
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
if [ "$(id -u)" = 0 ]; then
  APPDIR=/opt/peotv-live; BIN=/usr/local/bin; SHARE=/usr/share
else
  APPDIR="$HOME/.local/share/peotv-live/app"; BIN="$HOME/.local/bin"; SHARE="$HOME/.local/share"
fi
install -Dm755 "$DIR/peotv-live.py" "$APPDIR/peotv-live.py"
install -Dm644 "$DIR/peolive_core.py" "$APPDIR/peolive_core.py"
install -Dm644 "$DIR/ui/app.html" "$APPDIR/ui/app.html"
install -Dm644 "$DIR/ui/hls.min.js" "$APPDIR/ui/hls.min.js"
mkdir -p "$BIN"
printf '#!/bin/sh\nexec python3 "%s/peotv-live.py" "$@"\n' "$APPDIR" > "$BIN/peotv-live"
chmod 755 "$BIN/peotv-live"
for s in 48 64 128 256 512; do
  install -Dm644 "$DIR/icons/peotv-live-$s.png" "$SHARE/icons/hicolor/${s}x${s}/apps/peotv-live.png"
done
mkdir -p "$SHARE/applications"
sed "s|^Exec=.*|Exec=$BIN/peotv-live|" "$DIR/peotv-live.desktop" > "$SHARE/applications/peotv-live.desktop"
command -v update-desktop-database >/dev/null && update-desktop-database "$SHARE/applications" 2>/dev/null || true
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -f "$SHARE/icons/hicolor" 2>/dev/null || true
python3 -c "import PyQt6.QtWebEngineWidgets" 2>/dev/null || cat <<MSG
WARNING: PyQt6 WebEngine can't be imported.
  KDE neon/Ubuntu: sudo apt install python3-pyqt6.qtwebengine
MSG
echo "Installed. Launch 'PEO Live TV' from the launcher or run: peotv-live"
