import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const BUS_NAME = 'dev.gpr.GprEngine';
const OBJECT_PATH = '/dev/gpr/GprEngine';
const GALLERY_ID = 'dev.gpr.GprEngine.Gallery';
// Gravar os PNGs leva bem menos que isso; passou, encerra sem eles.
const FREEZE_TIMEOUT_MS = 5000;

// Encerra o renderer depois de `suspend-after` segundos com o wallpaper
// inteiro escondido (tela cheia, coberto, tela desligada): parado ele não
// gasta CPU, mas segura a memória do processo e da GPU. Antes de sair, o
// renderer grava o último quadro, que fica no fundo até ele voltar.
export class Suspender {
    constructor(process, wallpaper, settings) {
        this._process = process;
        this._wallpaper = wallpaper;
        this._settings = settings;
        this._idle = false;
        this._galleryOpen = false;
        this._timerId = 0;
        this._cancellable = null;

        // Com a galeria aberta o renderer fica: ela conversa com ele.
        this._galleryWatch = Gio.bus_watch_name(
            Gio.BusType.SESSION, GALLERY_ID, Gio.BusNameWatcherFlags.NONE,
            () => {
                this._galleryOpen = true;
                this._sync();
            },
            () => {
                this._galleryOpen = false;
                this._sync();
            });
        this._settings.connectObject(
            'changed::suspend-after', () => {
                this._clearTimer();
                this._sync();
            }, this);
    }

    setIdle(idle) {
        this._idle = idle;
        this._sync();
    }

    _sync() {
        const after = this._settings.get_int('suspend-after');
        if (!this._idle || this._galleryOpen || after <= 0) {
            this._clearTimer();
            this._cancellable?.cancel();
            this._cancellable = null;
            this._process.resume();
            return;
        }
        if (this._timerId || this._cancellable || this._process.suspended)
            return;
        this._timerId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, after, () => {
            this._timerId = 0;
            this._suspend();
            return GLib.SOURCE_REMOVE;
        });
    }

    _suspend() {
        if (!this._process.pid)
            return;
        const cancellable = new Gio.Cancellable();
        this._cancellable = cancellable;
        Gio.DBus.session.call(
            BUS_NAME, OBJECT_PATH, BUS_NAME, 'Freeze', null,
            new GLib.VariantType('(s)'), Gio.DBusCallFlags.NO_AUTO_START,
            FREEZE_TIMEOUT_MS, cancellable, (connection, result) => {
                let frozen = {};
                try {
                    frozen = JSON.parse(connection.call_finish(result).deepUnpack()[0]);
                } catch (e) {
                    if (e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        return;
                    // Sem o quadro, o fundo estático do GNOME aparece se
                    // alguém olhar antes de o renderer voltar.
                }
                if (this._cancellable !== cancellable)
                    return;
                this._cancellable = null;
                this._wallpaper.setFrozen(frozen);
                this._process.suspend();
            });
    }

    _clearTimer() {
        if (this._timerId) {
            GLib.source_remove(this._timerId);
            this._timerId = 0;
        }
    }

    destroy() {
        this._clearTimer();
        this._cancellable?.cancel();
        this._cancellable = null;
        Gio.bus_unwatch_name(this._galleryWatch);
        this._settings.disconnectObject(this);
    }
}
