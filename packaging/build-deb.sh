#!/bin/sh
# Builds dist/wispcam_<version>_all.deb from this source tree. No root needed.
#
#   packaging/build-deb.sh
#   sudo apt install ./dist/wispcam_<version>_all.deb
set -eu
cd "$(dirname "$0")/.."
VERSION=$(python3 -c 'import wispcam_common; print(wispcam_common.VERSION)')
P=packaging
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
umask 022

d() { install -d "$STAGE/$1"; }
f() { install -m "$1" "$2" "$STAGE/$3"; }

d DEBIAN; d usr/bin; d usr/share/wispcam/static; d usr/libexec/wispcam; d usr/lib/systemd/user
d usr/lib/modprobe.d; d usr/lib/modules-load.d; d usr/lib/udev/rules.d; d usr/share/applications; d usr/share/polkit-1/actions
d usr/share/doc/wispcam

for py in wispcam.py wispcam_link.py wispcam_common.py wispcam_browser.py wispcam_window.py; do
    f 644 "$py" usr/share/wispcam/
done
f 644 static/index.html usr/share/wispcam/static/
f 755 $P/wispcam usr/bin/wispcam
f 755 $P/setup-webcam usr/libexec/wispcam/setup-webcam
f 644 $P/wispcam.service usr/lib/systemd/user/wispcam.service
f 644 $P/modprobe.conf usr/lib/modprobe.d/wispcam.conf
f 644 $P/modules-load.conf usr/lib/modules-load.d/wispcam.conf
f 644 $P/70-wispcam.rules usr/lib/udev/rules.d/70-wispcam.rules
f 644 $P/com.fishersghoststudios.WispCam.desktop usr/share/applications/
f 644 $P/com.fishersghoststudios.WispCam.policy usr/share/polkit-1/actions/
for s in 48 64 128 256 512; do
    d "usr/share/icons/hicolor/${s}x${s}/apps"
    f 644 "$P/icons/$s.png" "usr/share/icons/hicolor/${s}x${s}/apps/com.fishersghoststudios.WispCam.png"
done
f 644 $P/copyright usr/share/doc/wispcam/copyright
f 644 README.md usr/share/doc/wispcam/README.md
f 644 PROTOCOL.md usr/share/doc/wispcam/PROTOCOL.md

SIZE=$(du -sk --exclude=DEBIAN "$STAGE" | cut -f1)
sed "s/@VERSION@/$VERSION/; s/@SIZE@/$SIZE/" $P/control > "$STAGE/DEBIAN/control"
chmod 644 "$STAGE/DEBIAN/control"
f 755 $P/postinst DEBIAN/postinst
f 755 $P/prerm DEBIAN/prerm
(cd "$STAGE" && find usr -type f -exec md5sum {} + | sort -k2) > "$STAGE/DEBIAN/md5sums"
chmod 644 "$STAGE/DEBIAN/md5sums"

mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "dist/wispcam_${VERSION}_all.deb" >/dev/null
echo "dist/wispcam_${VERSION}_all.deb"
