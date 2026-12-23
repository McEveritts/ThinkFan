import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Slider} from 'resource:///org/gnome/shell/ui/slider.js';

const SYSTEM_HELPER = '/usr/local/libexec/fan-power-ctl';
const POLL_OPEN_SECONDS = 2;
const POLL_CLOSED_SECONDS = 3;
const WATCHDOG_INTERVAL_SECONDS = 10;
const SLIDER_DEBOUNCE_MS = 180;
const TEMP_WARM_C = 88;
const TEMP_CRIT_C = 96;
const FAN_OFF_WARN_TEMP_C = 75;

const FAN_OPTIONS = [
    {id: 'quiet', label: 'Quiet'},
    {id: 'auto', label: 'Auto'},
    {id: 'max', label: 'Max'},
    {id: 'manual', label: 'Manual'},
];

const POWER_OPTIONS = [
    {id: 'saver', label: 'Saver'},
    {id: 'balanced', label: 'Balanced'},
    {id: 'boost', label: 'Boost'},
    {id: 'manual', label: 'Manual'},
];

const FIXED_FAN_MODES = new Set(['quiet', 'max', 'manual']);

function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
}

// Name of a fan setting: an EC level, or a percentage on PWM fans, which have no fixed levels.
function fanStopName(stop) {
    if (stop.level === undefined)
        return `${stop.percent}%`;
    return {'0': 'Off', 'full-speed': 'Full'}[stop.level] ?? `Lvl ${stop.level}`;
}

function readSmallTextFile(path) {
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        if (!ok)
            return null;
        return new TextDecoder('utf-8').decode(bytes).trim() || null;
    } catch {
        return null;
    }
}

function runCommandAsync(argv, cancellable, timeoutMs = 15000) {
    return new Promise((resolve, reject) => {
        let proc;
        let timeoutId = 0;
        let cancelId = 0;
        let settled = false;
        const cleanup = () => {
            if (timeoutId) {
                GLib.Source.remove(timeoutId);
                timeoutId = 0;
            }
            if (cancelId && cancellable) {
                cancellable.disconnect(cancelId);
                cancelId = 0;
            }
        };

        try {
            proc = new Gio.Subprocess({
                argv,
                flags: Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
            });
            proc.init(cancellable);
        } catch (err) {
            reject(err);
            return;
        }

        if (cancellable) {
            cancelId = cancellable.connect(() => {
                try {
                    proc.force_exit();
                } catch {
                    // Process already exited.
                }
            });
        }

        if (timeoutMs > 0) {
            timeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
                timeoutId = 0;
                if (!settled) {
                    settled = true;
                    cleanup();
                    try {
                        proc.force_exit();
                    } catch {
                        // Ignore exit race.
                    }
                    reject(new Error('Hardware helper timed out.'));
                }
                return GLib.SOURCE_REMOVE;
            });
        }

        proc.communicate_utf8_async(null, cancellable, (source, res) => {
            cleanup();
            if (settled)
                return;
            settled = true;
            try {
                const [, stdout, stderr] = source.communicate_utf8_finish(res);
                resolve({
                    exitStatus: source.get_exit_status(),
                    successful: source.get_successful(),
                    stdout: (stdout ?? '').trim(),
                    stderr: (stderr ?? '').trim(),
                });
            } catch (err) {
                reject(err);
            }
        });
    });
}

function parseHelperResponse(result) {
    if (result.stdout) {
        try {
            return JSON.parse(result.stdout);
        } catch {
            // Fall through to plain-text handling below.
        }
    }
    if (result.exitStatus === 126 || result.exitStatus === 127)
        return {ok: false, error: 'Authentication cancelled or helper could not be executed.'};
    const detail = result.stderr || result.stdout || `Helper exited with status ${result.exitStatus}.`;
    return {ok: false, error: detail};
}

const FanPowerIndicator = GObject.registerClass(
class FanPowerIndicator extends PanelMenu.Button {
    _init(extension) {
        super._init(0.5, 'Fan & Power Control', false);

        this._extension = extension;
        this._settings = extension.getSettings();
        this._cancellable = new Gio.Cancellable();
        this._destroyed = false;

        this._bundledHelper = GLib.build_filenamev([extension.path, 'helper', 'fan-power-ctl.py']);
        const installDir = readSmallTextFile(GLib.build_filenamev([extension.path, 'install-source.txt']));
        this._installCmd = installDir ? `sudo "${installDir}/install.sh"` : 'sudo ./install.sh';

        this._fanMode = this._settings.get_string('fan-mode');
        this._fanManualPct = this._settings.get_int('fan-manual-pct');
        this._powerMode = this._settings.get_string('power-mode');
        this._powerManualW = this._settings.get_int('power-manual-watts');

        this._status = null;
        this._helperInstalled = false;
        this._syncedFromHardware = false;
        this._updatingUi = false;

        this._fanDragging = false;
        this._fanStepFrom = 0;
        this._powerDragging = false;
        this._fanMarksKey = null;
        this._powerMarksKey = null;

        this._pollInFlight = false;
        this._watchdogInFlight = false;
        this._fanApplying = false;
        this._powerApplying = false;
        this._enablingFan = false;
        this._pendingFanArgs = null;
        this._pendingPowerArgs = null;
        this._cmdSeq = 0;

        this._notice = null;
        this._pollTimerId = 0;
        this._watchdogTimerId = 0;
        this._fanDebounceId = 0;
        this._powerDebounceId = 0;

        this._fanIcon = Gio.icon_new_for_string(
            GLib.build_filenamev([extension.path, 'icons', 'fan-symbolic.svg'])
        );
        this._powerIcon = Gio.icon_new_for_string(
            GLib.build_filenamev([extension.path, 'icons', 'power-limit-symbolic.svg'])
        );

        this._buildPanelButton();
        this._buildMenu();

        this.menu.connect('open-state-changed', (_menu, isOpen) => {
            if (!isOpen) {
                this._fanDragging = false;
                this._powerDragging = false;
            }
            this._schedulePoll(isOpen ? POLL_OPEN_SECONDS : POLL_CLOSED_SECONDS);
            if (isOpen)
                this._refreshStatus();
        });

        this._schedulePoll(POLL_CLOSED_SECONDS);
        this._watchdogTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT,
            WATCHDOG_INTERVAL_SECONDS,
            () => {
                this._maybePingWatchdog();
                return GLib.SOURCE_CONTINUE;
            }
        );

        this._render();
        this._refreshStatus();
    }

    _buildPanelButton() {
        const box = new St.BoxLayout({
            style_class: 'panel-status-menu-box fpc-panel-box',
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._panelIcon = new St.Icon({
            gicon: this._fanIcon,
            icon_size: 14,
            style_class: 'system-status-icon fpc-panel-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._panelLabel = new St.Label({
            text: 'Fan/Pwr',
            style_class: 'fpc-panel-label',
            y_align: Clutter.ActorAlign.CENTER,
        });

        box.add_child(this._panelIcon);
        box.add_child(this._panelLabel);
        this.add_child(box);
    }

    _buildMenu() {
        const host = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            can_focus: false,
            activate: false,
            hover: false,
            style_class: 'fpc-menu-host',
        });
        if (host._ornamentIcon?.get_parent() === host)
            host.remove_child(host._ornamentIcon);

        const root = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'fpc-root',
            x_expand: true,
        });
        host.add_child(root);
        this.menu.addMenuItem(host);

        root.add_child(this._buildHeader());
        root.add_child(this._buildBanner());
        root.add_child(this._buildFanCard());
        root.add_child(this._buildPowerCard());
        root.add_child(this._buildFooter());
    }

    _buildHeader() {
        const header = new St.BoxLayout({
            style_class: 'fpc-header',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        const title = new St.Label({
            text: 'Fan & Power',
            style_class: 'fpc-title',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        const chips = new St.BoxLayout({
            style_class: 'fpc-chips',
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._tempChip = new St.Label({text: '--°C', style_class: 'fpc-chip'});
        this._rpmChip = new St.Label({text: '-- RPM', style_class: 'fpc-chip'});
        this._wattChip = new St.Label({text: '--W', style_class: 'fpc-chip'});
        this._lapChip = new St.Label({text: 'Lap', style_class: 'fpc-chip fpc-chip-muted', visible: false});

        chips.add_child(this._tempChip);
        chips.add_child(this._rpmChip);
        chips.add_child(this._wattChip);
        chips.add_child(this._lapChip);

        header.add_child(title);
        header.add_child(chips);
        return header;
    }

    _buildBanner() {
        this._bannerBox = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'fpc-banner fpc-banner-warn',
            x_expand: true,
            visible: false,
        });

        this._bannerLabel = new St.Label({
            text: '',
            style_class: 'fpc-banner-text',
            x_expand: true,
        });
        this._bannerLabel.clutter_text.line_wrap = true;
        this._bannerLabel.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;

        const actions = new St.BoxLayout({
            style_class: 'fpc-banner-actions',
            x_align: Clutter.ActorAlign.END,
        });

        this._bannerActionBtn = new St.Button({
            label: '',
            style_class: 'fpc-banner-btn',
            can_focus: true,
            visible: false,
        });
        this._bannerActionBtn.connect('clicked', () => {
            if (this._bannerActionHandler)
                this._bannerActionHandler();
        });

        this._bannerDismissBtn = new St.Button({
            label: 'Dismiss',
            style_class: 'fpc-banner-btn fpc-banner-btn-ghost',
            can_focus: true,
            visible: false,
        });
        this._bannerDismissBtn.connect('clicked', () => {
            this._notice = null;
            this._renderBanner();
        });

        actions.add_child(this._bannerActionBtn);
        actions.add_child(this._bannerDismissBtn);

        this._bannerBox.add_child(this._bannerLabel);
        this._bannerBox.add_child(actions);
        return this._bannerBox;
    }

    _buildSegmentedRow(options, onSelect) {
        const container = new St.BoxLayout({
            style_class: 'fpc-segment-group',
            x_expand: true,
        });
        container.layout_manager.homogeneous = true;
        const buttons = new Map();
        for (const opt of options) {
            const btn = new St.Button({
                label: opt.label,
                style_class: 'fpc-segment-btn',
                can_focus: true,
                x_expand: true,
            });
            btn.connect('clicked', () => onSelect(opt.id));
            container.add_child(btn);
            buttons.set(opt.id, btn);
        }
        return {container, buttons};
    }

    _buildFanCard() {
        const card = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'fpc-card',
            x_expand: true,
        });

        const top = new St.BoxLayout({
            style_class: 'fpc-card-header',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const icon = new St.Icon({
            gicon: this._fanIcon,
            icon_size: 15,
            style_class: 'fpc-card-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        const heading = new St.Label({
            text: 'Fan Speed',
            style_class: 'fpc-card-title',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._fanValueLabel = new St.Label({
            text: 'Auto',
            style_class: 'fpc-card-value',
            y_align: Clutter.ActorAlign.CENTER,
        });
        top.add_child(icon);
        top.add_child(heading);
        top.add_child(this._fanValueLabel);

        const seg = this._buildSegmentedRow(FAN_OPTIONS, mode => this._onFanModeClicked(mode));
        this._fanButtons = seg.buttons;

        this._fanSlider = new Slider(this._fanManualPct / 100);
        this._fanSlider.accessible_name = 'Manual fan speed';
        this._fanSlider.connect('drag-begin', () => {
            this._fanDragging = true;
            this._clearTimer('_fanDebounceId');
        });
        this._fanSlider.connect('notify::value', () => {
            if (this._updatingUi)
                return;
            const rawPct = Math.round(clamp(this._fanSlider.value, 0, 1) * 100);
            let stop = this._fanStop(rawPct);
            if (!this._fanDragging) {
                if (!this._fanDebounceId)
                    this._fanStepFrom = this._fanSliderPct();
                // Arrow keys and scrolling move less than the gap between two speeds. Go to the next
                // speed in that direction, so the slider can't snap back to where it started.
                const start = this._fanStepFrom;
                const stops = this._fanStops();
                const from = stops.indexOf(this._fanStop(start));
                if (from >= 0 && rawPct !== Math.round(start) && stop === stops[from])
                    stop = stops[clamp(from + (rawPct > start ? 1 : -1), 0, stops.length - 1)];
            }
            this._fanManualPct = stop.percent;
            this._fanMode = 'manual';
            // Avoid rewriting slider.value re-entrantly so scroll/key steps can cross ThinkPad notches.
            this._renderFanSection(false);
            if (!this._fanDragging) {
                this._clearTimer('_fanDebounceId');
                this._fanDebounceId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SLIDER_DEBOUNCE_MS, () => {
                    this._fanDebounceId = 0;
                    this._commitFanManual();
                    return GLib.SOURCE_REMOVE;
                });
            }
        });
        this._fanSlider.connect('drag-end', () => {
            this._fanDragging = false;
            this._clearTimer('_fanDebounceId');
            this._commitFanManual();
        });

        this._fanSliderBin = new St.Bin({
            style_class: 'slider-bin fpc-slider-bin',
            child: this._fanSlider,
            reactive: true,
            can_focus: true,
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        const scale = new St.BoxLayout({style_class: 'fpc-scale-row', x_expand: true});
        this._fanMinLabel = new St.Label({text: 'Off', style_class: 'fpc-scale-label', x_expand: true});
        this._fanMidLabel = new St.Label({
            text: '50%',
            style_class: 'fpc-scale-label fpc-scale-mid',
            x_align: Clutter.ActorAlign.CENTER,
        });
        this._fanMaxLabel = new St.Label({
            text: '100%',
            style_class: 'fpc-scale-label fpc-scale-max',
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
        });
        scale.add_child(this._fanMinLabel);
        scale.add_child(this._fanMidLabel);
        scale.add_child(this._fanMaxLabel);

        this._fanWarnLabel = new St.Label({
            text: 'Fan is off while CPU is warm — thermal guard restores Auto at 99°C.',
            style_class: 'fpc-inline-warn',
            visible: false,
        });
        this._fanWarnLabel.clutter_text.line_wrap = true;

        card.add_child(top);
        card.add_child(seg.container);
        card.add_child(this._fanSliderBin);
        card.add_child(scale);
        card.add_child(this._fanWarnLabel);
        return card;
    }

    _buildPowerCard() {
        const card = new St.BoxLayout({
            orientation: Clutter.Orientation.VERTICAL,
            style_class: 'fpc-card',
            x_expand: true,
        });

        const top = new St.BoxLayout({
            style_class: 'fpc-card-header',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const icon = new St.Icon({
            gicon: this._powerIcon,
            icon_size: 15,
            style_class: 'fpc-card-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        const heading = new St.Label({
            text: 'Power Limit',
            style_class: 'fpc-card-title',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._powerValueLabel = new St.Label({
            text: 'Balanced',
            style_class: 'fpc-card-value',
            y_align: Clutter.ActorAlign.CENTER,
        });
        top.add_child(icon);
        top.add_child(heading);
        top.add_child(this._powerValueLabel);

        const seg = this._buildSegmentedRow(POWER_OPTIONS, mode => this._onPowerModeClicked(mode));
        this._powerButtons = seg.buttons;

        this._powerSlider = new Slider(0.33);
        this._powerSlider.accessible_name = 'Manual CPU power limit';
        this._powerSlider.connect('drag-begin', () => {
            this._powerDragging = true;
            this._clearTimer('_powerDebounceId');
        });
        this._powerSlider.connect('notify::value', () => {
            if (this._updatingUi)
                return;
            const {minW, maxW} = this._powerBounds();
            this._powerManualW = Math.round(minW + clamp(this._powerSlider.value, 0, 1) * (maxW - minW));
            this._powerMode = 'manual';
            this._renderPowerSection(false);
            if (!this._powerDragging) {
                this._clearTimer('_powerDebounceId');
                this._powerDebounceId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SLIDER_DEBOUNCE_MS, () => {
                    this._powerDebounceId = 0;
                    this._commitPowerManual();
                    return GLib.SOURCE_REMOVE;
                });
            }
        });
        this._powerSlider.connect('drag-end', () => {
            this._powerDragging = false;
            this._clearTimer('_powerDebounceId');
            this._commitPowerManual();
        });

        this._powerSliderBin = new St.Bin({
            style_class: 'slider-bin fpc-slider-bin',
            child: this._powerSlider,
            reactive: true,
            can_focus: true,
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        const scale = new St.BoxLayout({style_class: 'fpc-scale-row', x_expand: true});
        this._powerMinLabel = new St.Label({text: '5W', style_class: 'fpc-scale-label', x_expand: true});
        this._powerMidLabel = new St.Label({
            text: '15W TDP',
            style_class: 'fpc-scale-label fpc-scale-mid',
            x_align: Clutter.ActorAlign.CENTER,
        });
        this._powerMaxLabel = new St.Label({
            text: '35W',
            style_class: 'fpc-scale-label fpc-scale-max',
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
        });
        scale.add_child(this._powerMinLabel);
        scale.add_child(this._powerMidLabel);
        scale.add_child(this._powerMaxLabel);

        card.add_child(top);
        card.add_child(seg.container);
        card.add_child(this._powerSliderBin);
        card.add_child(scale);
        return card;
    }

    _buildFooter() {
        const footer = new St.BoxLayout({
            style_class: 'fpc-footer',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._footerLabel = new St.Label({
            text: 'Reading sensors…',
            style_class: 'fpc-footer-text',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._resetBtn = new St.Button({
            label: 'Reset Auto',
            style_class: 'fpc-reset-btn',
            can_focus: true,
        });
        this._resetBtn.connect('clicked', () => this._onResetClicked());

        footer.add_child(this._footerLabel);
        footer.add_child(this._resetBtn);
        return footer;
    }

    _isThinkpadFan() {
        return (this._status?.fan?.backend ?? 'thinkpad') === 'thinkpad';
    }

    // The fixed speeds the fan can hold, slowest first. Empty for PWM fans, which take any percentage.
    _fanStops() {
        return this._status?.fan?.stops ?? [];
    }

    // The setting a slider position selects: the nearest fixed speed, or pct itself on PWM fans.
    _fanStop(pct) {
        const stops = this._fanStops();
        if (stops.length === 0)
            return {percent: Math.round(pct)};
        return stops.reduce((best, s) =>
            Math.abs(s.percent - pct) < Math.abs(best.percent - pct) ? s : best);
    }

    // Where the slider belongs: the live speed in Quiet and Auto, otherwise the selected setting.
    _fanSliderPct() {
        if (this._fanMode === 'manual')
            return this._fanStop(this._fanManualPct).percent;
        const live = this._status?.fan?.percent;
        if ((this._fanMode === 'quiet' || this._fanMode === 'auto') && typeof live === 'number')
            return live;
        return this._fanPresetPct(this._fanMode);
    }

    _powerBounds() {
        const minW = this._status?.power?.min_w ?? 5;
        const maxW = this._status?.power?.max_w ?? 35;
        const nominalW = this._status?.power?.nominal_tdp_w ?? 15;
        return {minW, maxW: Math.max(minW + 1, maxW), nominalW};
    }

    _fanCanWrite() {
        if (!this._helperInstalled)
            return false;
        return Boolean(this._status?.fan?.writable);
    }

    _powerCanWrite() {
        if (!this._helperInstalled)
            return false;
        return Boolean(this._status?.power?.writable);
    }

    _powerPresetWatts(mode) {
        const presets = this._status?.power?.presets;
        if (presets && presets[mode] && typeof presets[mode].pl1_w === 'number')
            return presets[mode].pl1_w;
        const defaults = {saver: 10, balanced: 21, boost: 28};
        return defaults[mode] ?? 15;
    }

    _fanPresetPct(mode) {
        const presets = this._status?.fan?.presets;
        if (presets && presets[mode] && typeof presets[mode].percent === 'number')
            return presets[mode].percent;
        const defaults = {quiet: 41, auto: 57, max: 100};
        return defaults[mode] ?? 57;
    }

    _ensureCanMutateFan() {
        if (!this._helperInstalled) {
            this._notice = {level: 'warn', text: `System helper is not installed. Run ${this._installCmd} first.`};
            this._syncModesFromStatus(true);
            this._render();
            return false;
        }
        const fan = this._status?.fan;
        if (!fan || fan.backend === 'none') {
            this._notice = {level: 'error', text: 'No controllable fan sensor was found on this system.'};
            this._render();
            return false;
        }
        if (fan.backend === 'thinkpad' && !fan.fan_control_enabled) {
            this._notice = {
                level: 'warn',
                text: 'ThinkPad fan writes are disabled (fan_control=N). Click Enable above first.',
            };
            this._syncModesFromStatus(true);
            this._render();
            return false;
        }
        return true;
    }

    _ensureCanMutatePower(requireManual = false) {
        if (!this._helperInstalled) {
            this._notice = {level: 'warn', text: `System helper is not installed. Run ${this._installCmd} first.`};
            this._syncModesFromStatus(true);
            this._render();
            return false;
        }
        const power = this._status?.power;
        if (!power || power.backend === 'none') {
            this._notice = {level: 'error', text: 'No controllable CPU power limit interface was found.'};
            this._render();
            return false;
        }
        if (requireManual && power.backend !== 'intel-rapl') {
            this._notice = {level: 'warn', text: 'Manual watt slider requires Intel RAPL support.'};
            this._syncModesFromStatus(true);
            this._render();
            return false;
        }
        return true;
    }

    _onFanModeClicked(mode) {
        if (!this._ensureCanMutateFan())
            return;
        this._clearTimer('_fanDebounceId');
        this._notice = null;
        this._fanMode = mode;
        this._settings.set_string('fan-mode', mode);
        this._render();

        if (mode === 'manual')
            this._queueFanCommand(['set-fan', 'manual', String(this._fanManualPct)]);
        else
            this._queueFanCommand(['set-fan', 'preset', mode]);
    }

    _commitFanManual() {
        if (!this._ensureCanMutateFan())
            return;
        this._notice = null;
        this._fanMode = 'manual';
        const pct = clamp(Math.round(this._fanManualPct), 0, 100);
        this._fanManualPct = pct;
        this._settings.set_string('fan-mode', 'manual');
        this._settings.set_int('fan-manual-pct', pct);
        this._render();
        this._queueFanCommand(['set-fan', 'manual', String(pct)]);
    }

    _onPowerModeClicked(mode) {
        if (!this._ensureCanMutatePower(mode === 'manual'))
            return;
        this._clearTimer('_powerDebounceId');
        this._notice = null;
        this._powerMode = mode;
        this._settings.set_string('power-mode', mode);
        this._render();

        if (mode === 'manual') {
            const {minW, maxW} = this._powerBounds();
            this._powerManualW = clamp(Math.round(this._powerManualW), minW, maxW);
            this._settings.set_int('power-manual-watts', this._powerManualW);
            this._queuePowerCommand(['set-power', 'manual', String(this._powerManualW)]);
        } else {
            this._queuePowerCommand(['set-power', 'preset', mode]);
        }
    }

    _commitPowerManual() {
        if (!this._ensureCanMutatePower(true))
            return;
        this._notice = null;
        this._powerMode = 'manual';
        const {minW, maxW} = this._powerBounds();
        const watts = clamp(Math.round(this._powerManualW), minW, maxW);
        this._powerManualW = watts;
        this._settings.set_string('power-mode', 'manual');
        this._settings.set_int('power-manual-watts', watts);
        this._render();
        this._queuePowerCommand(['set-power', 'manual', String(watts)]);
    }

    _onResetClicked() {
        if (!this._helperInstalled) {
            this._notice = {level: 'warn', text: `System helper is not installed. Run ${this._installCmd} first.`};
            this._render();
            return;
        }
        this._notice = null;
        if (this._fanCanWrite()) {
            this._fanMode = 'auto';
            this._settings.set_string('fan-mode', 'auto');
            this._queueFanCommand(['set-fan', 'auto']);
        }
        if (this._powerCanWrite()) {
            this._powerMode = 'balanced';
            this._settings.set_string('power-mode', 'balanced');
            this._queuePowerCommand(['set-power', 'preset', 'balanced']);
        }
        this._render();
    }

    async _onEnableThinkpadFanClicked() {
        if (this._enablingFan || !this._helperInstalled)
            return;
        this._enablingFan = true;
        this._notice = null;
        this._render();
        try {
            const res = await runCommandAsync(['pkexec', SYSTEM_HELPER, 'enable-thinkpad-fan'], this._cancellable);
            if (this._destroyed)
                return;
            const data = parseHelperResponse(res);
            if (data.ok) {
                this._applyStatusPayload(data, false);
                if (data.message)
                    this._notice = {level: data.fan?.fan_control_enabled ? 'info' : 'warn', text: data.message};
            } else {
                this._notice = {level: 'error', text: data.error};
            }
        } catch (err) {
            if (!this._destroyed && !err.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                this._notice = {level: 'error', text: err.message};
        } finally {
            this._enablingFan = false;
            if (!this._destroyed)
                this._render();
        }
    }

    async _queueFanCommand(args) {
        this._pendingFanArgs = args;
        if (this._fanApplying)
            return;
        this._fanApplying = true;
        this._renderFooter();
        let failed = false;
        try {
            while (this._pendingFanArgs && !this._destroyed) {
                const nextArgs = this._pendingFanArgs;
                this._pendingFanArgs = null;
                const res = await runCommandAsync(['pkexec', SYSTEM_HELPER, ...nextArgs], this._cancellable);
                if (this._destroyed)
                    return;
                this._cmdSeq++;
                const data = parseHelperResponse(res);
                if (data.ok) {
                    this._status = data;
                    if (data.warning)
                        this._notice = {level: 'warn', text: data.warning};
                } else {
                    failed = true;
                    this._notice = {level: 'error', text: data.error};
                }
            }
        } catch (err) {
            if (!this._destroyed && !err.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED)) {
                failed = true;
                this._notice = {level: 'error', text: err.message};
            }
        } finally {
            this._fanApplying = false;
            if (!this._destroyed) {
                this._syncFanMode(failed);
                this._render();
            }
        }
    }

    async _queuePowerCommand(args) {
        this._pendingPowerArgs = args;
        if (this._powerApplying)
            return;
        this._powerApplying = true;
        this._renderFooter();
        let failed = false;
        try {
            while (this._pendingPowerArgs && !this._destroyed) {
                const nextArgs = this._pendingPowerArgs;
                this._pendingPowerArgs = null;
                const res = await runCommandAsync(['pkexec', SYSTEM_HELPER, ...nextArgs], this._cancellable);
                if (this._destroyed)
                    return;
                this._cmdSeq++;
                const data = parseHelperResponse(res);
                if (data.ok) {
                    this._status = data;
                    if (data.warning)
                        this._notice = {level: 'warn', text: data.warning};
                } else {
                    failed = true;
                    this._notice = {level: 'error', text: data.error};
                }
            }
        } catch (err) {
            if (!this._destroyed && !err.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED)) {
                failed = true;
                this._notice = {level: 'error', text: err.message};
            }
        } finally {
            this._powerApplying = false;
            if (!this._destroyed) {
                this._syncPowerMode(failed);
                this._render();
            }
        }
    }

    _statusArgv() {
        this._helperInstalled = GLib.file_test(SYSTEM_HELPER, GLib.FileTest.IS_EXECUTABLE);
        if (this._helperInstalled)
            return [SYSTEM_HELPER, 'status'];
        if (GLib.file_test(this._bundledHelper, GLib.FileTest.EXISTS))
            return ['python3', this._bundledHelper, 'status'];
        return null;
    }

    async _refreshStatus() {
        if (this._pollInFlight || this._destroyed)
            return;
        const argv = this._statusArgv();
        if (!argv) {
            this._render();
            return;
        }
        this._pollInFlight = true;
        const seq = this._cmdSeq;
        try {
            const res = await runCommandAsync(argv, this._cancellable);
            if (this._destroyed || seq < this._cmdSeq)
                return;
            const data = parseHelperResponse(res);
            if (data.ok)
                this._applyStatusPayload(data, true);
        } catch (err) {
            if (!this._destroyed && !err.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                this._notice = {level: 'error', text: `Failed reading sensors: ${err.message}`};
        } finally {
            this._pollInFlight = false;
            if (!this._destroyed)
                this._render();
        }
    }

    async _maybePingWatchdog() {
        if (this._destroyed || !this._helperInstalled || this._fanApplying || this._watchdogInFlight)
            return;
        if (this._status?.sampler_watchdog)
            return;
        const fan = this._status?.fan;
        if (!fan || fan.backend !== 'thinkpad' || !fan.fan_control_enabled)
            return;
        if (!FIXED_FAN_MODES.has(this._fanMode))
            return;
        this._watchdogInFlight = true;
        try {
            const res = await runCommandAsync(['pkexec', SYSTEM_HELPER, 'ping-watchdog'], this._cancellable);
            if (this._destroyed)
                return;
            const data = parseHelperResponse(res);
            if (data.ok) {
                this._applyStatusPayload(data, true);
                if (data.message)
                    this._notice = {level: 'warn', text: data.message};
                this._render();
            }
        } catch {
            // Transient poll failure; next interval or hardware EC watchdog handles safety.
        } finally {
            this._watchdogInFlight = false;
        }
    }

    _applyStatusPayload(data, syncModes) {
        this._status = data;
        this._helperInstalled = GLib.file_test(SYSTEM_HELPER, GLib.FileTest.IS_EXECUTABLE);
        if (data.state?.thermal_override && !this._notice) {
            const t = data.state.thermal_override_temp_c;
            this._notice = {
                level: 'warn',
                text: `Thermal guard restored fan to Auto${t ? ` at ${Math.round(t)}°C` : ''}.`,
            };
        }
        if (syncModes) {
            this._syncFanMode(false);
            this._syncPowerMode(false);
            this._syncedFromHardware = true;
        }
    }

    _syncModesFromStatus(force) {
        this._syncFanMode(force);
        this._syncPowerMode(force);
    }

    _syncFanMode(force) {
        const status = this._status;
        if (!status?.fan)
            return;
        if (!force && (this._fanDragging || this._fanApplying || this._pendingFanArgs || this._fanDebounceId))
            return;
        const state = status.state ?? {};
        if (status.fan.backend === 'thinkpad' && status.fan.level === 'auto')
            this._fanMode = 'auto';
        else if (typeof state.fan_mode === 'string' && FAN_OPTIONS.some(o => o.id === state.fan_mode))
            this._fanMode = state.fan_mode;
        else if (status.fan.level === 'full-speed' || status.fan.level === 'disengaged')
            this._fanMode = 'max';
        else if (status.fan.backend === 'thinkpad' && status.fan.level === String(status.fan.quiet_level ?? 2))
            this._fanMode = 'quiet';
        else if (status.fan.backend !== 'none')
            this._fanMode = 'manual';

        if (typeof state.fan_manual_pct === 'number')
            this._fanManualPct = clamp(Math.round(state.fan_manual_pct), 0, 100);
        else if (this._fanMode === 'manual' && typeof status.fan.percent === 'number')
            this._fanManualPct = clamp(Math.round(status.fan.percent), 0, 100);
    }

    _syncPowerMode(force) {
        const status = this._status;
        if (!status?.power)
            return;
        if (!force && (this._powerDragging || this._powerApplying || this._pendingPowerArgs || this._powerDebounceId))
            return;
        const state = status.state ?? {};
        const {minW, maxW} = this._powerBounds();
        if (typeof state.power_mode === 'string' && POWER_OPTIONS.some(o => o.id === state.power_mode)) {
            this._powerMode = state.power_mode;
        } else {
            const profileMap = {'low-power': 'saver', balanced: 'balanced', performance: 'boost'};
            const mapped = profileMap[status.power.platform_profile];
            if (mapped)
                this._powerMode = mapped;
        }
        if (typeof state.power_manual_w === 'number')
            this._powerManualW = clamp(Math.round(state.power_manual_w), minW, maxW);
        else if (typeof status.power.pl1_w === 'number' && !this._syncedFromHardware)
            this._powerManualW = clamp(Math.round(status.power.pl1_w), minW, maxW);
    }

    _updateSliderMarks() {
        const fanStops = this._fanStops();
        const fanMarks = fanStops.length > 0 ? fanStops.map(s => s.percent) : [0, 25, 50, 75, 100];
        const fanKey = fanMarks.join(':');
        if (fanKey !== this._fanMarksKey) {
            this._fanMarksKey = fanKey;
            this._fanSlider.clearMarks();
            for (const pct of fanMarks)
                this._fanSlider.addMark(pct / 100);
        }

        const {minW, maxW} = this._powerBounds();
        const saverW = this._powerPresetWatts('saver');
        const balW = this._powerPresetWatts('balanced');
        const boostW = this._powerPresetWatts('boost');
        const powerKey = `${minW}:${maxW}:${saverW}:${balW}:${boostW}`;
        if (powerKey !== this._powerMarksKey) {
            this._powerMarksKey = powerKey;
            this._powerSlider.clearMarks();
            for (const w of [saverW, balW, boostW])
                this._powerSlider.addMark(clamp((w - minW) / (maxW - minW), 0, 1));
        }
    }

    _applyTempClass(actor, tempC) {
        actor.remove_style_class_name('fpc-temp-warm');
        actor.remove_style_class_name('fpc-temp-crit');
        if (tempC === null || tempC === undefined)
            return;
        if (tempC >= TEMP_CRIT_C)
            actor.add_style_class_name('fpc-temp-crit');
        else if (tempC >= TEMP_WARM_C)
            actor.add_style_class_name('fpc-temp-warm');
    }

    _render() {
        if (this._destroyed)
            return;
        this._updateSliderMarks();
        this._renderPanelAndHeader();
        this._renderBanner();
        this._renderFanSection();
        this._renderPowerSection();
        this._renderFooter();
    }

    _renderPanelAndHeader() {
        const fan = this._status?.fan;
        const power = this._status?.power;
        const rpm = fan?.rpm;
        const tempC = fan?.temp_c;
        const pl1W = power?.pl1_w;
        const liveW = power?.live_w;

        const parts = [];
        if (liveW !== null && liveW !== undefined)
            parts.push(`${Number(liveW).toFixed(1)}W`);
        if (tempC !== null && tempC !== undefined)
            parts.push(`${Math.round(tempC)}°C`);

        this._panelLabel.text = parts.length > 0 ? parts.join(' · ') : '--W · --°C';
        this._applyTempClass(this._panelIcon, tempC);
        this._applyTempClass(this._panelLabel, tempC);

        this._tempChip.text = tempC !== null && tempC !== undefined ? `${Math.round(tempC)}°C` : '--°C';
        this._applyTempClass(this._tempChip, tempC);
        this._rpmChip.text = rpm !== null && rpm !== undefined ? `${rpm} RPM` : '-- RPM';
        if (liveW !== null && liveW !== undefined)
            this._wattChip.text = `${Number(liveW).toFixed(1)}W`;
        else if (pl1W !== null && pl1W !== undefined)
            this._wattChip.text = `PL1 ${Math.round(pl1W)}W`;
        else
            this._wattChip.text = '--W';
        this._lapChip.visible = Boolean(power?.lap_mode);
    }

    _renderBanner() {
        this._bannerBox.remove_style_class_name('fpc-banner-warn');
        this._bannerBox.remove_style_class_name('fpc-banner-error');
        this._bannerBox.remove_style_class_name('fpc-banner-info');
        this._bannerActionHandler = null;
        this._bannerActionBtn.visible = false;
        this._bannerDismissBtn.visible = false;

        if (this._notice) {
            const cls = this._notice.level === 'error'
                ? 'fpc-banner-error'
                : this._notice.level === 'info' ? 'fpc-banner-info' : 'fpc-banner-warn';
            this._bannerBox.add_style_class_name(cls);
            this._bannerLabel.text = this._notice.text;
            this._bannerDismissBtn.visible = true;
            this._bannerBox.visible = true;
            return;
        }

        if (!this._helperInstalled) {
            this._bannerBox.add_style_class_name('fpc-banner-warn');
            this._bannerLabel.text = `Read-only mode. Install the privileged helper to apply changes:\n${this._installCmd}`;
            this._bannerActionBtn.label = 'Copy command';
            this._bannerActionBtn.reactive = true;
            this._bannerActionBtn.visible = true;
            this._bannerActionHandler = () => {
                St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, this._installCmd);
                this._bannerActionBtn.label = 'Copied';
            };
            this._bannerBox.visible = true;
            return;
        }

        if (this._status?.fan?.backend === 'thinkpad' && !this._status.fan.fan_control_enabled) {
            this._bannerBox.add_style_class_name('fpc-banner-warn');
            this._bannerLabel.text = 'ThinkPad fan writes are locked (fan_control=N). Power limit controls remain active.';
            this._bannerActionBtn.label = this._enablingFan ? 'Enabling…' : 'Enable Fan Control';
            this._bannerActionBtn.reactive = !this._enablingFan;
            this._bannerActionBtn.visible = true;
            this._bannerActionHandler = () => this._onEnableThinkpadFanClicked();
            this._bannerBox.visible = true;
            return;
        }

        this._bannerBox.visible = false;
    }

    _renderFanSection(updateSlider = true) {
        const fan = this._status?.fan;
        const isThinkpad = this._isThinkpadFan();
        const stop = this._fanStop(this._fanManualPct);
        const rpmTag = typeof fan?.rpm === 'number' ? `${fan.rpm} RPM` : '--';

        if (this._fanMode === 'auto') {
            this._fanValueLabel.text = `Auto · ${rpmTag}`;
        } else if (this._fanMode === 'quiet') {
            this._fanValueLabel.text = `Quiet · ${rpmTag}`;
        } else if (this._fanMode === 'max') {
            this._fanValueLabel.text = isThinkpad ? 'Max · Full' : 'Max · 100%';
        } else if (stop.rpm) {
            this._fanValueLabel.text = `Manual · ${fanStopName(stop)} (~${stop.rpm} RPM)`;
        } else {
            this._fanValueLabel.text = `Manual · ${fanStopName(stop)}`;
        }

        for (const [id, btn] of this._fanButtons) {
            if (id === this._fanMode)
                btn.add_style_class_name('fpc-segment-active');
            else
                btn.remove_style_class_name('fpc-segment-active');
        }

        if (updateSlider && !this._fanDragging) {
            this._updatingUi = true;
            this._fanSlider.value = clamp(this._fanSliderPct() / 100, 0, 1);
            this._updatingUi = false;
        }

        if (this._fanMode === 'manual' && this._fanCanWrite())
            this._fanSliderBin.remove_style_class_name('fpc-slider-muted');
        else
            this._fanSliderBin.add_style_class_name('fpc-slider-muted');

        const maxRpm = fan?.max_rpm;
        this._fanMinLabel.text = isThinkpad ? 'Off' : '0%';
        this._fanMidLabel.text = maxRpm ? `${maxRpm / 2} RPM` : '50%';
        this._fanMaxLabel.text = maxRpm ? `${maxRpm} RPM` : '100%';

        const tempC = fan?.temp_c ?? 0;
        this._fanWarnLabel.visible = this._fanMode === 'manual'
            && stop.percent === 0
            && tempC >= FAN_OFF_WARN_TEMP_C;
    }

    _renderPowerSection(updateSlider = true) {
        const power = this._status?.power;
        const {minW, maxW, nominalW} = this._powerBounds();
        const targetW = this._powerMode === 'manual'
            ? clamp(Math.round(this._powerManualW), minW, maxW)
            : this._powerPresetWatts(this._powerMode);

        const labelPrefix = POWER_OPTIONS.find(o => o.id === this._powerMode)?.label ?? 'Balanced';
        let valueText = `${labelPrefix} · ${targetW}W`;
        if (
            power?.pl1_w !== null
            && power?.pl1_w !== undefined
            && !this._powerDragging
            && !this._powerApplying
            && Math.abs(power.pl1_w - targetW) >= 1.5
        )
            valueText += ` (now ${Math.round(power.pl1_w)}W)`;

        this._powerValueLabel.text = power?.backend === 'platform-profile'
            ? `${labelPrefix} · ${power.platform_profile ?? 'profile'}`
            : valueText;

        for (const [id, btn] of this._powerButtons) {
            if (id === this._powerMode)
                btn.add_style_class_name('fpc-segment-active');
            else
                btn.remove_style_class_name('fpc-segment-active');
        }

        const supportsManual = (power?.backend ?? 'intel-rapl') === 'intel-rapl';
        this._powerSlider.reactive = supportsManual;
        this._powerSliderBin.reactive = supportsManual;

        if (updateSlider && !this._powerDragging) {
            this._updatingUi = true;
            this._powerSlider.value = clamp((targetW - minW) / (maxW - minW), 0, 1);
            this._updatingUi = false;
        }

        if (this._powerMode === 'manual' && this._powerCanWrite() && supportsManual)
            this._powerSliderBin.remove_style_class_name('fpc-slider-muted');
        else
            this._powerSliderBin.add_style_class_name('fpc-slider-muted');

        this._powerMinLabel.text = `${minW}W`;
        this._powerMidLabel.text = `${Math.round(nominalW)}W TDP`;
        this._powerMaxLabel.text = `${maxW}W`;
    }

    _renderFooter() {
        if (this._fanApplying || this._powerApplying) {
            this._footerLabel.text = 'Applying changes…';
            return;
        }
        const fan = this._status?.fan;
        const power = this._status?.power;
        if (fan?.backend === 'thinkpad' && fan.fan_control_enabled && FIXED_FAN_MODES.has(this._fanMode)) {
            this._footerLabel.text = `EC watchdog active · ${fan.watchdog_seconds ?? 30}s failsafe`;
            return;
        }
        const info = [];
        if (fan?.backend === 'thinkpad')
            info.push('ThinkPad EC');
        else if (fan?.backend === 'hwmon')
            info.push('hwmon PWM');
        if (power?.backend === 'intel-rapl')
            info.push(power.pl2_w ? `RAPL · PL2 ${Math.round(power.pl2_w)}W` : 'Intel RAPL');
        else if (power?.backend === 'platform-profile')
            info.push('ACPI profile');
        this._footerLabel.text = info.length > 0 ? info.join(' · ') : 'No hardware backend';
    }

    _schedulePoll(intervalSeconds) {
        this._clearTimer('_pollTimerId');
        this._pollTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT,
            intervalSeconds,
            () => {
                this._refreshStatus();
                return GLib.SOURCE_CONTINUE;
            }
        );
    }

    _clearTimer(prop) {
        if (this[prop]) {
            GLib.Source.remove(this[prop]);
            this[prop] = 0;
        }
    }

    destroy() {
        this._destroyed = true;
        this._clearTimer('_pollTimerId');
        this._clearTimer('_watchdogTimerId');
        this._clearTimer('_fanDebounceId');
        this._clearTimer('_powerDebounceId');
        this._cancellable.cancel();
        this._settings = null;
        super.destroy();
    }
});

export default class FanPowerControlExtension extends Extension {
    enable() {
        this._indicator = new FanPowerIndicator(this);
        Main.panel.addToStatusArea(this.uuid, this._indicator);
    }

    disable() {
        this._indicator?.destroy();
        this._indicator = null;
    }
}
