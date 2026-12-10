#!/usr/bin/env bash
# Build dist/hicast_<version>_all.deb from this source tree (needs dpkg-deb only).
set -euo pipefail
umask 022

SRC="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(sed -nE 's/^__version__ = "([^"]+)"/\1/p' "$SRC/hicast/__init__.py")"
PKG=hicast
OUT="$SRC/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

ROOT="$STAGE/${PKG}_${VERSION}_all"
install -d "$ROOT/DEBIAN" "$ROOT/usr/bin" "$ROOT/usr/share/$PKG" "$ROOT/usr/share/applications" \
           "$ROOT/usr/share/doc/$PKG" "$ROOT/usr/share/man/man1"

# application code (pure Python, imported from /usr/share/hicast)
cp -r "$SRC/hicast" "$ROOT/usr/share/$PKG/"
find "$ROOT/usr/share/$PKG" -name '__pycache__' -prune -exec rm -rf {} +
find "$ROOT/usr/share/$PKG" -type f -exec chmod 0644 {} +
install -m 0755 "$SRC/tools/fake_receiver.py" "$ROOT/usr/share/$PKG/fake_receiver.py"

cat > "$ROOT/usr/bin/hicast" <<'LAUNCH'
#!/bin/sh
# hicast launcher (Debian package)
exec env PYTHONPATH="/usr/share/hicast${PYTHONPATH:+:$PYTHONPATH}" python3 -m hicast "$@"
LAUNCH
chmod 0755 "$ROOT/usr/bin/hicast"

sed "s|^Exec=hicast|Exec=/usr/bin/hicast|" "$SRC/data/hicast.desktop" > "$ROOT/usr/share/applications/hicast.desktop"
chmod 0644 "$ROOT/usr/share/applications/hicast.desktop"
install -D -m 0644 "$SRC/hicast/icons/hicast.svg" "$ROOT/usr/share/icons/hicolor/scalable/apps/hicast.svg"

gzip -9n -c "$SRC/README.md" > "$ROOT/usr/share/doc/$PKG/README.md.gz"
cat > "$ROOT/usr/share/doc/$PKG/copyright" <<COPY
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: hicast
Source: https://github.com/gaybullayevumid/screen-share

Files: *
Copyright: 2026 gaybullayevumid
License: unspecified
 No license has been chosen yet; all rights reserved by the author.
COPY
printf '%s (%s) unstable; urgency=medium\n\n  * Release %s.\n\n -- gaybullayevumid <gaybullayevumid@users.noreply.github.com>  %s\n' \
    "$PKG" "$VERSION" "$VERSION" "$(date -R)" | gzip -9n > "$ROOT/usr/share/doc/$PKG/changelog.gz"

cat > "$STAGE/hicast.1" <<MAN
.TH HICAST 1 "$(date +%Y-%m-%d)" "hicast $VERSION" "User Commands"
.SH NAME
hicast \- mirror the screen to Hisense / EShare receivers
.SH SYNOPSIS
.B hicast
[\fB\-\-list\fR | \fB\-\-connect\fR \fIIP|NAME|CODE\fR] [\fIoptions\fR]
.SH DESCRIPTION
Without arguments hicast opens a GTK window with a receiver list and a system tray icon.
\fB\-\-list\fR discovers receivers; \fB\-\-connect\fR mirrors the screen and audio to one.
Run \fBhicast \-\-help\fR for all options (quality, bitrate, touch control, test pattern).
.SH FILES
~/.config/hicast/settings.json, ~/.config/hicast/portal_restore_token*
.SH SEE ALSO
/usr/share/doc/hicast/README.md.gz
MAN
gzip -9n -c "$STAGE/hicast.1" > "$ROOT/usr/share/man/man1/hicast.1.gz"

# normalise permissions (lintian: 0755 dirs, 0644 files, 0755 executables)
find "$ROOT/usr" -type d -exec chmod 0755 {} +
find "$ROOT/usr" -type f -exec chmod 0644 {} +
chmod 0755 "$ROOT/usr/bin/hicast" "$ROOT/usr/share/$PKG/fake_receiver.py"

SIZE_KB="$(du -sk "$ROOT/usr" | cut -f1)"
cat > "$ROOT/DEBIAN/control" <<CTRL
Package: $PKG
Version: $VERSION
Section: video
Priority: optional
Architecture: all
Installed-Size: $SIZE_KB
Maintainer: gaybullayevumid <gaybullayevumid@users.noreply.github.com>
Homepage: https://github.com/gaybullayevumid/screen-share
Depends: python3 (>= 3.10), python3-gi, gir1.2-gtk-4.0, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad, gstreamer1.0-plugins-ugly, gstreamer1.0-pipewire, gstreamer1.0-pulseaudio, xdg-desktop-portal
Recommends: libfdk-aac2, xdg-desktop-portal-gnome | xdg-desktop-portal-backend, pulseaudio-utils, gnome-shell-extension-appindicator
Suggests: intel-media-va-driver-non-free
Description: screen mirroring to Hisense / EShare receivers
 hicast mirrors the desktop (video and system audio) to Hisense smart boards
 and TVs running the Hi投屏 / EShare receiver, with touch-back control from
 the board, a GTK4 window, a system tray icon and a command-line mode.
 .
 Audio needs libfdk-aac2 (Ubuntu "multiverse"); without it video still works.
CTRL

mkdir -p "$OUT"
dpkg-deb --root-owner-group --build "$ROOT" "$OUT/${PKG}_${VERSION}_all.deb" >/dev/null
echo "$OUT/${PKG}_${VERSION}_all.deb"
