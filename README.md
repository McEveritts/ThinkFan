# ThinkFan

Precision Linux desktop cockpit and top-bar controller for **ThinkPad fan speed**, **Intel RAPL CPU power limits**, and **live thermal/wattage/clock telemetry** (with generic `hwmon` PWM fallback).

<p align="center">
  <img src="screenshots/thinkfan_balanced.png" alt="ThinkFan Balanced Mode" width="31%" />
  <img src="screenshots/thinkfan_manual.png" alt="ThinkFan Manual Mode" width="31%" />
  <img src="screenshots/thinkfan_hot.png" alt="ThinkFan Hot Boost Mode" width="31%" />
</p>

## Features

- **ThinkFan Desktop App (GTK4 / Libadwaita)** (`app/thinkfan.py`):
  - Recessed telemetry cluster showing live **CPU Temp**, **Live Draw (W)**, **Fan Speed (RPM)**, and a 2-minute graph with one strip each for **power** (with the active **PL1** limit), **temperature**, **CPU clock** and **fan speed**. The clock is the average of the cores doing work (idle cores are left out), scaled to the CPU's rated maximum.
  - **Fan Speed**: 3 presets (**Quiet**, **Auto**, **Max**) + **Manual** slider with `−` / `+` steppers (arrow keys and scrolling work too), scaled from off to the fan's full speed. On ThinkPads it stops at each speed the EC can hold, including `full-speed`, which runs well past level 7 (about 7,300 vs 5,270 RPM on an X1 Carbon Gen 8). In Quiet and Auto, the slider follows the live RPM. Speeds are measured for the X1 Carbon Gen 8 (`THINKPAD_FAN_RPM` in the helper); other ThinkPads use an estimated scale. Generic `hwmon` fans use `0–100%` PWM.
  - **Quiet and Auto follow temperature** on ThinkPads (20 s average, `FAN_CURVES` in the helper). Quiet holds level 2, then moves to level 3 at 82°C and level 5 at 90°C. Auto leaves the fan to the EC, which stops at level 7 speed, and switches to full speed at 85°C until the CPU is below 78°C. `fan-power-sampler.service` runs both; if it stops, the EC watchdog returns the fan to the EC.
  - **CPU Power Limit**: 3 presets (**Saver**, **Balanced**, **Boost**) + **Manual** watt slider writing both Intel RAPL MSR (`intel-rapl:0`) and MMIO (`intel-rapl-mmio:0`) limits, plus automatic `/etc/throttled.conf` sync when `throttled.service` is active.
  - **No bursting at 10 W and below**: PL2 equals PL1 there (5/5, 7/7, 10/10), in Saver and on the Manual slider. Above 10 W, PL2 leaves room for bursts.
  - **GNOME power mode, both ways**: each preset switches `power-profiles-daemon` (Saver → Power Saver, Balanced → Balanced, Boost → Performance), so the CPU energy preference (EPP) and firmware `platform_profile` follow it. `fan-power-follow.service` does the reverse: picking a power mode in GNOME (or GNOME's automatic low-battery Power Saver) applies the matching ThinkFan preset within ~2 s.
  - Integrated top-bar tray indicator (`StatusNotifierItem` + `DBusMenu`) displaying live `W · °C` right in Ubuntu's top bar with quick-switch right-click presets and left-click toggle.
- **Native GNOME Shell Extension (46–50)** (`extension/fan-power-control@local`):
  - Optional native top-bar popover with matching presets, sliders, and live `W · °C` readout.
- **Safety & Hardening**:
  - `fan-power-sampler.service` samples `/sys/class/powercap/intel-rapl:0/energy_uj` every 2 s into `/run/fan-power-ctl/live_power.json` without exposing raw `energy_uj` counts or spawning `pkexec` loops.
  - ThinkPad EC hardware watchdog (`30 s`) is armed *before* setting fixed fan levels; manual `Level 0` (fan off) is blocked at `>= 65°C`, and a 2-of-3 sliding thermal guard automatically restores `Auto` at `>= 95°C` (`90°C` for low fan or missing sensor).
  - Strictly scoped Polkit rule (`command_line` allowlist for fan/power/watchdog commands; admin authentication required for `enable-thinkpad-fan`; `sample-power` blocked under `pkexec`).
  - Exclusive `fcntl.flock` + atomic temp-file writes protect `/run/fan-power-ctl/state.json` and `/etc/throttled.conf`.

## Install

```bash
sudo ./install.sh
```

Installs:
- `/usr/local/bin/thinkfan-app` and `/usr/local/share/applications/org.local.ThinkFan.desktop` (**ThinkFan** in your app launcher)
- `/usr/local/libexec/fan-power-ctl` (isolated `python3 -I` privileged hardware helper)
- `/etc/systemd/system/fan-power-sampler.service` (hardened 2 s wattage sampler & thermal guard)
- `/etc/systemd/system/fan-power-follow.service` (applies the preset matching GNOME's power mode)
- `/usr/share/polkit-1/actions/org.local.fanpowerctl.policy` and `/etc/polkit-1/rules.d/50-fan-power-ctl.rules`
- `/etc/modprobe.d/thinkpad-fan-control.conf` (`options thinkpad_acpi fan_control=1`, live-reloaded if possible)
- `~/.local/share/gnome-shell/extensions/fan-power-control@local`

Options:
- `sudo ./install.sh --prompt-auth` — require admin auth (`auth_admin_keep`) instead of installing the passwordless `sudo`/`wheel` Polkit rule.
- `./install.sh --user-only` — install only the desktop shortcut and GNOME extension in `~/.local` (read-only sensor mode).

Launch **ThinkFan** from your application menu or run:

```bash
thinkfan-app --show
```

## CLI Usage

```bash
/usr/local/libexec/fan-power-ctl status
pkexec /usr/local/libexec/fan-power-ctl set-fan preset quiet|auto|max
pkexec /usr/local/libexec/fan-power-ctl set-fan manual 72   # percent of full speed; snaps to the nearest speed
pkexec /usr/local/libexec/fan-power-ctl set-power preset saver|balanced|boost
pkexec /usr/local/libexec/fan-power-ctl set-power manual 20
```

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
python3 app/thinkfan.py --demo-state manual --show
```

## Uninstall

```bash
sudo ./uninstall.sh
```
