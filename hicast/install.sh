#!/usr/bin/env bash
# Install hicast for the current user (files in ~/.local), optionally installing apt dependencies.
# Usage: ./install.sh [--no-apt] [--uninstall]
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
APP_DIR="$PREFIX/share/hicast"
BIN="$PREFIX/bin/hicast"
DESKTOP="$PREFIX/share/applications/hicast.desktop"
ICON="$PREFIX/share/icons/hicolor/scalable/apps/hicast.svg"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -rf "$APP_DIR" "$BIN" "$DESKTOP" "$ICON"
    echo "hicast removed (settings stay in ~/.config/hicast)."
    exit 0
fi

if [[ "${1:-}" != "--no-apt" ]]; then
    echo ">> Installing system packages (sudo)…"
    mapfile -t PKGS < <(grep -vE '^\s*(#|$)' "$SRC/apt-packages.txt")
    # The VA driver is optional and Intel-only; do not fail if it is unavailable.
    REQUIRED=(); OPTIONAL=()
    for p in "${PKGS[@]}"; do
        if [[ "$p" == intel-media-va-driver* ]]; then OPTIONAL+=("$p"); else REQUIRED+=("$p"); fi
    done
    sudo apt-get update
    sudo apt-get install -y "${REQUIRED[@]}"
    sudo apt-get install -y "${OPTIONAL[@]}" || echo "(optional VA-API driver not installed)"
    # gstreamer1.0-fdkaac is not needed: hicast calls libfdk-aac directly for AAC-ELD.
fi

echo ">> Installing to $APP_DIR"
mkdir -p "$APP_DIR" "$(dirname "$BIN")" "$(dirname "$DESKTOP")"
rm -rf "$APP_DIR/hicast"
cp -r "$SRC/hicast" "$APP_DIR/"
find "$APP_DIR" -name '__pycache__' -prune -exec rm -rf {} +
cat > "$BIN" <<LAUNCH
#!/bin/sh
exec env PYTHONPATH="$APP_DIR\${PYTHONPATH:+:\$PYTHONPATH}" python3 -m hicast "\$@"
LAUNCH
chmod +x "$BIN"
sed -e "s|^Exec=hicast|Exec=$BIN|" -e "s|^Icon=hicast|Icon=$ICON|" "$SRC/data/hicast.desktop" > "$DESKTOP"
install -D -m 0644 "$SRC/hicast/icons/hicast.svg" "$ICON"
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$PREFIX/share/icons/hicolor" || true
command -v update-desktop-database >/dev/null && update-desktop-database "$(dirname "$DESKTOP")" || true

echo ">> Checking GStreamer elements"
missing=0
for e in pipewiresrc x264enc h264parse appsink pulsesrc videoconvert videoscale videorate; do
    gst-inspect-1.0 "$e" >/dev/null 2>&1 || { echo "   missing: $e"; missing=1; }
done
python3 -c "import ctypes; ctypes.CDLL('libfdk-aac.so.2')" 2>/dev/null || { echo "   missing: libfdk-aac2 (audio disabled)"; }
[[ $missing == 0 ]] && echo "   all required elements present"

case ":$PATH:" in *":$PREFIX/bin:"*) ;; *) echo "NOTE: add $PREFIX/bin to your PATH";; esac
echo "Done. Run 'hicast' (GUI) or 'hicast --list'."
