#!/usr/bin/env bash
set -euo pipefail

UUID="fan-power-control@local"
HELPER_DST="/usr/local/libexec/fan-power-ctl"
APP_DST="/usr/local/bin/thinkfan-app"
APP_ICON_SHARE="/usr/local/share/thinkfan"
HICOLOR_APP_ICON="/usr/local/share/icons/hicolor/scalable/apps/thinkfan.svg"
DESKTOP_DST="/usr/local/share/applications/org.local.ThinkFan.desktop"
POLICY_DST="/usr/share/polkit-1/actions/org.local.fanpowerctl.policy"
RULES_DST="/etc/polkit-1/rules.d/50-fan-power-ctl.rules"
MODPROBE_DST="/etc/modprobe.d/thinkpad-fan-control.conf"
SERVICE_DST="/etc/systemd/system/fan-power-sampler.service"
FOLLOW_SERVICE_DST="/etc/systemd/system/fan-power-follow.service"

TARGET_USER="${SUDO_USER:-${USER:-$(id -un)}}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6 || true)"
if [[ -z "$TARGET_HOME" || "$TARGET_HOME" == "/" || ! -d "$TARGET_HOME" ]]; then
    echo "Refusing to uninstall user files: invalid home directory '$TARGET_HOME'." >&2
    exit 1
fi

uid="$(id -u "$TARGET_USER")"
runtime_dir="/run/user/$uid"
run_as=()
if [[ "$(id -u)" -eq 0 && "$TARGET_USER" != "root" ]]; then
    run_as=(sudo -H -u "$TARGET_USER" env "XDG_RUNTIME_DIR=$runtime_dir" "DBUS_SESSION_BUS_ADDRESS=unix:path=$runtime_dir/bus")
fi

if [[ -S "$runtime_dir/bus" ]]; then
    "${run_as[@]}" systemctl --user stop thinkfan.service fan-power-tray.service 2>/dev/null || true
    "${run_as[@]}" gnome-extensions disable "$UUID" 2>/dev/null || true
fi

# Remove user files dropped to $TARGET_USER (never rm -rf inside $HOME as root).
if [[ "$(id -u)" -eq 0 && "$TARGET_USER" != "root" ]]; then
    sudo -H -u "$TARGET_USER" -- bash -euo pipefail -c '
        rm -rf "$1/.local/share/gnome-shell/extensions/fan-power-control@local"
        rm -f "$1/.local/share/applications/org.local.ThinkFan.desktop" \
              "$1/.local/share/applications/thinkfan.desktop" \
              "$1/.local/bin/thinkfan-app" \
              "$1/.local/share/icons/hicolor/scalable/apps/thinkfan.svg"
    ' -- "$TARGET_HOME"
else
    rm -rf "$TARGET_HOME/.local/share/gnome-shell/extensions/$UUID"
    rm -f "$TARGET_HOME/.local/share/applications/org.local.ThinkFan.desktop" \
          "$TARGET_HOME/.local/share/applications/thinkfan.desktop" \
          "$TARGET_HOME/.local/bin/thinkfan-app" \
          "$TARGET_HOME/.local/share/icons/hicolor/scalable/apps/thinkfan.svg"
fi
echo "Removed user extension and local ThinkFan shortcuts for $TARGET_USER."

if [[ "$(id -u)" -eq 0 ]]; then
    systemctl disable --now fan-power-follow.service fan-power-sampler.service 2>/dev/null || true
    if [[ -x "$HELPER_DST" ]]; then
        "$HELPER_DST" set-fan auto >/dev/null 2>&1 || true
        "$HELPER_DST" set-power preset balanced >/dev/null 2>&1 || true
    fi
    rm -f "$HELPER_DST" "$APP_DST" "$HICOLOR_APP_ICON" "$DESKTOP_DST" "$POLICY_DST" "$RULES_DST" "$MODPROBE_DST" "$SERVICE_DST" "$FOLLOW_SERVICE_DST"
    rm -rf "$APP_ICON_SHARE" /run/fan-power-ctl /var/lib/fan-power-ctl
    if [[ -f /etc/throttled.conf.fan-power-ctl.bak ]]; then
        echo "Note: original /etc/throttled.conf backup preserved at /etc/throttled.conf.fan-power-ctl.bak (restore manually if desired)."
    fi
    systemctl daemon-reload 2>/dev/null || true
    command -v update-desktop-database >/dev/null && update-desktop-database /usr/local/share/applications 2>/dev/null || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t -f /usr/local/share/icons/hicolor 2>/dev/null || true
    echo "Removed system ThinkFan app, helper, sampler and follow services, Polkit files, and modprobe drop-in."
else
    echo "Run with sudo as well to remove system files ($APP_DST, $HELPER_DST, Polkit, systemd unit)."
fi
