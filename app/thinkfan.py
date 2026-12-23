#!/usr/bin/env python3
"""ThinkFan — Precision ThinkPad Fan Speed & CPU Power Limit Cockpit.

Features:
- Standalone desktop application ("ThinkFan") with recessed telemetry cluster
  (live Temp, Live Draw, Fan Speed tiles + 2-minute Power/Temp/Clock Cairo sparkline)
  and lifted control deck (3 presets + manual slider + step nudgers for both
  Fan Speed and CPU Power Limit).
- Integrated top-bar StatusNotifierItem (live wattage + temperature readout and
  native quick-switch DBusMenu).
- Zero-fork in-process read-only sensor polling; pkexec only for hardware writes.
- Deterministic 2x Retina PNG export (--screenshot) for visual QA.
"""

from __future__ import annotations

import argparse
from collections import deque
import importlib.machinery
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from typing import Any, Callable

import cairo
import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk  # noqa: E402

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix  # noqa: E402
except (ImportError, ValueError):
    GLibUnix = None

REPO_DIR = Path(__file__).resolve().parent.parent
SYSTEM_ICON_DIR = Path("/usr/local/share/thinkfan/icons")
HICOLOR_APPS_DIR = Path("/usr/local/share/icons/hicolor/scalable/apps")
APP_ICON_DIR = REPO_DIR / "icons"
EXT_ICON_DIR = REPO_DIR / "extension" / "fan-power-control@local" / "icons"
SYSTEM_HELPER = Path("/usr/local/libexec/fan-power-ctl")
FALLBACK_HELPER = REPO_DIR / "backend" / "fan-power-ctl.py"
STATE_CONFIG = Path.home() / ".config" / "thinkfan-ui.json"

POLL_OPEN_SECONDS = 2
POLL_CLOSED_SECONDS = 2
WATCHDOG_INTERVAL_SECONDS = 10
SLIDER_DEBOUNCE_MS = 220
HISTORY_MAX_POINTS = 60

TEMP_WARM_C = 70.0
TEMP_HOT_C = 88.0
TEMP_CRIT_C = 96.0
FAN_OFF_WARN_TEMP_C = 65.0
FIXED_FAN_MODES = {"quiet", "max", "manual"}
VALID_FAN_MODES = ("quiet", "auto", "max", "manual")
VALID_POWER_MODES = ("saver", "balanced", "boost", "manual")

FAN_OPTIONS = (
    ("quiet", "Quiet", "Lvl 2"),
    ("auto", "Auto", "EC"),
    ("max", "Max", "Full"),
    ("manual", "Manual", "Slider"),
)

POWER_OPTIONS = (
    ("saver", "Saver", "10W"),
    ("balanced", "Balanced", "15W"),
    ("boost", "Boost", "28W"),
    ("manual", "Manual", "Custom"),
)

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="XAyatanaLabel" type="s" access="read"/>
    <property name="XAyatanaLabelGuide" type="s" access="read"/>
    <method name="ContextMenu">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg type="s" name="token" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="XAyatanaSecondaryActivate">
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="Scroll">
      <arg type="i" name="delta" direction="in"/>
      <arg type="s" name="orientation" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus">
      <arg type="s" name="status"/>
    </signal>
    <signal name="XAyatanaNewLabel">
      <arg type="s" name="label"/>
      <arg type="s" name="guide"/>
    </signal>
  </interface>
</node>
"""

DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps"/>
      <arg type="a(ias)" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg type="i" name="id"/>
      <arg type="u" name="timestamp"/>
    </signal>
  </interface>
</node>
"""

APP_CSS = """
:root {
    --accent-bg-color: #e2231a;
    --accent-color: #ff6b63;
}

window.tf-window {
    background-color: #121418;
    color: #eef1f6;
}

window.tf-window button:focus:not(:focus-visible),
window.tf-window scale:focus:not(:focus-visible) {
    outline: none;
}

window.tf-window button:focus-visible {
    outline: 2px solid rgba(244, 246, 250, 0.72);
    outline-offset: 1px;
}

window.tf-window button.tf-seg-btn:focus-visible {
    outline: 2px solid rgba(244, 246, 250, 0.72);
    outline-offset: -2px;
}

window.tf-window scale.tf-scale:focus-visible slider {
    box-shadow: 0 0 0 3px rgba(244, 246, 250, 0.55);
}

headerbar.tf-headerbar {
    background-color: #121418;
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    min-height: 54px;
    padding: 4px 12px 4px 14px;
    box-shadow: none;
}

.tf-brand-title {
    font-size: 15px;
    font-weight: 800;
    letter-spacing: -0.02em;
    color: #f4f6fa;
}

.tf-brand-sub {
    font-size: 11px;
    font-weight: 500;
    color: #8f98aa;
}

.tf-live-pill {
    padding: 4px 10px;
    border-radius: 999px;
    background-color: rgba(52, 211, 153, 0.11);
    border: 1px solid rgba(52, 211, 153, 0.28);
    color: #6ee7b7;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.06em;
}

.tf-live-pill-busy {
    background-color: rgba(245, 158, 11, 0.13);
    border-color: rgba(245, 158, 11, 0.34);
    color: #fcd34d;
}

.tf-live-dot {
    min-width: 6px;
    min-height: 6px;
    border-radius: 999px;
    background-color: #34d399;
    box-shadow: 0 0 6px rgba(52, 211, 153, 0.65);
}

.tf-live-pill-busy .tf-live-dot {
    background-color: #fbbf24;
    box-shadow: 0 0 6px rgba(251, 191, 36, 0.65);
}

.tf-root {
    padding: 14px 16px 14px 16px;
}

/* Telemetry Instrument Cluster (Recessed) */
.tf-tile {
    padding: 11px 12px 10px 12px;
    border-radius: 12px;
    background-color: #171a20;
    border: 1px solid rgba(255, 255, 255, 0.065);
    box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.26);
}

.tf-tile-hot {
    border-color: rgba(251, 146, 60, 0.42);
    background-color: #1c191a;
}

.tf-tile-crit {
    border-color: rgba(248, 113, 113, 0.55);
    background-color: #20181a;
}

.tf-tile-kicker {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.06em;
    color: #8c96a8;
}

.tf-tile-status {
    font-size: 10px;
    font-weight: 700;
    padding: 2px 7px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.065);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: #c5cddb;
}

.tf-tile-value {
    font-size: 24px;
    font-weight: 800;
    letter-spacing: -0.025em;
    font-variant-numeric: tabular-nums;
    color: #f6f8fc;
}

.tf-tile-unit {
    font-size: 11px;
    font-weight: 700;
    color: #8f98aa;
}

.tf-tile-sub {
    font-size: 11px;
    font-weight: 500;
    color: #8f98aa;
    font-variant-numeric: tabular-nums;
}

/* Semantic thermal & telemetry colors (strict channel ownership) */
.tf-cool { color: #34d399; }
.tf-warm { color: #fbbf24; }
.tf-hot  { color: #fb923c; }
.tf-crit { color: #f87171; }

.tf-badge-cool    { background-color: rgba(52, 211, 153, 0.13); border-color: rgba(52, 211, 153, 0.25); color: #6ee7b7; }
.tf-badge-warm    { background-color: rgba(251, 191, 36, 0.13); border-color: rgba(251, 191, 36, 0.26); color: #fde68a; }
.tf-badge-hot     { background-color: rgba(251, 146, 60, 0.16); border-color: rgba(251, 146, 60, 0.34); color: #fdba74; }
.tf-badge-crit    { background-color: rgba(248, 113, 113, 0.18); border-color: rgba(248, 113, 113, 0.40); color: #fca5a5; }
.tf-badge-cyan    { background-color: rgba(56, 189, 248, 0.13); border-color: rgba(56, 189, 248, 0.26); color: #7dd3fc; }
.tf-badge-neutral { background-color: rgba(255, 255, 255, 0.065); border-color: rgba(255, 255, 255, 0.09); color: #cfd6e3; }

progressbar.tf-meter,
progressbar.tf-meter trough,
progressbar.tf-meter progress {
    min-width: 0;
}

progressbar.tf-meter trough {
    min-height: 4px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.08);
}

progressbar.tf-meter progress {
    min-height: 4px;
    border-radius: 999px;
    background-color: #38bdf8;
}

progressbar.tf-meter-cool progress  { background-color: #34d399; }
progressbar.tf-meter-warm progress  { background-color: #fbbf24; }
progressbar.tf-meter-hot progress   { background-color: #fb923c; }
progressbar.tf-meter-crit progress  { background-color: #f87171; }
progressbar.tf-meter-power progress { background-color: #f59e0b; }
progressbar.tf-meter-burst progress { background-color: #fb923c; }
progressbar.tf-meter-fan progress   { background-color: #38bdf8; }

/* Sparkline Display */
.tf-graph-card {
    padding: 8px 10px 8px 10px;
    border-radius: 12px;
    background-color: #171a20;
    border: 1px solid rgba(255, 255, 255, 0.065);
    box-shadow: inset 0 1px 4px rgba(0, 0, 0, 0.36);
}

/* Alert Banner */
.tf-banner {
    padding: 9px 12px;
    border-radius: 11px;
    border: 1px solid rgba(245, 158, 11, 0.36);
    background-color: rgba(245, 158, 11, 0.13);
    color: #fde68a;
    font-size: 12px;
}

.tf-banner-error {
    border-color: rgba(239, 68, 68, 0.45);
    background-color: rgba(239, 68, 68, 0.14);
    color: #fecaca;
}

.tf-banner button {
    min-height: 24px;
    padding: 2px 9px;
    border-radius: 7px;
    font-size: 11px;
    font-weight: 700;
}

/* Control Deck Cards (Lifted) */
.tf-card {
    padding: 13px 14px 11px 14px;
    border-radius: 13px;
    background-color: #1d2128;
    border: 1px solid rgba(255, 255, 255, 0.085);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.05);
}

.tf-icon-pill {
    min-width: 30px;
    min-height: 30px;
    border-radius: 8px;
    padding: 0;
}

.tf-icon-pill-fan {
    background-color: rgba(56, 189, 248, 0.13);
    border: 1px solid rgba(56, 189, 248, 0.25);
    color: #7dd3fc;
}

.tf-icon-pill-power {
    background-color: rgba(245, 158, 11, 0.13);
    border: 1px solid rgba(245, 158, 11, 0.25);
    color: #fcd34d;
}

.tf-card-title {
    font-size: 14px;
    font-weight: 700;
    color: #f3f5f9;
}

.tf-card-pill {
    padding: 3px 10px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.08);
    font-size: 11px;
    font-weight: 700;
    color: #dce2ec;
    font-variant-numeric: tabular-nums;
}

.tf-card-pill-manual {
    background-color: rgba(226, 35, 26, 0.18);
    border-color: rgba(226, 35, 26, 0.48);
    color: #ffd0cc;
}

/* Unified Segmented Control Grammar */
.tf-segment-group {
    padding: 3px;
    border-radius: 10px;
    background-color: #111317;
    border: 1px solid rgba(255, 255, 255, 0.055);
}

button.tf-seg-btn {
    min-height: 40px;
    min-width: 0;
    padding: 4px 4px;
    border-radius: 8px;
    border: 1px solid transparent;
    box-shadow: none;
    background: transparent;
    color: #a6b0c1;
    transition: background-color 110ms ease, color 110ms ease;
}

button.tf-seg-btn:hover {
    background-color: rgba(255, 255, 255, 0.085);
    color: #f2f5fa;
}

button.tf-seg-btn:active {
    background-color: rgba(255, 255, 255, 0.05);
}

button.tf-seg-active,
button.tf-seg-active:hover {
    background-color: #272c36;
    border-color: rgba(255, 255, 255, 0.12);
    color: #ffffff;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.40), inset 0 1px 0 rgba(255, 255, 255, 0.08), inset 0 -2px 0 #e2231a;
}

button.tf-seg-active-manual,
button.tf-seg-active-manual:hover {
    background-color: rgba(226, 35, 26, 0.24);
    border-color: rgba(226, 35, 26, 0.64);
    color: #ffffff;
    box-shadow: 0 1px 6px rgba(226, 35, 26, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.10), inset 0 -2px 0 #e2231a;
}

.tf-seg-label {
    font-size: 12px;
    font-weight: 700;
}

.tf-seg-sub {
    font-size: 11px;
    font-weight: 600;
    color: #8f99ab;
    font-variant-numeric: tabular-nums;
}

button.tf-seg-active .tf-seg-sub {
    color: #cfd6e3;
}

button.tf-seg-active-manual .tf-seg-sub {
    color: rgba(255, 255, 255, 0.92);
}

/* Precision Slider + Stepper Nudgers */
button.tf-step-btn {
    min-width: 28px;
    min-height: 28px;
    padding: 0;
    border-radius: 8px;
    background-color: #252a34;
    border: 1px solid rgba(255, 255, 255, 0.09);
    color: #d6dde9;
    box-shadow: none;
}

button.tf-step-btn:hover {
    background-color: #303744;
    color: #ffffff;
}

button.tf-step-btn:active {
    background-color: #1c2028;
}

scale.tf-scale {
    padding: 5px 2px 0 2px;
}

scale.tf-scale trough {
    min-height: 6px;
    border-radius: 999px;
    background-color: #101216;
    border: 1px solid rgba(255, 255, 255, 0.07);
}

scale.tf-scale highlight {
    min-height: 6px;
    border-radius: 999px;
}

scale.tf-scale-fan highlight {
    background-color: #38bdf8;
}

scale.tf-scale-power highlight {
    background-color: #f59e0b;
}

scale.tf-scale slider {
    min-width: 18px;
    min-height: 18px;
    border-radius: 999px;
    background-color: #f4f6fa;
    border: 2px solid #1d2128;
    box-shadow: 0 1px 5px rgba(0, 0, 0, 0.55);
}

scale.tf-scale slider:hover {
    box-shadow: 0 0 0 4px rgba(255, 255, 255, 0.12), 0 2px 6px rgba(0, 0, 0, 0.6);
}

scale.tf-scale-manual slider {
    background-color: #ffffff;
    border: 2.5px solid #e2231a;
}

/* Preset slider: interactive gauge look (never appears disabled) */
scale.tf-scale-preset highlight {
    opacity: 0.52;
}

scale.tf-scale-preset slider {
    background-color: #242934;
    border: 2px solid #9aa4b8;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.45);
}

scale.tf-scale-preset:hover slider {
    background-color: #f4f6fa;
    border-color: #1d2128;
}

scale.tf-scale marks {
    margin-top: 2px;
    color: #8f99ab;
}

scale.tf-scale marks indicator {
    min-width: 1px;
    min-height: 5px;
    background-color: rgba(255, 255, 255, 0.22);
}

scale.tf-scale marks label {
    font-size: 10.5px;
    font-weight: 600;
    color: #8f99ab;
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
}

.tf-inline-warn {
    padding: 6px 9px;
    border-radius: 8px;
    background-color: rgba(251, 191, 36, 0.11);
    border: 1px solid rgba(251, 191, 36, 0.25);
    color: #fde68a;
    font-size: 11px;
    font-weight: 500;
}

/* Footer */
.tf-footer {
    padding-top: 2px;
}

.tf-meta-chip {
    padding: 3px 8px;
    border-radius: 6px;
    background-color: transparent;
    border: 1px solid rgba(255, 255, 255, 0.075);
    color: #8f99ab;
    font-size: 11px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
}

button.tf-reset-btn {
    min-height: 28px;
    padding: 3px 11px;
    border-radius: 8px;
    background-color: #252a34;
    border: 1px solid rgba(255, 255, 255, 0.10);
    color: #e4e9f2;
    font-size: 11.5px;
    font-weight: 700;
    box-shadow: none;
}

button.tf-reset-btn:hover {
    background-color: #303744;
    color: #ffffff;
}

button.tf-reset-btn:active {
    background-color: #1c2028;
}
"""


def clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def pct_to_tp_level(pct: int, max_level: int = 7) -> int:
    return round((clamp(pct, 0, 100) / 100.0) * max_level)


def tp_level_to_pct(level: int, max_level: int = 7) -> int:
    return round((clamp(level, 0, max_level) / max_level) * 100)


def helper_installed() -> bool:
    return SYSTEM_HELPER.is_file() and os.access(SYSTEM_HELPER, os.X_OK)


def _load_readonly_controller() -> Any | None:
    """Import HardwareController in-process for zero-fork read-only status polls."""
    for candidate in (SYSTEM_HELPER, FALLBACK_HELPER):
        if not (candidate.is_file() and os.access(candidate, os.R_OK)):
            continue
        try:
            loader = importlib.machinery.SourceFileLoader("thinkfan_backend_ro", str(candidate))
            spec = importlib.util.spec_from_loader("thinkfan_backend_ro", loader)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod.HardwareController()
        except Exception:
            continue
    return None


_RO_CONTROLLER = _load_readonly_controller()


def detect_hardware_subtitle() -> str:
    parts: list[str] = []
    for dmi_file in ("/sys/devices/virtual/dmi/id/product_version", "/sys/devices/virtual/dmi/id/product_name"):
        try:
            text = Path(dmi_file).read_text(encoding="utf-8").strip()
            if text and text.lower() not in ("none", "default string", "not specified"):
                parts.append(text.replace("ThinkPad ", ""))
                break
        except OSError:
            pass
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8")
        m = re.search(r"model name\s*:\s*(.+)", cpuinfo)
        if m:
            model = m.group(1)
            short = re.search(r"(i[3579]-\w+|Ultra\s+\d+\s+\w+|Ryzen\s+\d+\s+\w+)", model)
            parts.append(short.group(1) if short else model.split("@")[0].strip())
    except OSError:
        pass
    return " · ".join(parts) if parts else "ThinkPad Thermal Cockpit"


def read_status_fast() -> dict[str, Any]:
    if _RO_CONTROLLER is not None:
        try:
            return _RO_CONTROLLER.get_status()
        except Exception:
            pass
    return run_helper(["status"], privileged=False)


def run_helper(args: list[str], *, privileged: bool = False) -> dict[str, Any]:
    if privileged:
        if not helper_installed():
            return {"ok": False, "error": f"System helper not installed at {SYSTEM_HELPER}."}
        argv = ["pkexec", str(SYSTEM_HELPER), *args]
    elif helper_installed():
        argv = [str(SYSTEM_HELPER), *args]
    else:
        argv = [sys.executable, str(FALLBACK_HELPER), *args]

    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timed out waiting for hardware helper."}

    out = proc.stdout.strip()
    if out:
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            pass
    if proc.returncode in (126, 127):
        return {"ok": False, "error": "Authentication cancelled or helper unavailable."}
    return {"ok": False, "error": proc.stderr.strip() or out or f"Exited with code {proc.returncode}"}


def load_prefs() -> dict[str, Any]:
    defaults = {"fan_mode": "auto", "fan_manual_pct": 57, "power_mode": "balanced", "power_manual_w": 15}
    try:
        raw = json.loads(STATE_CONFIG.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
    except (OSError, json.JSONDecodeError):
        return defaults

    out = dict(defaults)
    if raw.get("fan_mode") in VALID_FAN_MODES:
        out["fan_mode"] = raw["fan_mode"]
    if raw.get("power_mode") in VALID_POWER_MODES:
        out["power_mode"] = raw["power_mode"]
    try:
        out["fan_manual_pct"] = clamp(int(raw.get("fan_manual_pct", 57)), 0, 100)
    except (TypeError, ValueError):
        pass
    try:
        out["power_manual_w"] = clamp(int(raw.get("power_manual_w", 15)), 5, 250)
    except (TypeError, ValueError):
        pass
    return out


def save_prefs(prefs: dict[str, Any]) -> None:
    try:
        STATE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        STATE_CONFIG.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _temp_tier_rgb(temp_c: float | None) -> tuple[float, float, float]:
    if temp_c is None or temp_c < TEMP_WARM_C:
        return (0.20, 0.83, 0.60)  # emerald
    if temp_c < TEMP_HOT_C:
        return (0.98, 0.75, 0.14)  # amber
    if temp_c < TEMP_CRIT_C:
        return (0.98, 0.57, 0.24)  # orange
    return (0.97, 0.44, 0.44)      # red


class TelemetryGraph(Gtk.Widget):
    """Real-time Power (W), Temp (°C) and CPU Clock (GHz) sparkline with PL1 reference line."""

    POWER_RGB = (0.96, 0.62, 0.04)  # amber
    TEMP_RGB = (0.98, 0.44, 0.52)   # coral-rose
    CLOCK_RGB = (0.55, 0.49, 0.96)  # violet

    def __init__(self) -> None:
        super().__init__()
        self.set_size_request(-1, 104)
        self.set_hexpand(True)
        self.power_samples: deque[float | None] = deque(maxlen=HISTORY_MAX_POINTS)
        self.temp_samples: deque[float | None] = deque(maxlen=HISTORY_MAX_POINTS)
        self.clock_samples: deque[float | None] = deque(maxlen=HISTORY_MAX_POINTS)
        self.pl1_target_w: float = 15.0
        self.max_power_w: float = 35.0
        self.max_clock_mhz: float = 5000.0
        self.sample_interval_s: int = POLL_OPEN_SECONDS

    def push(
        self,
        live_w: float | None,
        temp_c: float | None,
        clock_mhz: float | None,
        *,
        pl1_w: float | None,
        max_w: float,
        max_clock_mhz: float | None,
    ) -> None:
        self.power_samples.append(live_w)
        self.temp_samples.append(temp_c)
        self.clock_samples.append(clock_mhz)
        if max_clock_mhz:
            self.max_clock_mhz = float(max_clock_mhz)
        if pl1_w is not None:
            self.pl1_target_w = float(pl1_w)
        self.max_power_w = max(20.0, float(max_w))
        self.queue_draw()

    def set_target(self, pl1_w: float, max_w: float) -> None:
        self.pl1_target_w = float(pl1_w)
        self.max_power_w = max(20.0, float(max_w))
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width = self.get_width()
        height = self.get_height()
        if width <= 4 or height <= 4:
            return
        scale = max(2, int(self.get_scale_factor() or 2))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width * scale, height * scale)
        cr = cairo.Context(surface)
        cr.scale(scale, scale)
        self._render_cairo(cr, width, height)
        surface.flush()
        raw = bytes(surface.get_data())
        tex = Gdk.MemoryTexture.new(
            width * scale,
            height * scale,
            Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
            GLib.Bytes.new(raw),
            surface.get_stride(),
        )
        rect = Graphene.Rect().init(0, 0, width, height)
        snapshot.append_texture(tex, rect)

    @staticmethod
    def _monotone_tangents(pts: list[tuple[float, float]]) -> list[float]:
        n = len(pts)
        if n < 2:
            return [0.0] * n
        slopes: list[float] = []
        for i in range(n - 1):
            dx = pts[i + 1][0] - pts[i][0]
            slopes.append((pts[i + 1][1] - pts[i][1]) / dx if dx > 1e-6 else 0.0)
        tangents = [0.0] * n
        tangents[0] = slopes[0]
        tangents[-1] = slopes[-1]
        for i in range(1, n - 1):
            if slopes[i - 1] * slopes[i] <= 0:
                tangents[i] = 0.0
            else:
                tangents[i] = 0.5 * (slopes[i - 1] + slopes[i])
        # Fritsch-Carlson clamp to avoid overshoot
        for i in range(n - 1):
            s = slopes[i]
            if abs(s) < 1e-9:
                tangents[i] = 0.0
                tangents[i + 1] = 0.0
            else:
                a = tangents[i] / s
                b = tangents[i + 1] / s
                h = math.hypot(a, b)
                if h > 3.0:
                    t = 3.0 / h
                    tangents[i] = t * a * s
                    tangents[i + 1] = t * b * s
        return tangents

    def _trace_monotone(self, cr: cairo.Context, pts: list[tuple[float, float]]) -> None:
        cr.move_to(pts[0][0], pts[0][1])
        if len(pts) == 2:
            cr.line_to(pts[1][0], pts[1][1])
            return
        tangents = self._monotone_tangents(pts)
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            dx = (x1 - x0) / 3.0
            cr.curve_to(x0 + dx, y0 + tangents[i] * dx, x1 - dx, y1 - tangents[i + 1] * dx, x1, y1)

    @staticmethod
    def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
        r = min(r, w * 0.5, h * 0.5)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi * 0.5, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi * 0.5)
        cr.arc(x + r, y + h - r, r, math.pi * 0.5, math.pi)
        cr.arc(x + r, y + r, r, math.pi, math.pi * 1.5)
        cr.close_path()

    def _render_cairo(self, cr: cairo.Context, width: int, height: int) -> None:
        pad_l, pad_r, pad_t, pad_b = 6.0, 58.0, 22.0, 6.0
        plot_w = max(10.0, width - pad_l - pad_r)
        plot_h = max(10.0, height - pad_t - pad_b)
        bottom_y = pad_t + plot_h

        # Subtle oscilloscope grid (snapped to 0.5px)
        cr.set_line_width(1.0)
        for frac in (0.0, 0.5, 1.0):
            y = round(pad_t + plot_h * frac) + 0.5
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.055)
            cr.move_to(pad_l, y)
            cr.line_to(pad_l + plot_w, y)
            cr.stroke()
        for frac in (0.25, 0.5, 0.75):
            x = round(pad_l + plot_w * frac) + 0.5
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.032)
            cr.move_to(x, pad_t)
            cr.line_to(x, bottom_y)
            cr.stroke()

        # Dynamic power scaling + PL1 reference dashed line
        observed_p = [float(p) for p in self.power_samples if p is not None]
        max_w = max(self.max_power_w, self.pl1_target_w + 2.0, (max(observed_p) * 1.08) if observed_p else 0.0)
        max_w = float(int(math.ceil(max_w / 5.0) * 5))
        pl1_frac = max(0.0, min(1.0, self.pl1_target_w / max_w))
        pl1_y = round(bottom_y - pl1_frac * plot_h) + 0.5

        cr.save()
        cr.set_dash([4.0, 3.0])
        cr.set_line_width(1.1)
        cr.set_source_rgba(0.95, 0.96, 0.99, 0.30)
        cr.move_to(pad_l, pl1_y)
        cr.line_to(pad_l + plot_w, pl1_y)
        cr.stroke()
        cr.restore()

        # Build right-aligned coordinate series
        count = len(self.power_samples)
        latest_pwr = next((float(v) for v in reversed(self.power_samples) if v is not None), None)
        latest_tmp = next((float(v) for v in reversed(self.temp_samples) if v is not None), None)
        latest_clk = next((float(v) for v in reversed(self.clock_samples) if v is not None), None)

        if count > 0:
            step_x = plot_w / max(1, HISTORY_MAX_POINTS - 1)
            start_slot = HISTORY_MAX_POINTS - count

            def points(samples: deque[float | None], lo: float, hi: float) -> list[tuple[float, float]]:
                return [
                    (
                        pad_l + (start_slot + idx) * step_x,
                        bottom_y - max(0.0, min(1.0, (float(val) - lo) / (hi - lo))) * plot_h,
                    )
                    for idx, val in enumerate(samples)
                    if val is not None
                ]

            pwr_pts = points(self.power_samples, 0.0, max_w)
            # Drawn in this order, each on its own full-height scale; temp stays on top of clock.
            line_series = (
                (points(self.clock_samples, 0.0, self.max_clock_mhz), self.CLOCK_RGB),
                (points(self.temp_samples, 35.0, 100.0), self.TEMP_RGB),
            )

            cr.save()
            cr.rectangle(pad_l - 1, pad_t - 4, plot_w + 6, plot_h + 6)
            cr.clip()

            use_left_fade = count < HISTORY_MAX_POINTS and len(pwr_pts) >= 2
            if use_left_fade:
                cr.push_group()

            # 1. Power (W) — Amber curve with soft vertical fill
            if pwr_pts:
                if len(pwr_pts) >= 2:
                    min_py = min(y for _, y in pwr_pts)
                    self._trace_monotone(cr, pwr_pts)
                    cr.line_to(pwr_pts[-1][0], bottom_y)
                    cr.line_to(pwr_pts[0][0], bottom_y)
                    cr.close_path()
                    p_grad = cairo.LinearGradient(0, min_py, 0, bottom_y)
                    p_grad.add_color_stop_rgba(0.0, 0.96, 0.62, 0.04, 0.24)
                    p_grad.add_color_stop_rgba(1.0, 0.96, 0.62, 0.04, 0.0)
                    cr.set_source(p_grad)
                    cr.fill()

                    self._trace_monotone(cr, pwr_pts)
                    cr.set_source_rgba(0.96, 0.62, 0.04, 0.96)
                    cr.set_line_width(1.9)
                    cr.set_line_join(cairo.LINE_JOIN_ROUND)
                    cr.set_line_cap(cairo.LINE_CAP_ROUND)
                    cr.stroke()

                    # Highlight over-PL1 burst segments in warm orange
                    cr.save()
                    cr.rectangle(pad_l, pad_t - 2, plot_w + 2, max(0.0, pl1_y - (pad_t - 2)))
                    cr.clip()
                    self._trace_monotone(cr, pwr_pts)
                    cr.set_source_rgba(0.98, 0.52, 0.20, 1.0)
                    cr.set_line_width(2.1)
                    cr.stroke()
                    cr.restore()

            # 2. Clock (GHz) and Temp (°C) — unfilled lines, distinct from amber power & cyan fan in all states
            for pts, rgb in line_series:
                if len(pts) >= 2:
                    self._trace_monotone(cr, pts)
                    cr.set_source_rgba(*rgb, 0.94)
                    cr.set_line_width(1.75)
                    cr.set_line_join(cairo.LINE_JOIN_ROUND)
                    cr.set_line_cap(cairo.LINE_CAP_ROUND)
                    cr.stroke()

            if use_left_fade:
                pat = cr.pop_group()
                fade_x0 = pwr_pts[0][0]
                mask = cairo.LinearGradient(fade_x0, 0, fade_x0 + 24.0, 0)
                mask.add_color_stop_rgba(0.0, 0, 0, 0, 0.0)
                mask.add_color_stop_rgba(1.0, 0, 0, 0, 1.0)
                cr.set_source(pat)
                cr.mask(mask)

            cr.restore()

            # Glowing end dots (drawn unclipped on plot right edge)
            for pts, rgb in line_series:
                if pts:
                    ex, ey = pts[-1]
                    cr.set_source_rgba(*rgb, 0.28)
                    cr.arc(ex, ey, 4.6, 0, math.tau)
                    cr.fill()
                    cr.set_source_rgba(*rgb, 1.0)
                    cr.arc(ex, ey, 2.3, 0, math.tau)
                    cr.fill()

            if pwr_pts:
                px, py = pwr_pts[-1]
                pr, pg, pb = (0.98, 0.52, 0.20) if (latest_pwr or 0) > self.pl1_target_w + 1.0 else self.POWER_RGB
                cr.set_source_rgba(pr, pg, pb, 0.30)
                cr.arc(px, py, 4.8, 0, math.tau)
                cr.fill()
                cr.set_source_rgba(pr, pg, pb, 1.0)
                cr.arc(px, py, 2.4, 0, math.tau)
                cr.fill()

        # Right-edge axis labels (9px clear of plot end dots, collision-proof)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(9.5)
        axis_x = pad_l + plot_w + 9.0
        pl1_text = f"PL1 {int(round(self.pl1_target_w))}W"
        pl1_ext = cr.text_extents(pl1_text)
        pill_h = 15.0
        pill_w = min(pad_r - 10.0, pl1_ext.width + 8.0)
        pill_y = max(pad_t - 4.0, min(bottom_y - pill_h + 2.0, pl1_y - pill_h * 0.5))

        # Suppress top max-W label whenever PL1 pill is close to avoid any collision
        if pill_y > pad_t + 11.0:
            cr.set_source_rgba(0.68, 0.73, 0.81, 0.92)
            cr.move_to(axis_x, pad_t + 3.5)
            cr.show_text(f"{int(round(max_w))}W")

        self._rounded_rect(cr, axis_x - 2.0, pill_y, pill_w, pill_h, 4.0)
        cr.set_source_rgba(0.96, 0.62, 0.04, 0.16)
        cr.fill_preserve()
        cr.set_source_rgba(0.96, 0.62, 0.04, 0.45)
        cr.set_line_width(0.9)
        cr.stroke()
        cr.set_source_rgba(0.99, 0.83, 0.35, 0.96)
        cr.move_to(axis_x + 2.0, pill_y + 10.8)
        cr.show_text(pl1_text)

        # Top legend (measured dynamically with text_extents, AA contrast)
        cr.set_font_size(9.8)
        pwr_legend = f"Power {latest_pwr:.1f}W" if latest_pwr is not None else "Power (W)"
        tmp_legend = f"Temp {round(latest_tmp)}°C" if latest_tmp is not None else "Temp (°C)"
        clk_legend = f"Clock {latest_clk / 1000.0:.2f}GHz" if latest_clk is not None else "Clock (GHz)"

        x_cur = pad_l + 4.0
        for text, rgb in ((pwr_legend, self.POWER_RGB), (tmp_legend, self.TEMP_RGB), (clk_legend, self.CLOCK_RGB)):
            cr.set_source_rgba(*rgb, 0.98)
            cr.arc(x_cur, 9.0, 2.8, 0, math.tau)
            cr.fill()
            x_cur += 6.5
            cr.set_source_rgba(0.84, 0.87, 0.92, 0.94)
            cr.move_to(x_cur, 12.2)
            cr.show_text(text)
            x_cur += cr.text_extents(text).x_advance + 14.0

        secs = min(HISTORY_MAX_POINTS * self.sample_interval_s, max(self.sample_interval_s, count * self.sample_interval_s))
        span_text = "2m live" if count >= HISTORY_MAX_POINTS else f"{secs}s live"
        span_ext = cr.text_extents(span_text)
        cr.set_source_rgba(0.68, 0.73, 0.81, 0.92)
        cr.move_to(pad_l + plot_w - span_ext.width, 12.2)
        cr.show_text(span_text)


class TrayService:
    """Exports org.kde.StatusNotifierItem and com.canonical.dbusmenu on the session bus."""

    def __init__(self, app: "ThinkFanApp") -> None:
        self.app = app
        self.conn: Gio.DBusConnection | None = None
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._sni_reg_id = 0
        self._menu_reg_id = 0
        self._owner_id = 0
        self._watcher_watch_id = 0
        self._name_acquired = False
        self._revision = 1
        self._label = "--W · --°C"
        self._label_guide = "99.9W · 99°C"
        self._menu_fingerprint = ""
        self._menu_items: list[tuple[int, dict[str, GLib.Variant], Callable[[], None] | None]] = []
        self._menu_handlers: dict[int, Callable[[], None]] = {}

        self._sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        self._menu_info = Gio.DBusNodeInfo.new_for_xml(DBUSMENU_XML).interfaces[0]

    def _icon_theme_dir(self) -> str:
        for candidate in (SYSTEM_ICON_DIR, APP_ICON_DIR, EXT_ICON_DIR):
            if (candidate / "thinkfan-symbolic.svg").exists() or (candidate / "fan-symbolic.svg").exists():
                return str(candidate)
        return str(APP_ICON_DIR)

    def _symbolic_icon_name(self) -> str:
        theme_dir = Path(self._icon_theme_dir())
        return "thinkfan-symbolic" if (theme_dir / "thinkfan-symbolic.svg").exists() else "fan-symbolic"

    def start(self) -> None:
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            self.conn = None
            return
        self._sni_reg_id = self.conn.register_object(
            SNI_PATH,
            self._sni_info,
            self._on_sni_call,
            self._on_sni_get_prop,
            None,
        )
        self._menu_reg_id = self.conn.register_object(
            MENU_PATH,
            self._menu_info,
            self._on_menu_call,
            self._on_menu_get_prop,
            None,
        )
        self._owner_id = Gio.bus_own_name_on_connection(
            self.conn,
            self.bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_name_acquired,
            None,
        )
        self._watcher_watch_id = Gio.bus_watch_name_on_connection(
            self.conn,
            "org.kde.StatusNotifierWatcher",
            Gio.BusNameWatcherFlags.NONE,
            lambda *_args: self._register_with_watcher() if self._name_acquired else None,
            None,
        )

    def _on_name_acquired(self, *_args: Any) -> None:
        self._name_acquired = True
        self._register_with_watcher()

    def stop(self) -> None:
        self._name_acquired = False
        if self._watcher_watch_id:
            Gio.bus_unwatch_name(self._watcher_watch_id)
            self._watcher_watch_id = 0
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
            self._owner_id = 0
        if self.conn:
            if self._sni_reg_id:
                self.conn.unregister_object(self._sni_reg_id)
                self._sni_reg_id = 0
            if self._menu_reg_id:
                self.conn.unregister_object(self._menu_reg_id)
                self._menu_reg_id = 0

    def _register_with_watcher(self) -> None:
        if not self.conn:
            return
        self.conn.call(
            "org.kde.StatusNotifierWatcher",
            "/StatusNotifierWatcher",
            "org.kde.StatusNotifierWatcher",
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self.bus_name,)),
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
            None,
        )

    @staticmethod
    def _fingerprint(items: list[tuple[int, dict[str, GLib.Variant], Callable[[], None] | None]]) -> str:
        summary = [
            (item_id, {k: v.unpack() for k, v in sorted(props.items())})
            for item_id, props, _cb in items
        ]
        return json.dumps(summary, sort_keys=True)

    def update(self, label: str, items: list[tuple[int, dict[str, GLib.Variant], Callable[[], None] | None]]) -> None:
        label_changed = label != self._label
        fp = self._fingerprint(items)
        menu_changed = fp != self._menu_fingerprint
        self._label = label
        self._menu_items = items
        self._menu_handlers = {item_id: cb for item_id, _props, cb in items if cb is not None}
        if not self.conn:
            return
        if label_changed:
            self.conn.emit_signal(
                None,
                SNI_PATH,
                "org.kde.StatusNotifierItem",
                "XAyatanaNewLabel",
                GLib.Variant("(ss)", (self._label, self._label_guide)),
            )
            self.conn.emit_signal(
                None,
                SNI_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant(
                    "(sa{sv}as)",
                    (
                        "org.kde.StatusNotifierItem",
                        {"XAyatanaLabel": GLib.Variant("s", self._label)},
                        [],
                    ),
                ),
            )
        if menu_changed:
            self._menu_fingerprint = fp
            self._revision += 1
            self.conn.emit_signal(
                None,
                MENU_PATH,
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (self._revision, 0)),
            )

    def _on_sni_get_prop(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        props: dict[str, GLib.Variant] = {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", "thinkfan"),
            "Title": GLib.Variant("s", "ThinkFan"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconThemePath": GLib.Variant("s", self._icon_theme_dir()),
            "Menu": GLib.Variant("o", MENU_PATH),
            "ItemIsMenu": GLib.Variant("b", False),
            "IconName": GLib.Variant("s", self._symbolic_icon_name()),
            "IconPixmap": GLib.Variant("a(iiay)", []),
            "OverlayIconName": GLib.Variant("s", ""),
            "OverlayIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionIconName": GLib.Variant("s", ""),
            "AttentionIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionMovieName": GLib.Variant("s", ""),
            "XAyatanaLabel": GLib.Variant("s", self._label),
            "XAyatanaLabelGuide": GLib.Variant("s", self._label_guide),
        }
        return props.get(prop)

    def _on_sni_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "ProvideXdgActivationToken":
            (token,) = params.unpack()
            self.app.set_activation_token(token)
        elif method in ("Activate", "SecondaryActivate", "XAyatanaSecondaryActivate"):
            self.app.toggle_window()
        invocation.return_value(None)

    def _on_menu_get_prop(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        props = {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", [self._icon_theme_dir()]),
        }
        return props.get(prop)

    def _filter_props(self, props: dict[str, GLib.Variant], wanted: list[str]) -> dict[str, GLib.Variant]:
        if not wanted:
            return props
        return {k: v for k, v in props.items() if k in wanted}

    def _layout_tuple(
        self, parent_id: int, depth: int, prop_names: list[str]
    ) -> tuple[int, dict[str, GLib.Variant], list[GLib.Variant]]:
        if parent_id == 0:
            children: list[GLib.Variant] = []
            if depth != 0:
                for item_id, props, _cb in self._menu_items:
                    children.append(GLib.Variant("(ia{sv}av)", (item_id, self._filter_props(props, prop_names), [])))
            root_props = {"children-display": GLib.Variant("s", "submenu")}
            return (0, self._filter_props(root_props, prop_names), children)

        for item_id, props, _cb in self._menu_items:
            if item_id == parent_id:
                return (item_id, self._filter_props(props, prop_names), [])
        return (parent_id, {}, [])

    def _on_menu_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "GetLayout":
            parent_id, depth, prop_names = params.unpack()
            layout = self._layout_tuple(parent_id, depth, prop_names)
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self._revision, layout)))
        elif method == "GetGroupProperties":
            ids, prop_names = params.unpack()
            by_id = {item_id: props for item_id, props, _cb in self._menu_items}
            rows = [(i, self._filter_props(by_id[i], prop_names)) for i in ids if i in by_id]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (rows,)))
        elif method == "GetProperty":
            item_id, name = params.unpack()
            if item_id == 0 and name == "children-display":
                invocation.return_value(GLib.Variant("(v)", (GLib.Variant("s", "submenu"),)))
                return
            for candidate_id, props, _cb in self._menu_items:
                if candidate_id == item_id and name in props:
                    invocation.return_value(GLib.Variant("(v)", (props[name],)))
                    return
            invocation.return_dbus_error("org.freedesktop.DBus.Error.InvalidArgs", f"Unknown property {name}")
        elif method == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                handler = self._menu_handlers.get(item_id)
                if handler:
                    GLib.idle_add(lambda fn=handler: (fn(), False)[1])
            invocation.return_value(None)
        elif method == "EventGroup":
            (events,) = params.unpack()
            for item_id, event_id, _data, _ts in events:
                if event_id == "clicked":
                    handler = self._menu_handlers.get(item_id)
                    if handler:
                        GLib.idle_add(lambda fn=handler: (fn(), False)[1])
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            self.app.refresh_status()
            invocation.return_value(GLib.Variant("(b)", (True,)))
        elif method == "AboutToShowGroup":
            (ids,) = params.unpack()
            self.app.refresh_status()
            invocation.return_value(GLib.Variant("(aiai)", (list(ids), [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)


class ThinkFanWindow(Adw.ApplicationWindow):
    def __init__(self, app: "ThinkFanApp", *, subtitle: str) -> None:
        super().__init__(application=app, title="ThinkFan")
        self.app_ref = app
        self.add_css_class("tf-window")
        self.set_default_size(488, -1)
        self.set_resizable(False)
        self.set_hide_on_close(True)

        esc = Gtk.EventControllerKey()
        esc.connect("key-pressed", self._on_key_pressed)
        self.add_controller(esc)
        self.connect("notify::visible", lambda *_args: self.app_ref.on_window_visibility_changed(self.get_visible()))

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.append(self._build_headerbar(subtitle))

        self.root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=13)
        self.root_box.add_css_class("tf-root")
        outer.append(self.root_box)

        # Upper zone: recessed Telemetry Cluster
        telemetry_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        telemetry_box.append(self._build_telemetry_hero())
        graph_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        graph_card.add_css_class("tf-graph-card")
        self.graph = TelemetryGraph()
        graph_card.append(self.graph)
        telemetry_box.append(graph_card)
        self.root_box.append(telemetry_box)

        # Inline status/action banner
        self.banner_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.banner_box.add_css_class("tf-banner")
        self.banner_box.set_visible(False)
        self.banner_label = Gtk.Label(xalign=0.0, wrap=True, hexpand=True)
        self.banner_action_btn = Gtk.Button(label="Enable Fan Control", valign=Gtk.Align.CENTER, visible=False)
        self.banner_action_btn.connect("clicked", lambda _b: self.app_ref.enable_thinkpad_fan())
        self.banner_dismiss_btn = Gtk.Button(label="Dismiss", valign=Gtk.Align.CENTER)
        self.banner_dismiss_btn.add_css_class("flat")
        self.banner_dismiss_btn.connect("clicked", lambda _b: self.app_ref.clear_notice())
        self.banner_box.append(self.banner_label)
        self.banner_box.append(self.banner_action_btn)
        self.banner_box.append(self.banner_dismiss_btn)
        self.root_box.append(self.banner_box)

        self.fan_buttons: dict[str, tuple[Gtk.Button, Gtk.Label]] = {}
        self.power_buttons: dict[str, tuple[Gtk.Button, Gtk.Label]] = {}
        self._fan_marks_key: str | None = None
        self._power_marks_key: str | None = None

        # Lower zone: lifted Control Deck
        controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        controls_box.append(self._build_fan_card())
        controls_box.append(self._build_power_card())
        self.root_box.append(controls_box)

        self.root_box.append(self._build_footer())
        self.set_content(outer)

    def _on_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.set_visible(False)
            return True
        return False

    def _load_symbolic_icon(self, icon_name: str, size: int) -> Gtk.Image:
        img = Gtk.Image.new_from_icon_name(icon_name)
        img.set_pixel_size(size)
        img.set_halign(Gtk.Align.CENTER)
        img.set_valign(Gtk.Align.CENTER)
        img.set_hexpand(True)
        img.set_vexpand(True)
        return img

    def _load_brand_icon(self, size: int) -> Gtk.Image:
        for base in (SYSTEM_ICON_DIR, HICOLOR_APPS_DIR, APP_ICON_DIR):
            path = base / "thinkfan.svg"
            if path.exists():
                img = Gtk.Image.new_from_file(str(path))
                img.set_pixel_size(size)
                return img
        img = Gtk.Image.new_from_icon_name("thinkfan")
        img.set_pixel_size(size)
        return img

    def _build_headerbar(self, subtitle: str) -> Adw.HeaderBar:
        bar = Adw.HeaderBar()
        bar.add_css_class("tf-headerbar")
        bar.set_show_start_title_buttons(False)
        bar.set_show_end_title_buttons(True)
        bar.set_decoration_layout(":close")
        bar.set_title_widget(Gtk.Box())

        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        brand.set_valign(Gtk.Align.CENTER)
        brand.append(self._load_brand_icon(32))

        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        titles.set_valign(Gtk.Align.CENTER)
        wordmark = Gtk.Label(label="ThinkFan", xalign=0.0)
        wordmark.add_css_class("tf-brand-title")
        self.hw_subtitle = Gtk.Label(label=subtitle, xalign=0.0)
        self.hw_subtitle.add_css_class("tf-brand-sub")
        titles.append(wordmark)
        titles.append(self.hw_subtitle)
        brand.append(titles)
        bar.pack_start(brand)

        self.live_pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        self.live_pill.add_css_class("tf-live-pill")
        self.live_pill.set_margin_end(4)
        dot = Gtk.Box(valign=Gtk.Align.CENTER)
        dot.add_css_class("tf-live-dot")
        self.live_pill_label = Gtk.Label(label="LIVE", valign=Gtk.Align.CENTER)
        self.live_pill.append(dot)
        self.live_pill.append(self.live_pill_label)
        bar.pack_end(self.live_pill)
        return bar

    def _build_metric_tile(
        self, kicker: str, unit: str, meter_cls: str
    ) -> tuple[Gtk.Box, Gtk.Label, Gtk.Label, Gtk.Label, Gtk.ProgressBar]:
        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, hexpand=True)
        tile.add_css_class("tf-tile")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        k_lbl = Gtk.Label(label=kicker, xalign=0.0, hexpand=True, valign=Gtk.Align.CENTER)
        k_lbl.add_css_class("tf-tile-kicker")
        badge = Gtk.Label(label="—", valign=Gtk.Align.CENTER)
        badge.add_css_class("tf-tile-status")
        top.append(k_lbl)
        top.append(badge)

        val_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        val_row.set_baseline_position(Gtk.BaselinePosition.BOTTOM)
        val_lbl = Gtk.Label(label="--", xalign=0.0, valign=Gtk.Align.BASELINE_FILL)
        val_lbl.add_css_class("tf-tile-value")
        unit_lbl = Gtk.Label(label=unit, xalign=0.0, valign=Gtk.Align.BASELINE_FILL)
        unit_lbl.add_css_class("tf-tile-unit")
        val_row.append(val_lbl)
        val_row.append(unit_lbl)

        sub_lbl = Gtk.Label(label="—", xalign=0.0)
        sub_lbl.add_css_class("tf-tile-sub")

        meter = Gtk.ProgressBar()
        meter.add_css_class("tf-meter")
        meter.add_css_class(meter_cls)

        for w in (top, val_row, sub_lbl, meter):
            tile.append(w)
        return tile, val_lbl, badge, sub_lbl, meter

    def _build_telemetry_hero(self) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True, hexpand=True)

        self.temp_tile, self.temp_val, self.temp_badge, self.temp_sub, self.temp_meter = self._build_metric_tile(
            "CPU TEMP", "°C", "tf-meter-cool"
        )
        self.power_tile, self.power_val, self.power_badge, self.power_sub, self.power_meter = self._build_metric_tile(
            "LIVE DRAW", "W", "tf-meter-power"
        )
        self.fan_tile, self.fan_val, self.fan_badge, self.fan_sub, self.fan_meter = self._build_metric_tile(
            "FAN SPEED", "RPM", "tf-meter-fan"
        )

        row.append(self.temp_tile)
        row.append(self.power_tile)
        row.append(self.fan_tile)
        return row

    def _build_segment_group(
        self,
        options: tuple[tuple[str, str, str], ...],
        store: dict[str, tuple[Gtk.Button, Gtk.Label]],
        on_click: Callable[[str], None],
    ) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3, homogeneous=True, hexpand=True)
        row.add_css_class("tf-segment-group")
        for opt_id, label, sub in options:
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            inner.set_valign(Gtk.Align.CENTER)
            inner.set_halign(Gtk.Align.CENTER)
            l_main = Gtk.Label(label=label)
            l_main.add_css_class("tf-seg-label")
            l_sub = Gtk.Label(label=sub)
            l_sub.add_css_class("tf-seg-sub")
            inner.append(l_main)
            inner.append(l_sub)

            btn = Gtk.Button(hexpand=True)
            btn.set_child(inner)
            btn.add_css_class("tf-seg-btn")
            btn.connect("clicked", lambda _b, mode=opt_id: on_click(mode))
            row.append(btn)
            store[opt_id] = (btn, l_sub)
        return row

    def _attach_drag_tracker(
        self, scale: Gtk.Scale, on_begin: Callable[[], None], on_end: Callable[[], None]
    ) -> None:
        # Gtk.GestureDrag tracks full pointer drag cleanly (unlike GestureClick, which cancels on drag).
        gesture = Gtk.GestureDrag()
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        gesture.connect("drag-begin", lambda *_args: on_begin())
        gesture.connect("drag-end", lambda *_args: on_end())
        scale.add_controller(gesture)

    def _make_step_button(self, icon_name: str, tooltip: str, cb: Callable[[], None]) -> Gtk.Button:
        btn = Gtk.Button.new_from_icon_name(icon_name)
        btn.set_valign(Gtk.Align.START)
        btn.add_css_class("tf-step-btn")
        btn.set_tooltip_text(tooltip)
        btn.connect("clicked", lambda _b: cb())
        return btn

    def _build_fan_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        card.add_css_class("tf-card")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon_pill = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.CENTER, hexpand=False)
        icon_pill.set_size_request(30, 30)
        icon_pill.add_css_class("tf-icon-pill")
        icon_pill.add_css_class("tf-icon-pill-fan")
        icon_pill.append(self._load_symbolic_icon("thinkfan-symbolic", 16))

        heading = Gtk.Label(label="Fan Speed", xalign=0.0, hexpand=True, valign=Gtk.Align.CENTER)
        heading.add_css_class("tf-card-title")
        self.fan_pill = Gtk.Label(label="Auto · EC", valign=Gtk.Align.CENTER)
        self.fan_pill.add_css_class("tf-card-pill")

        top.append(icon_pill)
        top.append(heading)
        top.append(self.fan_pill)

        seg = self._build_segment_group(FAN_OPTIONS, self.fan_buttons, self.app_ref.select_fan_mode)

        slider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_dec = self._make_step_button("list-remove-symbolic", "Decrease manual fan speed", lambda: self.app_ref.nudge_fan(-1))

        self.fan_adj = Gtk.Adjustment(value=57, lower=0, upper=100, step_increment=14, page_increment=14)
        self.fan_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.fan_adj, hexpand=True)
        self.fan_scale.set_draw_value(False)
        self.fan_scale.add_css_class("tf-scale")
        self.fan_scale.add_css_class("tf-scale-fan")
        self.fan_scale.connect("value-changed", lambda s: self.app_ref.on_fan_slider_changed(s.get_value()))
        self._attach_drag_tracker(self.fan_scale, self.app_ref.on_fan_drag_begin, self.app_ref.on_fan_drag_end)

        btn_inc = self._make_step_button("list-add-symbolic", "Increase manual fan speed", lambda: self.app_ref.nudge_fan(1))

        slider_row.append(btn_dec)
        slider_row.append(self.fan_scale)
        slider_row.append(btn_inc)

        self.fan_warn_label = Gtk.Label(
            label="Fan Off (Lvl 0) is locked out above 65°C; thermal guard restores Auto at 90–95°C.",
            xalign=0.0,
            wrap=True,
            visible=False,
        )
        self.fan_warn_label.add_css_class("tf-inline-warn")

        for child in (top, seg, slider_row, self.fan_warn_label):
            card.append(child)
        return card

    def _build_power_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        card.add_css_class("tf-card")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon_pill = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.CENTER, hexpand=False)
        icon_pill.set_size_request(30, 30)
        icon_pill.add_css_class("tf-icon-pill")
        icon_pill.add_css_class("tf-icon-pill-power")
        icon_pill.append(self._load_symbolic_icon("power-limit-symbolic", 16))

        heading = Gtk.Label(label="CPU Power Limit", xalign=0.0, hexpand=True, valign=Gtk.Align.CENTER)
        heading.add_css_class("tf-card-title")
        self.power_pill = Gtk.Label(label="Balanced · 15W", valign=Gtk.Align.CENTER)
        self.power_pill.add_css_class("tf-card-pill")

        top.append(icon_pill)
        top.append(heading)
        top.append(self.power_pill)

        seg = self._build_segment_group(POWER_OPTIONS, self.power_buttons, self.app_ref.select_power_mode)

        slider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_dec = self._make_step_button(
            "list-remove-symbolic", "Decrease manual power limit by 1 W", lambda: self.app_ref.nudge_power(-1)
        )

        self.power_adj = Gtk.Adjustment(value=15, lower=5, upper=35, step_increment=1, page_increment=5)
        self.power_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.power_adj, hexpand=True)
        self.power_scale.set_draw_value(False)
        self.power_scale.set_digits(0)
        self.power_scale.add_css_class("tf-scale")
        self.power_scale.add_css_class("tf-scale-power")
        self.power_scale.connect("value-changed", lambda s: self.app_ref.on_power_slider_changed(s.get_value()))
        self._attach_drag_tracker(self.power_scale, self.app_ref.on_power_drag_begin, self.app_ref.on_power_drag_end)

        btn_inc = self._make_step_button(
            "list-add-symbolic", "Increase manual power limit by 1 W", lambda: self.app_ref.nudge_power(1)
        )

        slider_row.append(btn_dec)
        slider_row.append(self.power_scale)
        slider_row.append(btn_inc)

        for child in (top, seg, slider_row):
            card.append(child)
        return card

    def _build_footer(self) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("tf-footer")

        chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, hexpand=True, valign=Gtk.Align.CENTER)
        self.meta_backend = Gtk.Label(label="ThinkPad EC · RAPL", valign=Gtk.Align.CENTER)
        self.meta_backend.add_css_class("tf-meta-chip")
        self.meta_sync = Gtk.Label(label="throttled · AC", valign=Gtk.Align.CENTER, visible=False)
        self.meta_sync.add_css_class("tf-meta-chip")
        self.meta_guard = Gtk.Label(label="Watchdog 30s", valign=Gtk.Align.CENTER, visible=False)
        self.meta_guard.add_css_class("tf-meta-chip")
        for c in (self.meta_backend, self.meta_sync, self.meta_guard):
            chips.append(c)

        reset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        reset_icon = Gtk.Image.new_from_icon_name("edit-undo-symbolic")
        reset_icon.set_pixel_size(13)
        reset_box.append(reset_icon)
        reset_box.append(Gtk.Label(label="Reset to Auto"))
        reset_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        reset_btn.set_child(reset_box)
        reset_btn.add_css_class("tf-reset-btn")
        reset_btn.connect("clicked", lambda _b: self.app_ref.reset_auto())

        row.append(chips)
        row.append(reset_btn)
        return row

    def update_marks(
        self, is_tp: bool, max_level: int, min_w: int, max_w: int, preset_watts: tuple[int, int, int]
    ) -> None:
        fan_key = f"{is_tp}:{max_level}"
        if fan_key != self._fan_marks_key:
            self._fan_marks_key = fan_key
            self.fan_scale.clear_marks()
            if is_tp:
                self.fan_adj.set_step_increment(100.0 / max_level)
                labeled = {0: "Off", 2: "Lvl 2", 4: "Lvl 4", max_level: "High"}
                for lvl in range(max_level + 1):
                    pos = (lvl * 100.0) / max_level
                    self.fan_scale.add_mark(pos, Gtk.PositionType.BOTTOM, labeled.get(lvl))
            else:
                self.fan_adj.set_step_increment(5)
                for pct, lbl in ((0, "0%"), (25, None), (50, "50%"), (75, None), (100, "100%")):
                    self.fan_scale.add_mark(pct, Gtk.PositionType.BOTTOM, lbl)

        power_key = f"{min_w}:{max_w}:{preset_watts}"
        if power_key != self._power_marks_key:
            self._power_marks_key = power_key
            self.power_adj.set_lower(min_w)
            self.power_adj.set_upper(max_w)
            self.power_scale.clear_marks()
            # Show end bounds + well-separated preset marks directly under their exact positions.
            ticks: dict[int, str] = {min_w: f"{min_w}W", max_w: f"{max_w}W"}
            for w in preset_watts:
                cw = clamp(w, min_w, max_w)
                if all(abs(cw - existing) >= 4 for existing in ticks):
                    ticks[cw] = f"{cw}W"
                elif cw not in ticks:
                    ticks[cw] = ""
            for w, lbl in sorted(ticks.items()):
                self.power_scale.add_mark(w, Gtk.PositionType.BOTTOM, lbl or None)


def build_demo_fixture(mode: str) -> tuple[dict[str, Any], list[tuple[float, float, float]]]:
    base_presets_fan = {
        "quiet": {"label": "Quiet", "level": "2", "percent": 29},
        "auto": {"label": "Auto", "level": "auto", "percent": 57},
        "max": {"label": "Max", "level": "full-speed", "percent": 100},
    }
    base_presets_pwr = {
        "saver": {"label": "Saver", "pl1_w": 10, "pl2_w": 18, "platform_profile": "low-power"},
        "balanced": {"label": "Balanced", "pl1_w": 15, "pl2_w": 30, "platform_profile": "balanced"},
        "boost": {"label": "Boost", "pl1_w": 28, "pl2_w": 51, "platform_profile": "performance"},
    }
    if mode == "manual":
        history = [
            (
                18.5 + 3.4 * math.sin(i * 0.22) + (i * 0.04),
                68.5 + 4.8 * math.sin(i * 0.16 + 0.5),
                3350.0 + 330.0 * math.sin(i * 0.22 + 0.3) + i * 3.0,
            )
            for i in range(59)
        ] + [(21.8, 73.0, 3620.0)]
        status = {
            "ok": True,
            "sampler_watchdog": True,
            "cpu": {"clock_mhz": 3620, "max_clock_mhz": 4900},
            "fan": {
                "backend": "thinkpad",
                "status": "enabled",
                "rpm": 4120,
                "level": "4",
                "max_level": 7,
                "quiet_level": 2,
                "percent": 57,
                "fan_control_enabled": True,
                "writable": True,
                "temp_c": 73.0,
                "watchdog_seconds": 30,
                "presets": base_presets_fan,
            },
            "power": {
                "backend": "intel-rapl",
                "pl1_w": 22.0,
                "pl2_w": 35.0,
                "live_w": 21.8,
                "live_source": "intel-rapl:0",
                "live_scope": "cpu",
                "nominal_tdp_w": 15.0,
                "min_w": 5,
                "max_w": 35,
                "max_pl2_w": 51,
                "platform_profile": "performance",
                "lap_mode": False,
                "throttled_active": True,
                "throttled_section": "AC",
                "writable": True,
                "presets": base_presets_pwr,
            },
            "state": {
                "fan_mode": "manual",
                "fan_manual_pct": 57,
                "power_mode": "manual",
                "power_manual_w": 22,
            },
        }
        return status, history

    if mode == "hot":
        history = [
            (
                21.5 + 9.5 * (1.0 - math.exp(-i / 14.0)) + 1.4 * math.sin(i * 0.35),
                74.0 + 20.0 * (1.0 - math.exp(-i / 18.0)),
                4300.0 - 640.0 * (1.0 - math.exp(-i / 20.0)) + 45.0 * math.sin(i * 0.5),
            )
            for i in range(59)
        ] + [(31.4, 94.0, 3640.0)]
        status = {
            "ok": True,
            "sampler_watchdog": True,
            "cpu": {"clock_mhz": 3640, "max_clock_mhz": 4900},
            "fan": {
                "backend": "thinkpad",
                "status": "enabled",
                "rpm": 6890,
                "level": "full-speed",
                "max_level": 7,
                "quiet_level": 2,
                "percent": 100,
                "fan_control_enabled": True,
                "writable": True,
                "temp_c": 94.0,
                "watchdog_seconds": 30,
                "presets": base_presets_fan,
            },
            "power": {
                "backend": "intel-rapl",
                "pl1_w": 28.0,
                "pl2_w": 51.0,
                "live_w": 31.4,
                "live_source": "intel-rapl:0",
                "live_scope": "cpu",
                "nominal_tdp_w": 15.0,
                "min_w": 5,
                "max_w": 35,
                "max_pl2_w": 51,
                "platform_profile": "performance",
                "lap_mode": False,
                "throttled_active": True,
                "throttled_section": "AC",
                "writable": True,
                "presets": base_presets_pwr,
            },
            "state": {
                "fan_mode": "max",
                "fan_manual_pct": 100,
                "power_mode": "boost",
                "power_manual_w": 28,
            },
        }
        return status, history

    # Default: balanced
    history = [
        (
            24.5 - 9.7 * (1.0 - math.exp(-i / 12.0)) + 0.9 * math.sin(i * 0.32),
            78.5 - 10.5 * (1.0 - math.exp(-i / 14.0)),
            4150.0 - 1080.0 * (1.0 - math.exp(-i / 12.0)) + 90.0 * math.sin(i * 0.32),
        )
        for i in range(59)
    ] + [(14.8, 68.0, 3080.0)]
    status = {
        "ok": True,
        "sampler_watchdog": True,
        "cpu": {"clock_mhz": 3080, "max_clock_mhz": 4900},
        "fan": {
            "backend": "thinkpad",
            "status": "enabled",
            "rpm": 3480,
            "level": "auto",
            "max_level": 7,
            "quiet_level": 2,
            "percent": 49,
            "fan_control_enabled": True,
            "writable": True,
            "temp_c": 68.0,
            "watchdog_seconds": 30,
            "presets": base_presets_fan,
        },
        "power": {
            "backend": "intel-rapl",
            "pl1_w": 15.0,
            "pl2_w": 30.0,
            "live_w": 14.8,
            "live_source": "intel-rapl:0",
            "live_scope": "cpu",
            "nominal_tdp_w": 15.0,
            "min_w": 5,
            "max_w": 35,
            "max_pl2_w": 51,
            "platform_profile": "balanced",
            "lap_mode": False,
            "throttled_active": True,
            "throttled_section": "AC",
            "writable": True,
            "presets": base_presets_pwr,
        },
        "state": {
            "fan_mode": "auto",
            "fan_manual_pct": 57,
            "power_mode": "balanced",
            "power_manual_w": 15,
        },
    }
    return status, history


class ThinkFanApp(Adw.Application):
    def __init__(
        self,
        *,
        show_on_start: bool = False,
        screenshot_path: str | None = None,
        demo_state: str | None = None,
    ) -> None:
        is_demo = bool(screenshot_path or demo_state)
        flags = (
            Gio.ApplicationFlags.NON_UNIQUE
            if is_demo
            else Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        )
        super().__init__(application_id="org.local.ThinkFan", flags=flags)
        self._show_on_start = show_on_start or bool(screenshot_path)
        self._screenshot_path = screenshot_path
        self._demo_state = demo_state
        self._is_demo = is_demo

        prefs = load_prefs()
        self.fan_mode: str = prefs["fan_mode"]
        self.fan_manual_pct: int = prefs["fan_manual_pct"]
        self.power_mode: str = prefs["power_mode"]
        self.power_manual_w: int = prefs["power_manual_w"]

        self.status: dict[str, Any] | None = None
        self.notice: tuple[str, str] | None = None
        self._synced = False
        self._updating_ui = False
        self._fan_dragging = False
        self._power_dragging = False
        self._activation_token: str | None = None
        self._quitting = False
        self._screenshot_retries = 0

        self._poll_lock = threading.Lock()
        self._poll_inflight = False
        self._watchdog_inflight = False
        self._cmd_lock = threading.Lock()
        self._fan_running = False
        self._fan_pending: list[str] | None = None
        self._power_running = False
        self._power_pending: list[str] | None = None
        self._enabling_fan = False
        self._cmd_seq = 0

        self._poll_timer_id = 0
        self._watchdog_timer_id = 0
        self._fan_debounce_id = 0
        self._power_debounce_id = 0

        self.window: ThinkFanWindow | None = None
        self.tray = TrayService(self)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        if not self._is_demo:
            self.hold()
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)

        display = Gdk.Display.get_default()
        if display:
            provider = Gtk.CssProvider()
            provider.load_from_string(APP_CSS)
            Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

            icon_theme = Gtk.IconTheme.get_for_display(display)
            for icon_dir in (SYSTEM_ICON_DIR, HICOLOR_APPS_DIR, APP_ICON_DIR, EXT_ICON_DIR):
                if icon_dir.is_dir():
                    icon_theme.add_search_path(str(icon_dir))

        if self._screenshot_path:
            gtk_settings = Gtk.Settings.get_default()
            if gtk_settings is not None:
                gtk_settings.set_property("gtk-enable-animations", False)

        subtitle = "X1 Carbon Gen 8 · i7-10510U" if self._is_demo else detect_hardware_subtitle()
        self.window = ThinkFanWindow(self, subtitle=subtitle)

        if self._is_demo:
            status, history = build_demo_fixture(self._demo_state or "balanced")
            self.status = status
            self._sync_fan_mode(force=True)
            self._sync_power_mode(force=True)
            self._synced = True
            for live_w, temp_c, clock_mhz in history:
                self.window.graph.push(
                    live_w,
                    temp_c,
                    clock_mhz,
                    pl1_w=status["power"]["pl1_w"],
                    max_w=status["power"]["max_w"],
                    max_clock_mhz=status["cpu"]["max_clock_mhz"],
                )
            if self._screenshot_path:
                self.window.root_box.set_can_target(False)
            self._render_window()
            return

        self.tray.start()
        self._schedule_poll(POLL_CLOSED_SECONDS)
        self._watchdog_timer_id = GLib.timeout_add_seconds(WATCHDOG_INTERVAL_SECONDS, self._on_watchdog_tick)

        add_unix_signal = GLibUnix.signal_add if GLibUnix is not None else GLib.unix_signal_add
        add_unix_signal(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_signal_quit)
        add_unix_signal(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_signal_quit)

        self._render()
        self.refresh_status()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        argv = command_line.get_arguments()
        is_remote = command_line.get_is_remote()
        if is_remote or "--show" in argv[1:] or self._show_on_start:
            self._show_on_start = False
            self.show_window()
        return 0

    def do_activate(self) -> None:
        if self._screenshot_path and self.window:
            self.window.present()
            self.window.set_focus(None)
            GLib.timeout_add(250, self._capture_screenshot)
            return
        if self._is_demo and self.window:
            self.window.present()
            self.window.set_focus(None)
            return
        self.show_window()

    def _capture_screenshot(self) -> bool:
        if not self.window or not self._screenshot_path:
            self.quit()
            return GLib.SOURCE_REMOVE
        self.window.set_focus(None)
        w, h = self.window.get_width(), self.window.get_height()
        if w <= 0 or h <= 0:
            self._screenshot_retries += 1
            if self._screenshot_retries > 20:
                print("Timed out waiting for window allocation.", file=sys.stderr)
                self.quit()
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE
        scale = 2.0
        paintable = Gtk.WidgetPaintable.new(self.window)
        snap = Gtk.Snapshot.new()
        snap.scale(scale, scale)
        paintable.snapshot(snap, w, h)
        node = snap.to_node()
        if node is None:
            print("Failed to build render node for screenshot.", file=sys.stderr)
            self.quit()
            return GLib.SOURCE_REMOVE
        renderer = Gsk.CairoRenderer.new()
        renderer.realize(None)
        rect = Graphene.Rect().init(0, 0, w * scale, h * scale)
        tex = renderer.render_texture(node, rect)
        out = Path(self._screenshot_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tex.save_to_png(str(out))
        renderer.unrealize()
        print(f"Saved {int(w * scale)}x{int(h * scale)} screenshot to {out}")
        self.quit()
        return GLib.SOURCE_REMOVE

    def _on_signal_quit(self) -> bool:
        self.quit_cleanly(reset_fan=False)
        return GLib.SOURCE_REMOVE

    def quit_cleanly(self, *, reset_fan: bool = True) -> None:
        if self._quitting:
            return
        self._quitting = True
        for attr in ("_poll_timer_id", "_watchdog_timer_id", "_fan_debounce_id", "_power_debounce_id"):
            tid = getattr(self, attr)
            if tid:
                GLib.Source.remove(tid)
                setattr(self, attr, 0)
        self.tray.stop()
        if self.window:
            self.window.set_visible(False)

        should_reset = (
            reset_fan
            and not self._is_demo
            and helper_installed()
            and self.fan_mode in FIXED_FAN_MODES
            and bool((self.status or {}).get("fan", {}).get("writable"))
        )
        if should_reset:
            def _bg_reset_and_quit() -> None:
                try:
                    run_helper(["set-fan", "auto"], privileged=True)
                finally:
                    GLib.idle_add(self._finish_quit)

            threading.Thread(target=_bg_reset_and_quit, daemon=True).start()
            return

        self._finish_quit()

    def _finish_quit(self) -> bool:
        if not self._is_demo:
            self.release()
        self.quit()
        return GLib.SOURCE_REMOVE

    def set_activation_token(self, token: str) -> None:
        self._activation_token = token or None

    def show_window(self) -> None:
        if not self.window or self._quitting:
            return
        if self._activation_token:
            self.window.set_startup_id(self._activation_token)
            self._activation_token = None
        self.window.present()
        self.window.set_focus(None)
        if not self._is_demo:
            self.refresh_status()

    def toggle_window(self) -> None:
        if not self.window or self._quitting:
            return
        if self.window.get_visible():
            self.window.set_visible(False)
        else:
            self.show_window()

    def on_window_visibility_changed(self, visible: bool) -> None:
        if not self._is_demo and not self._quitting:
            self._schedule_poll(POLL_OPEN_SECONDS if visible else POLL_CLOSED_SECONDS)

    def _schedule_poll(self, seconds: int) -> None:
        if self._poll_timer_id:
            GLib.Source.remove(self._poll_timer_id)
        self._poll_timer_id = GLib.timeout_add_seconds(seconds, self._on_poll_tick)

    def _on_poll_tick(self) -> bool:
        self.refresh_status()
        return GLib.SOURCE_CONTINUE

    def _on_watchdog_tick(self) -> bool:
        if self._quitting or (self.status or {}).get("sampler_watchdog") or self._watchdog_inflight:
            return GLib.SOURCE_CONTINUE
        fan = (self.status or {}).get("fan", {})
        if (
            helper_installed()
            and fan.get("backend") == "thinkpad"
            and fan.get("fan_control_enabled")
            and self.fan_mode in FIXED_FAN_MODES
            and not self._fan_running
        ):
            self._watchdog_inflight = True
            threading.Thread(target=self._run_watchdog_bg, daemon=True).start()
        return GLib.SOURCE_CONTINUE

    def _run_watchdog_bg(self) -> None:
        try:
            res = run_helper(["ping-watchdog"], privileged=True)
            GLib.idle_add(self._on_watchdog_done, res)
        finally:
            GLib.idle_add(self._clear_watchdog_inflight)

    def _clear_watchdog_inflight(self) -> bool:
        self._watchdog_inflight = False
        return GLib.SOURCE_REMOVE

    def _on_watchdog_done(self, res: dict[str, Any]) -> bool:
        if self._quitting:
            return GLib.SOURCE_REMOVE
        if res.get("ok"):
            self._apply_poll_status(res, push_history=False)
        return GLib.SOURCE_REMOVE

    def refresh_status(self) -> None:
        if self._is_demo or self._quitting:
            return
        with self._poll_lock:
            if self._poll_inflight:
                return
            self._poll_inflight = True
        seq = self._cmd_seq
        threading.Thread(target=self._poll_bg, args=(seq,), daemon=True).start()

    def _poll_bg(self, seq: int) -> None:
        try:
            res = read_status_fast()
            GLib.idle_add(self._on_poll_done, res, seq)
        finally:
            with self._poll_lock:
                self._poll_inflight = False

    def _on_poll_done(self, data: dict[str, Any], seq: int) -> bool:
        if self._quitting:
            return GLib.SOURCE_REMOVE
        # Drop stale poll snapshots captured before a newer command finished.
        if seq < self._cmd_seq:
            return GLib.SOURCE_REMOVE
        if data.get("ok"):
            self._apply_poll_status(data, push_history=True)
        return GLib.SOURCE_REMOVE

    def _apply_poll_status(self, data: dict[str, Any], *, push_history: bool) -> None:
        self.status = data
        if data.get("message"):
            self.notice = ("warn", str(data["message"]))
        elif data.get("state", {}).get("thermal_override") and not self.notice:
            t = data["state"].get("thermal_override_temp_c")
            suffix = f" at {round(t)}°C" if t is not None else ""
            self.notice = ("warn", f"Thermal guard restored fan to Auto{suffix}.")

        # Re-sync each axis on every poll unless the user is actively interacting with that axis.
        self._sync_fan_mode(force=False)
        self._sync_power_mode(force=False)
        self._synced = True

        if push_history and self.window:
            pwr = data.get("power") or {}
            fan = data.get("fan") or {}
            cpu = data.get("cpu") or {}
            live_w = pwr.get("live_w") if pwr.get("live_scope", "cpu") == "cpu" else None
            self.window.graph.push(
                live_w,
                fan.get("temp_c"),
                cpu.get("clock_mhz"),
                pl1_w=pwr.get("pl1_w"),
                max_w=pwr.get("max_w", 35),
                max_clock_mhz=cpu.get("max_clock_mhz"),
            )
        self._render()

    def _is_thinkpad(self) -> bool:
        return (self.status or {}).get("fan", {}).get("backend", "thinkpad") == "thinkpad"

    def _fan_max_level(self) -> int:
        return int((self.status or {}).get("fan", {}).get("max_level", 7))

    def _power_bounds(self) -> tuple[int, int, float]:
        pwr = (self.status or {}).get("power", {})
        min_w = int(pwr.get("min_w", 5))
        max_w = max(min_w + 1, int(pwr.get("max_w", 35)))
        tdp = float(pwr.get("nominal_tdp_w") or 15.0)
        return min_w, max_w, tdp

    def _power_preset_w(self, mode: str) -> int:
        presets = (self.status or {}).get("power", {}).get("presets", {})
        if mode in presets and isinstance(presets[mode].get("pl1_w"), (int, float)):
            return int(round(presets[mode]["pl1_w"]))
        return {"saver": 10, "balanced": 15, "boost": 28}.get(mode, 15)

    def _fan_preset_pct(self, mode: str) -> int:
        presets = (self.status or {}).get("fan", {}).get("presets", {})
        if mode in presets and isinstance(presets[mode].get("percent"), (int, float)):
            return int(round(presets[mode]["percent"]))
        return {"quiet": 29, "auto": 57, "max": 100}.get(mode, 57)

    def _sync_fan_mode(self, *, force: bool) -> None:
        if not self.status:
            return
        with self._cmd_lock:
            busy = self._fan_running or self._fan_pending is not None
        if not force and (self._fan_dragging or busy or self._fan_debounce_id):
            return
        state = self.status.get("state") or {}
        fan = self.status.get("fan") or {}
        if fan.get("backend") == "thinkpad" and fan.get("level") == "auto":
            self.fan_mode = "auto"
        elif state.get("fan_mode") in VALID_FAN_MODES:
            self.fan_mode = state["fan_mode"]
        elif fan.get("level") in ("full-speed", "disengaged"):
            self.fan_mode = "max"
        elif fan.get("backend") == "thinkpad" and fan.get("level") == str(fan.get("quiet_level", 2)):
            self.fan_mode = "quiet"
        elif fan.get("backend") not in (None, "none"):
            self.fan_mode = "manual"
        if isinstance(state.get("fan_manual_pct"), (int, float)):
            self.fan_manual_pct = clamp(round(state["fan_manual_pct"]), 0, 100)

    def _sync_power_mode(self, *, force: bool) -> None:
        if not self.status:
            return
        with self._cmd_lock:
            busy = self._power_running or self._power_pending is not None
        if not force and (self._power_dragging or busy or self._power_debounce_id):
            return
        state = self.status.get("state") or {}
        pwr = self.status.get("power") or {}
        min_w, max_w, _tdp = self._power_bounds()
        if state.get("power_mode") in VALID_POWER_MODES:
            self.power_mode = state["power_mode"]
        else:
            mapped = {"low-power": "saver", "balanced": "balanced", "performance": "boost"}.get(
                pwr.get("platform_profile", "")
            )
            if mapped:
                self.power_mode = mapped
        if isinstance(state.get("power_manual_w"), (int, float)):
            self.power_manual_w = clamp(round(state["power_manual_w"]), min_w, max_w)
        elif isinstance(pwr.get("pl1_w"), (int, float)) and not self._synced:
            self.power_manual_w = clamp(round(pwr["pl1_w"]), min_w, max_w)

    def _persist(self) -> None:
        if self._is_demo:
            return
        save_prefs(
            {
                "fan_mode": self.fan_mode,
                "fan_manual_pct": self.fan_manual_pct,
                "power_mode": self.power_mode,
                "power_manual_w": self.power_manual_w,
            }
        )

    def clear_notice(self) -> None:
        self.notice = None
        self._render()

    def _ensure_can_mutate_fan(self) -> bool:
        if self._is_demo:
            return True
        if not helper_installed():
            self.notice = ("warn", f"System helper not installed at {SYSTEM_HELPER}. Run sudo ./install.sh first.")
            self._sync_fan_mode(force=True)
            self._render()
            return False
        fan = (self.status or {}).get("fan") or {}
        if fan.get("backend") in (None, "none"):
            self.notice = ("error", "No controllable fan interface was detected on this system.")
            self._render()
            return False
        if fan.get("backend") == "thinkpad" and not fan.get("fan_control_enabled"):
            self.notice = ("warn", "ThinkPad fan control is locked (fan_control=N). Click Enable Fan Control above.")
            self._sync_fan_mode(force=True)
            self._render()
            return False
        return True

    def _ensure_can_mutate_power(self, *, require_manual: bool = False) -> bool:
        if self._is_demo:
            return True
        if not helper_installed():
            self.notice = ("warn", f"System helper not installed at {SYSTEM_HELPER}. Run sudo ./install.sh first.")
            self._sync_power_mode(force=True)
            self._render()
            return False
        pwr = (self.status or {}).get("power") or {}
        if pwr.get("backend") in (None, "none"):
            self.notice = ("error", "No controllable CPU power limit interface was detected.")
            self._render()
            return False
        if require_manual and pwr.get("backend") != "intel-rapl":
            self.notice = ("warn", "Manual watt slider requires Intel RAPL support.")
            self._sync_power_mode(force=True)
            self._render()
            return False
        return True

    def enable_thinkpad_fan(self) -> None:
        if self._is_demo or self._enabling_fan or not helper_installed():
            return
        self._enabling_fan = True
        self._render_window()

        def _bg() -> None:
            res = run_helper(["enable-thinkpad-fan"], privileged=True)
            GLib.idle_add(self._on_enable_fan_done, res)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_enable_fan_done(self, res: dict[str, Any]) -> bool:
        self._enabling_fan = False
        if self._quitting:
            return GLib.SOURCE_REMOVE
        if res.get("ok"):
            self._cmd_seq += 1
            self.status = res
            if res.get("message"):
                self.notice = ("warn", str(res["message"]))
            self._sync_fan_mode(force=False)
        else:
            self.notice = ("error", str(res.get("error", "Failed enabling ThinkPad fan control.")))
        self._render()
        return GLib.SOURCE_REMOVE

    def _queue_fan(self, args: list[str]) -> None:
        if self._is_demo:
            return
        with self._cmd_lock:
            self._fan_pending = args
            if self._fan_running:
                return
            self._fan_running = True
        self._render()
        threading.Thread(target=self._drain_fan_queue, daemon=True).start()

    def _drain_fan_queue(self) -> None:
        try:
            while True:
                with self._cmd_lock:
                    args = self._fan_pending
                    self._fan_pending = None
                    if args is None:
                        return
                res = run_helper(args, privileged=True)
                GLib.idle_add(self._on_cmd_done, "fan", res)
        finally:
            with self._cmd_lock:
                self._fan_running = False
            GLib.idle_add(self._on_queue_idle, "fan")

    def _queue_power(self, args: list[str]) -> None:
        if self._is_demo:
            return
        with self._cmd_lock:
            self._power_pending = args
            if self._power_running:
                return
            self._power_running = True
        self._render()
        threading.Thread(target=self._drain_power_queue, daemon=True).start()

    def _drain_power_queue(self) -> None:
        try:
            while True:
                with self._cmd_lock:
                    args = self._power_pending
                    self._power_pending = None
                    if args is None:
                        return
                res = run_helper(args, privileged=True)
                GLib.idle_add(self._on_cmd_done, "power", res)
        finally:
            with self._cmd_lock:
                self._power_running = False
            GLib.idle_add(self._on_queue_idle, "power")

    def _on_cmd_done(self, axis: str, res: dict[str, Any]) -> bool:
        if self._quitting:
            return GLib.SOURCE_REMOVE
        self._cmd_seq += 1
        if res.get("ok"):
            self.status = res
            if res.get("warning"):
                self.notice = ("warn", str(res["warning"]))
        else:
            self.notice = ("error", str(res.get("error", "Command failed.")))
            if axis == "fan":
                self._sync_fan_mode(force=True)
            else:
                self._sync_power_mode(force=True)
        self._render()
        return GLib.SOURCE_REMOVE

    def _on_queue_idle(self, axis: str) -> bool:
        if self._quitting:
            return GLib.SOURCE_REMOVE
        if axis == "fan":
            self._sync_fan_mode(force=False)
        else:
            self._sync_power_mode(force=False)
        self._render()
        return GLib.SOURCE_REMOVE

    def select_fan_mode(self, mode: str) -> None:
        if self._screenshot_path:
            return
        if not self._ensure_can_mutate_fan():
            return
        if self._fan_debounce_id:
            GLib.Source.remove(self._fan_debounce_id)
            self._fan_debounce_id = 0
        self.notice = None
        self.fan_mode = mode
        self._persist()
        self._render()
        if mode == "manual":
            self._queue_fan(["set-fan", "manual", str(self.fan_manual_pct)])
        else:
            self._queue_fan(["set-fan", "preset", mode])

    def nudge_fan(self, delta: int) -> None:
        if self._screenshot_path:
            return
        fan = (self.status or {}).get("fan", {})
        if self._is_thinkpad():
            max_lvl = self._fan_max_level()
            if self.fan_mode == "manual":
                base_pct = self.fan_manual_pct
            elif self.fan_mode == "auto" and isinstance(fan.get("percent"), (int, float)):
                base_pct = int(fan["percent"])
            else:
                base_pct = self._fan_preset_pct(self.fan_mode)
            cur = pct_to_tp_level(base_pct, max_lvl)
            self.fan_manual_pct = tp_level_to_pct(clamp(cur + delta, 0, max_lvl), max_lvl)
        else:
            base_pct = self.fan_manual_pct if self.fan_mode == "manual" else int(fan.get("percent") or 50)
            self.fan_manual_pct = clamp(base_pct + delta * 5, 0, 100)
        self.select_fan_mode("manual")

    def on_fan_drag_begin(self) -> None:
        if self._screenshot_path:
            return
        self._fan_dragging = True
        if self._fan_debounce_id:
            GLib.Source.remove(self._fan_debounce_id)
            self._fan_debounce_id = 0

    def on_fan_slider_changed(self, value: float) -> None:
        if self._updating_ui or self._screenshot_path:
            return
        raw = clamp(round(value), 0, 100)
        self.fan_manual_pct = (
            tp_level_to_pct(pct_to_tp_level(raw, self._fan_max_level()), self._fan_max_level())
            if self._is_thinkpad()
            else raw
        )
        self.fan_mode = "manual"
        # Never call set_value re-entrantly inside value-changed (allows smooth scroll/key stepping).
        self._render_window(update_fan_slider=False)
        if not self._fan_dragging:
            if self._fan_debounce_id:
                GLib.Source.remove(self._fan_debounce_id)
            self._fan_debounce_id = GLib.timeout_add(SLIDER_DEBOUNCE_MS, self._commit_fan_debounced)

    def _commit_fan_debounced(self) -> bool:
        self._fan_debounce_id = 0
        self.select_fan_mode("manual")
        return GLib.SOURCE_REMOVE

    def on_fan_drag_end(self) -> None:
        if not self._fan_dragging:
            return
        self._fan_dragging = False
        self.select_fan_mode("manual")

    def select_power_mode(self, mode: str) -> None:
        if self._screenshot_path:
            return
        if not self._ensure_can_mutate_power(require_manual=(mode == "manual")):
            return
        if self._power_debounce_id:
            GLib.Source.remove(self._power_debounce_id)
            self._power_debounce_id = 0
        self.notice = None
        min_w, max_w, _tdp = self._power_bounds()
        self.power_mode = mode
        self.power_manual_w = clamp(self.power_manual_w, min_w, max_w)
        self._persist()
        self._render()
        if mode == "manual":
            self._queue_power(["set-power", "manual", str(self.power_manual_w)])
        else:
            self._queue_power(["set-power", "preset", mode])

    def nudge_power(self, delta_w: int) -> None:
        if self._screenshot_path:
            return
        min_w, max_w, _tdp = self._power_bounds()
        base = self.power_manual_w if self.power_mode == "manual" else self._power_preset_w(self.power_mode)
        self.power_manual_w = clamp(base + delta_w, min_w, max_w)
        self.select_power_mode("manual")

    def on_power_drag_begin(self) -> None:
        if self._screenshot_path:
            return
        self._power_dragging = True
        if self._power_debounce_id:
            GLib.Source.remove(self._power_debounce_id)
            self._power_debounce_id = 0

    def on_power_slider_changed(self, value: float) -> None:
        if self._updating_ui or self._screenshot_path:
            return
        min_w, max_w, _tdp = self._power_bounds()
        self.power_manual_w = clamp(round(value), min_w, max_w)
        self.power_mode = "manual"
        self._render_window(update_power_slider=False)
        if not self._power_dragging:
            if self._power_debounce_id:
                GLib.Source.remove(self._power_debounce_id)
            self._power_debounce_id = GLib.timeout_add(SLIDER_DEBOUNCE_MS, self._commit_power_debounced)

    def _commit_power_debounced(self) -> bool:
        self._power_debounce_id = 0
        self.select_power_mode("manual")
        return GLib.SOURCE_REMOVE

    def on_power_drag_end(self) -> None:
        if not self._power_dragging:
            return
        self._power_dragging = False
        self.select_power_mode("manual")

    def reset_auto(self) -> None:
        if self._screenshot_path:
            return
        if self._is_demo or (helper_installed() and (self.status or {}).get("fan", {}).get("writable")):
            self.select_fan_mode("auto")
        if self._is_demo or (helper_installed() and (self.status or {}).get("power", {}).get("writable")):
            self.select_power_mode("balanced")

    def _format_panel_label(self) -> str:
        fan = (self.status or {}).get("fan", {})
        pwr = (self.status or {}).get("power", {})
        parts: list[str] = []
        live_w = pwr.get("live_w")
        if live_w is not None:
            parts.append(f"{float(live_w):.1f}W")
        temp_c = fan.get("temp_c")
        if temp_c is not None:
            parts.append(f"{round(temp_c)}°C")
        return " · ".join(parts) if parts else "--W · --°C"

    def _build_menu_items(self) -> list[tuple[int, dict[str, GLib.Variant], Callable[[], None] | None]]:
        fan = (self.status or {}).get("fan", {})
        pwr = (self.status or {}).get("power", {})
        live_w = pwr.get("live_w")
        live_text = f"{float(live_w):.1f}W" if live_w is not None else "--W"
        temp = f"{round(fan['temp_c'])}°C" if fan.get("temp_c") is not None else "--°C"
        rpm = f"{fan['rpm']} RPM" if fan.get("rpm") is not None else "-- RPM"
        pl1 = f"{round(pwr['pl1_w'])}W" if pwr.get("pl1_w") is not None else "--W"
        is_tp = self._is_thinkpad()
        max_lvl = self._fan_max_level()
        manual_fan_text = (
            f"Fan: Manual (Lvl {pct_to_tp_level(self.fan_manual_pct, max_lvl)})"
            if is_tp
            else f"Fan: Manual ({self.fan_manual_pct}%)"
        )
        quiet_label = f"Fan: Quiet (Lvl {fan.get('quiet_level', 2)})" if is_tp else "Fan: Quiet (30%)"
        max_label = "Fan: Max (Full)" if is_tp else "Fan: Max (100%)"

        def sep(item_id: int) -> tuple[int, dict[str, GLib.Variant], None]:
            return (item_id, {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", True)}, None)

        def radio(
            item_id: int, label: str, active: bool, cb: Callable[[], None]
        ) -> tuple[int, dict[str, GLib.Variant], Callable[[], None]]:
            return (
                item_id,
                {
                    "label": GLib.Variant("s", label),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if active else 0),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                cb,
            )

        return [
            (
                1,
                {
                    "label": GLib.Variant("s", f"{live_text} · {temp} · {rpm} · PL1 {pl1}"),
                    "enabled": GLib.Variant("b", False),
                    "visible": GLib.Variant("b", True),
                },
                None,
            ),
            (
                2,
                {
                    "label": GLib.Variant("s", "Open ThinkFan…"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                self.show_window,
            ),
            sep(3),
            radio(10, quiet_label, self.fan_mode == "quiet", lambda: self.select_fan_mode("quiet")),
            radio(11, "Fan: Auto (EC)", self.fan_mode == "auto", lambda: self.select_fan_mode("auto")),
            radio(12, max_label, self.fan_mode == "max", lambda: self.select_fan_mode("max")),
            radio(13, f"{manual_fan_text}…", self.fan_mode == "manual", self.show_window),
            sep(14),
            radio(20, f"Power: Saver ({self._power_preset_w('saver')}W)", self.power_mode == "saver", lambda: self.select_power_mode("saver")),
            radio(21, f"Power: Balanced ({self._power_preset_w('balanced')}W)", self.power_mode == "balanced", lambda: self.select_power_mode("balanced")),
            radio(22, f"Power: Boost ({self._power_preset_w('boost')}W)", self.power_mode == "boost", lambda: self.select_power_mode("boost")),
            radio(23, f"Power: Manual ({self.power_manual_w}W)…", self.power_mode == "manual", self.show_window),
            sep(24),
            (
                30,
                {"label": GLib.Variant("s", "Reset to Auto"), "enabled": GLib.Variant("b", True), "visible": GLib.Variant("b", True)},
                self.reset_auto,
            ),
            (
                31,
                {"label": GLib.Variant("s", "Quit ThinkFan"), "enabled": GLib.Variant("b", True), "visible": GLib.Variant("b", True)},
                lambda: self.quit_cleanly(reset_fan=True),
            ),
        ]

    def _set_exclusive_class(self, widget: Gtk.Widget, classes: tuple[str, ...], active: str | None) -> None:
        for cls in classes:
            if cls == active:
                widget.add_css_class(cls)
            else:
                widget.remove_css_class(cls)

    def _render(self) -> bool:
        if self._quitting:
            return False
        if not self._is_demo:
            self.tray.update(self._format_panel_label(), self._build_menu_items())
        self._render_window()
        return False

    def _render_window(self, *, update_fan_slider: bool = True, update_power_slider: bool = True) -> None:
        win = self.window
        if not win or self._quitting:
            return
        fan = (self.status or {}).get("fan", {})
        pwr = (self.status or {}).get("power", {})
        is_tp = self._is_thinkpad()
        max_lvl = self._fan_max_level()
        min_w, max_w, tdp = self._power_bounds()
        saver_w = self._power_preset_w("saver")
        bal_w = self._power_preset_w("balanced")
        boost_w = self._power_preset_w("boost")

        # Always guard adjustment bound updates so GTK clamping cannot fire value-changed.
        self._updating_ui = True
        try:
            win.update_marks(is_tp, max_lvl, min_w, max_w, (saver_w, bal_w, boost_w))
        finally:
            self._updating_ui = False

        with self._cmd_lock:
            is_busy = self._fan_running or self._power_running

        if is_busy:
            win.live_pill_label.set_label("APPLYING")
            win.live_pill.add_css_class("tf-live-pill-busy")
        else:
            win.live_pill_label.set_label("LIVE")
            win.live_pill.remove_css_class("tf-live-pill-busy")

        # 1. CPU Temp tile
        temp_c = fan.get("temp_c")
        if temp_c is not None:
            t_val = float(temp_c)
            win.temp_val.set_label(f"{round(t_val)}")
            if t_val >= TEMP_CRIT_C:
                tier, label, sub = "crit", "Critical", "Near TjMax (100°C)"
            elif t_val >= TEMP_HOT_C:
                tier, label, sub = "hot", "Hot", "High thermal load"
            elif t_val >= TEMP_WARM_C:
                tier, label, sub = "warm", "Warm", "Active load"
            else:
                tier, label, sub = "cool", "Cool", "Nominal thermals"
            self._set_exclusive_class(win.temp_tile, ("tf-tile-hot", "tf-tile-crit"), f"tf-tile-{tier}" if tier in ("hot", "crit") else None)
            self._set_exclusive_class(win.temp_val, ("tf-cool", "tf-warm", "tf-hot", "tf-crit"), f"tf-{tier}")
            self._set_exclusive_class(
                win.temp_badge,
                ("tf-badge-cool", "tf-badge-warm", "tf-badge-hot", "tf-badge-crit"),
                f"tf-badge-{tier}",
            )
            self._set_exclusive_class(
                win.temp_meter,
                ("tf-meter-cool", "tf-meter-warm", "tf-meter-hot", "tf-meter-crit"),
                f"tf-meter-{tier}",
            )
            win.temp_badge.set_label(label)
            win.temp_sub.set_label(sub)
            win.temp_meter.set_fraction(max(0.0, min(1.0, (t_val - 30.0) / 70.0)))
        else:
            win.temp_val.set_label("--")
            win.temp_badge.set_label("N/A")
            win.temp_sub.set_label("No sensor")
            win.temp_meter.set_fraction(0.0)

        # 2. Live Draw tile
        live_w = pwr.get("live_w")
        live_scope = pwr.get("live_scope", "cpu")
        pl1 = pwr.get("pl1_w")
        pl2 = pwr.get("pl2_w")
        target_w = clamp(self.power_manual_w, min_w, max_w) if self.power_mode == "manual" else self._power_preset_w(self.power_mode)
        win.graph.set_target(float(target_w), float(max_w))
        if live_w is not None:
            lw = float(live_w)
            win.power_val.set_label(f"{lw:.1f}")
            bursting = live_scope == "cpu" and pl1 is not None and lw > float(pl1) + 1.5
            win.power_badge.set_label("Burst" if bursting else ("System" if live_scope != "cpu" else "Steady"))
            self._set_exclusive_class(
                win.power_badge,
                ("tf-badge-neutral", "tf-badge-hot"),
                "tf-badge-hot" if bursting else "tf-badge-neutral",
            )
            self._set_exclusive_class(
                win.power_meter,
                ("tf-meter-power", "tf-meter-burst"),
                "tf-meter-burst" if bursting else "tf-meter-power",
            )
            win.power_meter.set_fraction(max(0.0, min(1.0, lw / float(max_w))))
        else:
            win.power_val.set_label("--")
            win.power_badge.set_label("—")
            self._set_exclusive_class(win.power_badge, ("tf-badge-neutral", "tf-badge-hot"), "tf-badge-neutral")
            win.power_meter.set_fraction(0.0)
        pl1_s = f"{round(pl1)}W" if pl1 is not None else "--"
        pl2_s = f"{round(pl2)}W" if pl2 is not None else "--"
        win.power_sub.set_label(f"PL1 {pl1_s} · PL2 {pl2_s}")

        # 3. Fan Speed tile
        rpm = fan.get("rpm")
        win.fan_val.set_label(f"{int(rpm):,}" if rpm is not None else "--")
        fan_pct = int(fan.get("percent") or 0)
        self._set_exclusive_class(win.fan_badge, ("tf-badge-cyan",), "tf-badge-cyan")
        if self.fan_mode == "auto":
            win.fan_badge.set_label("Auto")
            win.fan_sub.set_label(f"EC controlled · {fan_pct}%")
        elif self.fan_mode == "quiet":
            win.fan_badge.set_label("Quiet")
            win.fan_sub.set_label(f"Level {fan.get('quiet_level', 2)} · Low noise" if is_tp else "30% PWM")
        elif self.fan_mode == "max":
            win.fan_badge.set_label("Max")
            win.fan_sub.set_label("Full speed engaged")
        else:
            lvl = pct_to_tp_level(self.fan_manual_pct, max_lvl)
            win.fan_badge.set_label(f"Lvl {lvl}" if is_tp else f"{self.fan_manual_pct}%")
            win.fan_sub.set_label(f"Manual · {tp_level_to_pct(lvl, max_lvl)}%" if is_tp else "Manual PWM")
        win.fan_meter.set_fraction(max(0.0, min(1.0, fan_pct / 100.0)))

        # Banner (explicit error/notice or ThinkPad fan_control=N unlock prompt)
        fan_locked = not self._is_demo and helper_installed() and fan.get("backend") == "thinkpad" and not fan.get("fan_control_enabled")
        if self.notice:
            kind, text = self.notice
            win.banner_label.set_label(text)
            win.banner_action_btn.set_visible(False)
            win.banner_dismiss_btn.set_visible(True)
            if kind == "error":
                win.banner_box.add_css_class("tf-banner-error")
            else:
                win.banner_box.remove_css_class("tf-banner-error")
            win.banner_box.set_visible(True)
        elif fan_locked:
            win.banner_label.set_label("ThinkPad fan writes are locked (fan_control=N). Power limits still work.")
            win.banner_action_btn.set_label("Enabling…" if self._enabling_fan else "Enable")
            win.banner_action_btn.set_sensitive(not self._enabling_fan)
            win.banner_action_btn.set_visible(True)
            win.banner_dismiss_btn.set_visible(False)
            win.banner_box.remove_css_class("tf-banner-error")
            win.banner_box.set_visible(True)
        else:
            win.banner_box.set_visible(False)

        # Fan Card
        lvl = pct_to_tp_level(self.fan_manual_pct, max_lvl)
        rpm_tag = f"{int(rpm):,} RPM" if rpm is not None else "—"
        if self.fan_mode == "auto":
            win.fan_pill.set_label(f"EC Auto · {rpm_tag}")
        elif self.fan_mode == "quiet":
            win.fan_pill.set_label(f"Quiet · Lvl {fan.get('quiet_level', 2)}" if is_tp else "Quiet · 30%")
        elif self.fan_mode == "max":
            win.fan_pill.set_label(f"Max · {rpm_tag}")
        elif is_tp:
            win.fan_pill.set_label(
                "Manual · Lvl 0 (Off)" if lvl == 0 else f"Manual · Lvl {lvl} ({tp_level_to_pct(lvl, max_lvl)}%)"
            )
        else:
            win.fan_pill.set_label(f"Manual · {self.fan_manual_pct}%")

        if self.fan_mode == "manual":
            win.fan_pill.add_css_class("tf-card-pill-manual")
            win.fan_scale.add_css_class("tf-scale-manual")
            win.fan_scale.remove_css_class("tf-scale-preset")
        else:
            win.fan_pill.remove_css_class("tf-card-pill-manual")
            win.fan_scale.remove_css_class("tf-scale-manual")
            win.fan_scale.add_css_class("tf-scale-preset")

        fan_subs = {
            "quiet": f"Lvl {fan.get('quiet_level', 2)}" if is_tp else "30%",
            "auto": "EC",
            "max": "Full",
            "manual": f"Lvl {lvl}" if is_tp else f"{self.fan_manual_pct}%",
        }
        for mode, (btn, sub_lbl) in win.fan_buttons.items():
            sub_lbl.set_label(fan_subs[mode])
            btn.remove_css_class("tf-seg-active")
            btn.remove_css_class("tf-seg-active-manual")
            if mode == self.fan_mode:
                btn.add_css_class("tf-seg-active-manual" if mode == "manual" else "tf-seg-active")

        slider_pct = (
            ((lvl * 100.0) / max_lvl if is_tp else float(self.fan_manual_pct))
            if self.fan_mode == "manual"
            else (
                float(fan["percent"])
                if self.fan_mode == "auto" and isinstance(fan.get("percent"), (int, float))
                else float(self._fan_preset_pct(self.fan_mode))
            )
        )
        if update_fan_slider and not self._fan_dragging:
            self._updating_ui = True
            try:
                win.fan_adj.set_value(max(0.0, min(100.0, slider_pct)))
            finally:
                self._updating_ui = False

        win.fan_warn_label.set_visible(
            self.fan_mode == "manual"
            and (lvl == 0 if is_tp else self.fan_manual_pct < 15)
            and (temp_c or 0.0) >= FAN_OFF_WARN_TEMP_C
        )

        # Power Card
        prefix = {"saver": "Saver", "balanced": "Balanced", "boost": "Boost", "manual": "Manual"}.get(
            self.power_mode, "Balanced"
        )
        power_text = f"PL1 {target_w}W · {prefix}"
        if pl1 is not None and not self._power_dragging and not is_busy and abs(float(pl1) - target_w) >= 1.5:
            power_text = f"{prefix} {target_w}W (now {round(pl1)}W)"
        win.power_pill.set_label(power_text)

        if self.power_mode == "manual":
            win.power_pill.add_css_class("tf-card-pill-manual")
            win.power_scale.add_css_class("tf-scale-manual")
            win.power_scale.remove_css_class("tf-scale-preset")
        else:
            win.power_pill.remove_css_class("tf-card-pill-manual")
            win.power_scale.remove_css_class("tf-scale-manual")
            win.power_scale.add_css_class("tf-scale-preset")

        pwr_subs = {
            "saver": f"{saver_w}W",
            "balanced": f"{bal_w}W",
            "boost": f"{boost_w}W",
            "manual": f"{self.power_manual_w}W",
        }
        for mode, (btn, sub_lbl) in win.power_buttons.items():
            sub_lbl.set_label(pwr_subs[mode])
            btn.remove_css_class("tf-seg-active")
            btn.remove_css_class("tf-seg-active-manual")
            if mode == self.power_mode:
                btn.add_css_class("tf-seg-active-manual" if mode == "manual" else "tf-seg-active")

        if update_power_slider and not self._power_dragging:
            self._updating_ui = True
            try:
                win.power_adj.set_value(target_w)
            finally:
                self._updating_ui = False

        # Footer metadata chips
        backend_parts: list[str] = []
        fan_be = fan.get("backend")
        if fan_be == "thinkpad":
            backend_parts.append("ThinkPad EC")
        elif fan_be == "hwmon":
            backend_parts.append("hwmon PWM")
        pwr_be = pwr.get("backend")
        if pwr_be == "intel-rapl":
            backend_parts.append("RAPL")
        elif pwr_be == "platform-profile":
            backend_parts.append("ACPI")
        win.meta_backend.set_label(" · ".join(backend_parts) if backend_parts else "No backend")

        if pwr.get("throttled_active"):
            sec = pwr.get("throttled_section") or "AC"
            win.meta_sync.set_label(f"throttled · {sec}")
            win.meta_sync.set_visible(True)
        else:
            win.meta_sync.set_visible(False)

        if is_tp and fan.get("fan_control_enabled") and self.fan_mode in FIXED_FAN_MODES:
            win.meta_guard.set_label(f"WD {fan.get('watchdog_seconds', 30)}s")
            win.meta_guard.set_visible(True)
        else:
            win.meta_guard.set_visible(False)


def main() -> int:
    parser = argparse.ArgumentParser(prog="thinkfan", description="ThinkFan fan speed & power limit cockpit.")
    parser.add_argument("--show", action="store_true", help="Open the ThinkFan window immediately.")
    parser.add_argument("--screenshot", default=None, help="Render a 2x Retina PNG screenshot and exit.")
    parser.add_argument("--demo-state", choices=("balanced", "manual", "hot"), default=None)
    args = parser.parse_args()

    app = ThinkFanApp(
        show_on_start=args.show,
        screenshot_path=args.screenshot,
        demo_state=args.demo_state,
    )
    run_argv = [sys.argv[0], *(["--show"] if args.show else [])]
    return app.run(run_argv)


if __name__ == "__main__":
    sys.exit(main())
