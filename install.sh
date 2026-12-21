#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
UUID="fan-power-control@local"
SRC_EXT="$REPO_DIR/extension/$UUID"
HELPER_DST="/usr/local/libexec/fan-power-ctl"
APP_DST="/usr/local/bin/thinkfan-app"
APP_ICON_SHARE="/usr/local/share/thinkfan/icons"
HICOLOR_APP_ICON="/usr/local/share/icons/hicolor/scalable/apps/thinkfan.svg"
DESKTOP_DST="/usr/local/share/applications/org.local.ThinkFan.desktop"
POLICY_DST="/usr/share/polkit-1/actions/org.local.fanpowerctl.policy"
RULES_DST="/etc/polkit-1/rules.d/50-fan-power-ctl.rules"
MODPROBE_DST="/etc/modprobe.d/thinkpad-fan-control.conf"
SERVICE_DST="/etc/systemd/system/fan-power-sampler.service"
FOLLOW_SERVICE_DST="/etc/systemd/system/fan-power-follow.service"

USER_ONLY=0
SKIP_POLKIT_RULE=0

for arg in "$@"; do
    case "$arg" in
        --user-only) USER_ONLY=1 ;;
        --prompt-auth) SKIP_POLKIT_RULE=1 ;;
        -h|--help)
            cat <<EOF
Usage: $0 [--user-only] [--prompt-auth]

  --user-only    Install ThinkFan desktop entry + GNOME Shell extension into ~/.local only (read-only until system install).
  --prompt-auth  Skip installing the passwordless sudo/wheel Polkit rule (require auth_admin_keep via pkexec).
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

command -v glib-compile-schemas >/dev/null || { echo "Missing required tool: glib-compile-schemas" >&2; exit 1; }
command -v python3 >/dev/null || { echo "Missing required tool: python3" >&2; exit 1; }

TARGET_USER="${SUDO_USER:-${USER:-$(id -un)}}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6 || true)"
if [[ -z "$TARGET_HOME" || "$TARGET_HOME" == "/" || ! -d "$TARGET_HOME" ]]; then
    echo "Refusing to install: invalid home directory '$TARGET_HOME' for user '$TARGET_USER'." >&2
    exit 1
fi

run_as_user() {
    if [[ "$(id -u)" -eq 0 && "$TARGET_USER" != "root" ]]; then
        sudo -H -u "$TARGET_USER" -- "$@"
    else
        "$@"
    fi
}

install_user_files() {
    local ext_dst="$TARGET_HOME/.local/share/gnome-shell/extensions/$UUID"
    run_as_user bash -euo pipefail -c '
        ext_dst="$1"
        src_ext="$2"
        repo_dir="$3"
        user_only="$4"
        target_home="$5"

        mkdir -p "$ext_dst"
        rm -rf "$ext_dst/icons" "$ext_dst/schemas" "$ext_dst/helper" "$ext_dst/install-source.txt"
        cp -a "$src_ext/." "$ext_dst/"
        mkdir -p "$ext_dst/helper"
        install -m 0755 "$repo_dir/backend/fan-power-ctl.py" "$ext_dst/helper/fan-power-ctl.py"
        printf "%s\n" "$repo_dir" > "$ext_dst/install-source.txt"
        glib-compile-schemas "$ext_dst/schemas"

        if [[ "$user_only" -eq 1 ]]; then
            mkdir -p "$target_home/.local/bin" \
                     "$target_home/.local/share/applications" \
                     "$target_home/.local/share/icons/hicolor/scalable/apps"
            ln -sfn "$repo_dir/app/thinkfan.py" "$target_home/.local/bin/thinkfan-app"
            cp -f "$repo_dir/icons/thinkfan.svg" "$target_home/.local/share/icons/hicolor/scalable/apps/thinkfan.svg"
            sed "s|Exec=/usr/local/bin/thinkfan-app|Exec=$target_home/.local/bin/thinkfan-app|" \
                "$repo_dir/desktop/org.local.ThinkFan.desktop" \
                > "$target_home/.local/share/applications/org.local.ThinkFan.desktop"
            command -v update-desktop-database >/dev/null && update-desktop-database "$target_home/.local/share/applications" 2>/dev/null || true
        else
            # Remove any user-only override desktop entry so the system entry is canonical.
            rm -f "$target_home/.local/share/applications/org.local.ThinkFan.desktop" \
                  "$target_home/.local/share/applications/thinkfan.desktop" \
                  "$target_home/.local/bin/thinkfan-app"
        fi
    ' -- "$ext_dst" "$SRC_EXT" "$REPO_DIR" "$USER_ONLY" "$TARGET_HOME"
    echo "Installed GNOME Shell extension to $ext_dst"
}

install_system_files() {
    command -v pkexec >/dev/null || { echo "Missing required tool: pkexec" >&2; exit 1; }
    install -d -m 0755 "$(dirname "$HELPER_DST")" "$(dirname "$APP_DST")" "$APP_ICON_SHARE" "$(dirname "$HICOLOR_APP_ICON")" "$(dirname "$DESKTOP_DST")"
    install -o root -g root -m 0755 "$REPO_DIR/backend/fan-power-ctl.py" "$HELPER_DST"
    install -o root -g root -m 0755 "$REPO_DIR/app/thinkfan.py" "$APP_DST"
    install -o root -g root -m 0644 "$REPO_DIR/icons/thinkfan.svg" "$APP_ICON_SHARE/thinkfan.svg"
    install -o root -g root -m 0644 "$REPO_DIR/icons/thinkfan-symbolic.svg" "$APP_ICON_SHARE/thinkfan-symbolic.svg"
    install -o root -g root -m 0644 "$SRC_EXT/icons/power-limit-symbolic.svg" "$APP_ICON_SHARE/power-limit-symbolic.svg"
    install -o root -g root -m 0644 "$REPO_DIR/icons/thinkfan.svg" "$HICOLOR_APP_ICON"
    install -o root -g root -m 0644 "$REPO_DIR/desktop/org.local.ThinkFan.desktop" "$DESKTOP_DST"
    install -o root -g root -m 0644 "$REPO_DIR/polkit/org.local.fanpowerctl.policy" "$POLICY_DST"
    echo "Installed ThinkFan app ($APP_DST), desktop entry ($DESKTOP_DST), and helper ($HELPER_DST)"

    if [[ "$SKIP_POLKIT_RULE" -eq 0 ]]; then
        install -d -m 0755 "$(dirname "$RULES_DST")"
        install -o root -g root -m 0644 "$REPO_DIR/polkit/50-fan-power-ctl.rules" "$RULES_DST"
        echo "Installed scoped Polkit rule to $RULES_DST"
    else
        rm -f "$RULES_DST"
        echo "Skipped passwordless Polkit rule (--prompt-auth)."
    fi

    install -o root -g root -m 0644 "$REPO_DIR/systemd/fan-power-sampler.service" "$SERVICE_DST"
    install -o root -g root -m 0644 "$REPO_DIR/systemd/fan-power-follow.service" "$FOLLOW_SERVICE_DST"
    systemctl daemon-reload
    systemctl enable fan-power-sampler.service fan-power-follow.service
    systemctl restart fan-power-sampler.service fan-power-follow.service
    echo "Installed and started $SERVICE_DST and $FOLLOW_SERVICE_DST"

    command -v update-desktop-database >/dev/null && update-desktop-database /usr/local/share/applications 2>/dev/null || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t -f /usr/local/share/icons/hicolor 2>/dev/null || true

    if [[ -e /proc/acpi/ibm/fan ]]; then
        if [[ ! -e "$MODPROBE_DST" ]]; then
            install -o root -g root -m 0644 "$REPO_DIR/modprobe/thinkpad-fan-control.conf" "$MODPROBE_DST"
        fi
        local param="N"
        [[ -r /sys/module/thinkpad_acpi/parameters/fan_control ]] && param="$(cat /sys/module/thinkpad_acpi/parameters/fan_control)"
        if [[ "$param" != "Y" && "$param" != "y" && "$param" != "1" ]]; then
            if [[ -d "/lib/modules/$(uname -r)" ]] && modprobe -r thinkpad_acpi 2>/dev/null; then
                if modprobe thinkpad_acpi fan_control=1 2>/dev/null; then
                    echo "Enabled thinkpad_acpi fan_control=1 live."
                else
                    modprobe thinkpad_acpi 2>/dev/null || true
                    echo "Wrote $MODPROBE_DST — reboot required to activate thinkpad_acpi fan_control=1."
                fi
            else
                echo "Wrote $MODPROBE_DST — reboot required to activate thinkpad_acpi fan_control=1."
            fi
        else
            echo "thinkpad_acpi fan_control=1 is already active."
        fi
    fi
}

try_enable_extension() {
    local uid runtime_dir bus
    uid="$(id -u "$TARGET_USER")"
    runtime_dir="/run/user/$uid"
    bus="unix:path=$runtime_dir/bus"
    if [[ ! -S "$runtime_dir/bus" ]]; then
        echo "No active session bus for $TARGET_USER; enable '$UUID' after signing in."
        return
    fi

    local run_as=()
    if [[ "$(id -u)" -eq 0 && "$TARGET_USER" != "root" ]]; then
        run_as=(sudo -u "$TARGET_USER" env "XDG_RUNTIME_DIR=$runtime_dir" "DBUS_SESSION_BUS_ADDRESS=$bus")
    fi

    if "${run_as[@]}" gnome-extensions info "$UUID" >/dev/null 2>&1; then
        "${run_as[@]}" gnome-extensions enable "$UUID" && echo "Enabled extension $UUID." || true
    else
        echo "Note: GNOME Shell on Wayland discovers newly installed extensions after logging out and back in."
        echo "In the meantime, launch ThinkFan directly from your app grid or run: thinkfan-app --show"
    fi
}

if [[ "$USER_ONLY" -eq 0 ]]; then
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "Run with sudo for full install (ThinkFan app + helper + Polkit + sampler + thinkpad_acpi config), or pass --user-only." >&2
        exit 1
    fi
    install_system_files
fi

install_user_files
try_enable_extension
