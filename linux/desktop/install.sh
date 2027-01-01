#!/bin/bash
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# install.sh            (run ON the machine that is to be seen and driven: Ubuntu with GNOME on Wayland, a logged-in desktop)
# Sets up an Ubuntu GNOME-on-Wayland machine for the Aetherion Linux computer-use driver.
# Idempotent: every step checks current state first. Needs sudo once for packages and services.
#   1 packages: ydotool, tesseract-ocr, ffmpeg, python3-scipy / numpy / pil / dbus / gi / gst-1.0, PipeWire GStreamer plugins
#   2 the input service (ydotoold on /run/aetherion-computer-use/ydotool.sock, owned by this user)
#   3 the stored answer that lets the driver take screenshots; the desktop extension (capture orb + window bridge), enabled
#   install.sh --headless  for a machine with NO monitor attached: also gives it a 1920x1080 screen at every boot (headless_display.py)
#   4 ~/.local/lib/aetherion-computer-use -> this tool folder, ~/.local/bin/aetherion-computer-use -> its launcher
# A NEW extension is only loaded by the desktop at the next login: the script says so; with automatic login, `install.sh --relogin` restarts the
# login manager so the desktop comes back by itself (everything open on that desktop closes; ssh jobs are not touched).
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P); TOOL=$(dirname "$HERE"); UIDN=$(id -u); GIDN=$(id -g); EXT=aetherion-capture-orb@aetherion.local
need=(); for p in ydotool tesseract-ocr ffmpeg python3-scipy python3-numpy python3-pil python3-dbus python3-gi python3-gst-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-good; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
[ ${#need[@]} -eq 0 ] || { echo "installing: ${need[*]}"; sudo apt-get install -y "${need[@]}" >/dev/null || { echo "INSTALL-FAILED packages"; exit 1; }; }
U=/etc/systemd/system/aetherion-computer-use-input.service
want=$(sed "s/@UID@/$UIDN/; s/@GID@/$GIDN/" "$HERE/aetherion-computer-use-input.service")
[ "$(cat $U 2>/dev/null)" = "$want" ] || { echo "$want" | sudo tee $U >/dev/null; sudo systemctl daemon-reload; sudo systemctl enable aetherion-computer-use-input.service >/dev/null 2>&1; sudo systemctl restart aetherion-computer-use-input.service; }
sudo systemctl is-active --quiet aetherion-computer-use-input.service || sudo systemctl start aetherion-computer-use-input.service
for i in 1 2 3 4 5 6 7 8 9 10; do [ -S /run/aetherion-computer-use/ydotool.sock ] && break; sleep 0.5; done   # the service creates it a moment after it starts
[ -S /run/aetherion-computer-use/ydotool.sock ] || { echo "INSTALL-FAILED no input socket"; exit 1; }
if [ "${1:-}" = --headless ]; then   # a machine with no monitor: see headless_display.py. Sets the service up, runs it now, restarts the login manager.
  H=/etc/systemd/system/aetherion-headless-display.service; sed "s#@TOOL@#$TOOL#" "$HERE/aetherion-headless-display.service" | sudo tee $H >/dev/null
  sudo systemctl daemon-reload; sudo systemctl enable aetherion-headless-display.service >/dev/null 2>&1; sudo systemctl restart aetherion-headless-display.service
  sudo systemctl status aetherion-headless-display.service --no-pager 2>/dev/null | tail -1 | sed 's/^.*python3\[[0-9]*\]: //'
  set -- --relogin
fi
D=$HOME/.local/share/gnome-shell/extensions/$EXT; mkdir -p "$D"; new=0
for f in "$HERE"/extension/*; do cmp -s "$f" "$D/$(basename "$f")" || { cp "$f" "$D/"; new=1; }; done
mkdir -p ~/.local/lib ~/.local/bin; ln -sfn "$TOOL" ~/.local/lib/aetherion-computer-use; ln -sfn "$TOOL/launcher.py" ~/.local/bin/aetherion-computer-use
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$UIDN/bus
# pre-authorize screenshot portal access so headless/automated captures do not prompt
PS=(gdbus call --session --dest org.freedesktop.impl.portal.PermissionStore --object-path /org/freedesktop/impl/portal/PermissionStore --method)
"${PS[@]}" org.freedesktop.impl.portal.PermissionStore.Lookup screenshot screenshot 2>/dev/null | grep -q "'yes'" || "${PS[@]}" org.freedesktop.impl.portal.PermissionStore.SetPermission screenshot true screenshot "" "['yes']" >/dev/null
gnome-extensions enable $EXT 2>/dev/null
state=$(gnome-extensions info $EXT 2>/dev/null | sed -n 's/^ *State: *//p'); [ -n "$state" ] || state="not seen by the desktop yet"
echo "extension: $state$([ $new = 1 ] && echo ' (files updated)')"
if [ "$state" != ACTIVE ] || [ $new = 1 ] || [ "${1:-}" = --relogin ]; then
  if [ "${1:-}" = --relogin ]; then
    s=$(loginctl list-sessions --no-legend | awk '$4!="-" && $3==ENVIRON["USER"] {print $1; exit}'); s=${s:-none}
    gsettings set org.gnome.shell enabled-extensions "$(gsettings get org.gnome.shell enabled-extensions | python3 -c "import sys,ast; l=ast.literal_eval(sys.stdin.read().replace('@as ','')); l=l if '$EXT' in l else l+['$EXT']; print(l)")"
    grep -qi '^AutomaticLoginEnable *= *true' /etc/gdm3/custom.conf 2>/dev/null || { echo "this machine has no automatic login: log out and in at its screen instead"; exit 1; }
    # restart the login manager so automatic login brings the session straight back
    echo "restarting the login manager (desktop session $s ends and comes back by automatic login)"; sudo systemctl restart gdm3
  else echo "NEEDS A NEW LOGIN on this machine's desktop to load the extension (or run: install.sh --relogin)"; fi
else echo "COMPUTER-USE-MACHINE-OK"; fi
