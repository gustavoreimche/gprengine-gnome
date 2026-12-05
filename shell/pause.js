import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const BUS_NAME = 'dev.gpr.GprEngine';
const OBJECT_PATH = '/dev/gpr/GprEngine';

// A pausa entra depois desse tempo estável, para não piscar ao arrastar uma
// janela; a retomada é imediata.
const SETTLE_MS = 500;
// Fração da área útil que as janelas precisam cobrir para contar como coberto.
const COVERED_FRACTION = 0.95;
// Arrastar uma janela gera dezenas de eventos por segundo; a conta é feita
// uma vez a cada intervalo destes.
const EVALUATE_MS = 60;
// Motivos que valem para todos os monitores: com um deles ativo nada aparece.
const IDLE_REASONS = ['fullscreen', 'covered', 'screen-off', 'battery'];

const UPOWER_STATE_DISCHARGING = 2;

// Área da união de retângulos, sem contar sobreposição duas vezes: corta em
// faixas verticais e soma, em cada uma, os intervalos de y já fundidos.
function unionArea(rects) {
    const xs = [...new Set(rects.flatMap(r => [r.x1, r.x2]))].sort((a, b) => a - b);
    let area = 0;
    for (let i = 0; i + 1 < xs.length; i++) {
        const spans = rects
            .filter(r => r.x1 <= xs[i] && r.x2 >= xs[i + 1])
            .map(r => [r.y1, r.y2])
            .sort((a, b) => a[0] - b[0]);
        let height = 0;
        let end = -Infinity;
        for (const [y1, y2] of spans) {
            if (y2 <= end)
                continue;
            height += y2 - Math.max(y1, end);
            end = y2;
        }
        area += height * (xs[i + 1] - xs[i]);
    }
    return area;
}

// Janelas que contam como "tem algo aberto": menus, dicas e avisos não.
const REAL_WINDOWS = new Set([
    Meta.WindowType.NORMAL, Meta.WindowType.DIALOG,
    Meta.WindowType.MODAL_DIALOG, Meta.WindowType.UTILITY,
]);

// Decide quando o renderer deve parar e avisa por D-Bus. Cada condição é um
// motivo independente; o renderer só volta quando todos saem.
export class PauseController {
    // `connectors` devolve um Map de índice do monitor -> conector ('HDMI-1'),
    // só dos monitores que têm janela do renderer.
    // `onIdle(bool)` é chamado quando o wallpaper inteiro passa a ficar
    // escondido (ou deixa de ficar).
    constructor(settings, isRenderer, connectors, onIdle) {
        this._settings = settings;
        this._isRenderer = isRenderer;
        this._connectors = connectors;
        this._onIdle = onIdle;
        this._idle = false;
        this._queuedId = 0;
        this._sent = new Map();
        this._powerSaving = null;
        this._onBattery = false;
        this._screenOff = false;
        this._settleId = 0;
        this._watched = new Set();

        this._watchId = Gio.bus_watch_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            () => this._resend(), null);

        const queue = () => this._queueEvaluate();
        global.display.connectObject(
            'in-fullscreen-changed', queue,
            'restacked', queue,
            'window-created', (_d, window) => this._watch(window),
            this);
        global.window_manager.connectObject(
            'switch-workspace', queue,
            'minimize', queue,
            'unminimize', queue,
            'size-change', queue,
            'destroy', queue,
            this);
        // A visão geral mostra o fundo: retomar sem esperar.
        Main.overview.connectObject(
            'showing', () => this._evaluate(),
            'hidden', queue,
            this);
        Main.layoutManager.connectObject(
            'monitors-changed', queue, this);
        global.backend.get_monitor_manager().connectObject(
            'power-save-mode-changed', (_mm, mode) => {
                // O enum não é exposto ao GJS; 0 é "ligada".
                this._screenOff = mode !== 0;
                this._evaluate();
            }, this);
        this._settings.connectObject(
            'changed::pause-when-covered', () => this._evaluate(),
            'changed::pause-with-windows', () => this._evaluate(),
            'changed::battery-mode', () => this._evaluate(),
            this);

        for (const actor of global.get_window_actors())
            this._watch(actor.meta_window);

        this._initBattery();
        this._evaluate();
    }

    // --- bateria ---

    async _initBattery() {
        this._cancellable = new Gio.Cancellable();
        try {
            this._upower = await Gio.DBusProxy.new_for_bus(
                Gio.BusType.SYSTEM, Gio.DBusProxyFlags.NONE, null,
                'org.freedesktop.UPower',
                '/org/freedesktop/UPower/devices/DisplayDevice',
                'org.freedesktop.UPower.Device', this._cancellable);
        } catch {
            // Sem UPower não há motivo de bateria; o resto segue.
            return;
        }
        this._upower.connectObject(
            'g-properties-changed', () => this._syncBattery(), this);
        this._syncBattery();
    }

    _syncBattery() {
        const state = this._upower?.get_cached_property('State')?.unpack();
        this.setOnBattery(state === UPOWER_STATE_DISCHARGING);
    }

    setOnBattery(onBattery) {
        if (this._onBattery === onBattery)
            return;
        this._onBattery = onBattery;
        this._evaluate();
    }

    // --- janelas ---

    _watch(window) {
        // Janela nova do renderer (subiu ou voltou da suspensão): os motivos
        // por monitor dependem dela.
        if (this._isRenderer(window)) {
            this._queueEvaluate();
            return;
        }
        if (!window || this._watched.has(window))
            return;
        this._watched.add(window);
        window.connectObject(
            'position-changed', () => this._queueEvaluate(),
            'size-changed', () => this._queueEvaluate(),
            'unmanaged', () => {
                window.disconnectObject(this);
                this._watched.delete(window);
                this._queueEvaluate();
            }, this);
    }

    _coveringWindows(monitorIndex) {
        const workspace = global.workspace_manager.get_active_workspace();
        return [...this._watched].filter(window =>
            !this._isRenderer(window) &&
            window.get_monitor() === monitorIndex &&
            window.located_on_workspace(workspace) &&
            window.showing_on_its_workspace() &&
            window.get_window_type() !== Meta.WindowType.DESKTOP &&
            // Os ícones da área de trabalho (DING) são uma janela do tamanho
            // da tela, mas transparente.
            window.get_gtk_application_id() !== 'com.rastersoft.ding');
    }

    _isCovered(monitorIndex) {
        const windows = this._coveringWindows(monitorIndex);
        if (windows.some(w => w.is_maximized()))
            return true;
        // "Só animar com a área de trabalho livre": basta uma janela à vista.
        if (this._settings.get_boolean('pause-with-windows'))
            return windows.some(w => !w.minimized && REAL_WINDOWS.has(w.get_window_type()));

        const area = Main.layoutManager.getWorkAreaForMonitor(monitorIndex);
        const rects = [];
        for (const window of windows) {
            const frame = window.get_frame_rect();
            const x1 = Math.max(frame.x, area.x);
            const y1 = Math.max(frame.y, area.y);
            const x2 = Math.min(frame.x + frame.width, area.x + area.width);
            const y2 = Math.min(frame.y + frame.height, area.y + area.height);
            if (x2 > x1 && y2 > y1)
                rects.push({x1, y1, x2, y2});
        }
        return unionArea(rects) >= COVERED_FRACTION * area.width * area.height;
    }

    // --- decisão ---

    _compute() {
        // A mesma conta de cobertura serve ao motivo geral e ao do monitor.
        const coveredCache = new Map();
        const isCovered = index => {
            if (!coveredCache.has(index))
                coveredCache.set(index, this._isCovered(index));
            return coveredCache.get(index);
        };
        const monitors = Main.layoutManager.monitors.map((_m, i) => i);
        const overview = Main.overview.visible;
        // Na visão geral o fundo aparece mesmo com janela em tela cheia.
        const fullscreen = !overview && monitors.length > 0 &&
            monitors.every(i => global.display.get_monitor_in_fullscreen(i));
        const covered = !overview && !fullscreen && monitors.length > 0 &&
            this._settings.get_boolean('pause-when-covered') &&
            monitors.every(isCovered);
        const mode = this._settings.get_string('battery-mode');
        // Por monitor: com uma janela maximizada num e a área de trabalho à
        // vista no outro, só o primeiro para de desenhar.
        const perMonitor = {};
        const coverPauses = this._settings.get_boolean('pause-when-covered');
        for (const [index, connector] of this._connectors()) {
            perMonitor[`fullscreen@${connector}`] = !overview &&
                global.display.get_monitor_in_fullscreen(index);
            perMonitor[`covered@${connector}`] = !overview && coverPauses &&
                isCovered(index);
        }
        // Um monitor que saiu não segura mais nenhum motivo.
        for (const reason of this._sent.keys()) {
            if (reason.includes('@') && !(reason in perMonitor))
                perMonitor[reason] = false;
        }
        return {
            reasons: {
                fullscreen,
                covered,
                'screen-off': this._screenOff,
                battery: this._onBattery && mode === 'pause',
                ...perMonitor,
            },
            powerSaving: this._onBattery && mode === 'limit',
        };
    }

    _queueEvaluate() {
        if (this._queuedId)
            return;
        this._queuedId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, EVALUATE_MS, () => {
            this._queuedId = 0;
            this._evaluate();
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearQueued() {
        if (this._queuedId) {
            GLib.source_remove(this._queuedId);
            this._queuedId = 0;
        }
    }

    _syncIdle() {
        const idle = IDLE_REASONS.some(reason => this._sent.get(reason));
        if (idle === this._idle)
            return;
        this._idle = idle;
        this._onIdle?.(idle);
    }

    _evaluate() {
        this._clearQueued();
        const {reasons, powerSaving} = this._compute();
        this._setPowerSaving(powerSaving);

        // Motivos que saem valem na hora.
        for (const [reason, active] of Object.entries(reasons)) {
            if (!active)
                this._setReason(reason, false);
        }
        const entering = Object.entries(reasons)
            .some(([reason, active]) => active && !this._sent.get(reason));
        if (!entering) {
            this._clearSettle();
        } else if (!this._settleId) {
            this._settleId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SETTLE_MS, () => {
                this._settleId = 0;
                const settled = this._compute().reasons;
                for (const [reason, active] of Object.entries(settled))
                    this._setReason(reason, active);
                this._syncIdle();
                return GLib.SOURCE_REMOVE;
            });
        }
        this._syncIdle();
    }

    _clearSettle() {
        if (this._settleId) {
            GLib.source_remove(this._settleId);
            this._settleId = 0;
        }
    }

    // --- D-Bus ---

    _call(method, parameters) {
        Gio.DBus.session.call(
            BUS_NAME, OBJECT_PATH, BUS_NAME, method, parameters, null,
            Gio.DBusCallFlags.NO_AUTO_START, -1, null, (connection, result) => {
                try {
                    connection.call_finish(result);
                } catch {
                    // Renderer fora do ar: _resend repete tudo quando voltar.
                }
            });
    }

    _setReason(reason, active) {
        if (!!this._sent.get(reason) === active)
            return;
        this._sent.set(reason, active);
        this._call('SetPaused', new GLib.Variant('(bs)', [active, reason]));
    }

    _setPowerSaving(enabled) {
        if (this._powerSaving === enabled)
            return;
        this._powerSaving = enabled;
        this._call('SetPowerSaving', new GLib.Variant('(b)', [enabled]));
    }

    // Um renderer recém-iniciado não sabe de nada: repete o estado atual.
    _resend() {
        for (const [reason, active] of this._sent) {
            if (active)
                this._call('SetPaused', new GLib.Variant('(bs)', [true, reason]));
        }
        if (this._powerSaving)
            this._call('SetPowerSaving', new GLib.Variant('(b)', [true]));
    }

    get reasons() {
        return [...this._sent].filter(([, active]) => active).map(([r]) => r);
    }

    destroy() {
        this._clearSettle();
        this._clearQueued();
        this._cancellable?.cancel();
        this._upower?.disconnectObject(this);
        this._upower = null;
        Gio.bus_unwatch_name(this._watchId);
        global.display.disconnectObject(this);
        global.window_manager.disconnectObject(this);
        Main.overview.disconnectObject(this);
        Main.layoutManager.disconnectObject(this);
        global.backend.get_monitor_manager().disconnectObject(this);
        this._settings.disconnectObject(this);
        for (const window of this._watched)
            window.disconnectObject(this);
        this._watched.clear();
    }
}
