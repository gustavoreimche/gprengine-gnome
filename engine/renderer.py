"""Renderer: uma janela por monitor desenhando o shader atual.

Não sabe nada sobre janelas de outros apps. Quem decide pausar é a extensão,
que chama SetPaused por D-Bus.
"""

import json
import os
import random
import re
import signal
import sys
import threading
import time

import cairo
import gi

gi.require_version('Gdk', '4.0')
gi.require_version('Gtk', '4.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, OBJECT_PATH, gl, packages, weather  # noqa: E402
from .settings import load_settings  # noqa: E402

INTERFACE_XML = f"""
<node>
  <interface name="{APP_ID}">
    <method name="Apply"><arg type="s" name="id" direction="in"/></method>
    <method name="Next"/>
    <method name="Previous"/>
    <method name="SetPaused">
      <arg type="b" name="paused" direction="in"/>
      <arg type="s" name="reason" direction="in"/>
    </method>
    <method name="SetPowerSaving">
      <arg type="b" name="enabled" direction="in"/>
    </method>
    <method name="Reload"/>
    <method name="List"><arg type="s" name="json" direction="out"/></method>
    <method name="Stats"><arg type="s" name="json" direction="out"/></method>
    <method name="Freeze"><arg type="s" name="json" direction="out"/></method>
    <property name="Current" type="s" access="read"/>
    <property name="Paused" type="b" access="read"/>
    <signal name="Changed"/>
  </interface>
</node>
"""

POWER_SAVING_FPS = 15
THUMB_SIZE = (480, 300)
THUMB_TIME = 5.0
# Um salto maior que isso entre dois quadros é engasgo, não animação.
MAX_DELTA = 0.25
# O tempo é consultado a cada WEATHER_EVERY s (e, numa falha, de novo em
# WEATHER_RETRY s), e só enquanto o wallpaper atual usa iWeather. Um valor
# novo entra aos poucos, ao longo de WEATHER_BLEND s.
WEATHER_EVERY = 15 * 60
WEATHER_RETRY = 5 * 60
WEATHER_BLEND = 90.0

CACHE_DIR = os.path.dirname(packages.THUMB_DIR)
# Resultado da compilação de cada wallpaper, para não recompilar todos a cada
# vez que o renderer sobe.
VALIDATION_CACHE = os.path.join(CACHE_DIR, 'validated.json')
# O quadro de cada monitor gravado por Freeze, que a extensão mostra enquanto
# o renderer está fora do ar.
FROZEN_DIR = os.path.join(CACHE_DIR, 'frozen')
# O relógio da animação, para o renderer seguinte continuar de onde este
# parou em vez de voltar a zero.
CLOCK_FILE = os.path.join(CACHE_DIR, 'clock.json')

# Uniforms que mudam a cada quadro e os que só mudam de segundo em segundo.
ANIMATED_RE = re.compile(r'\b(iTime|iTimeDelta|iFrame)\b')
CLOCK_RE = re.compile(r'\b(iDate|iWeather)\b')


class WallpaperWindow(Gtk.Window):
    def __init__(self, engine, monitor):
        super().__init__(application=engine, decorated=False,
                         title=f'gprengine:{monitor.get_connector()}')
        self.engine = engine
        self.monitor = monitor
        self.frames = 0
        self._program = None
        self._program_id = None
        self._target = gl.Target()
        self._vao = gl.c_uint(0)
        self._last_time = 0.0
        self.size = (0, 0)
        self.target_size = (0, 0)

        # Do tamanho exato do monitor, para o shader sair pixel a pixel. Tem
        # de ser tamanho mínimo: o GTK não deixa uma janela comum passar da
        # área útil que o compositor informa, a não ser que ela não caiba em
        # menos. A extensão cuida da posição.
        geometry = monitor.get_geometry()
        self.set_size_request(geometry.width, geometry.height)
        self.set_focusable(False)
        # Alt+F4 ou "fechar" do shell não derrubam o wallpaper.
        self.connect('close-request', lambda *_: True)
        self.connect('realize', self._on_window_realize)

        self.area = Gtk.GLArea(auto_render=False, focusable=False)
        self.area.set_allowed_apis(Gdk.GLAPI.GL)
        self.area.set_required_version(3, 3)
        self.area.connect('realize', self._on_realize)
        self.area.connect('unrealize', self._on_unrealize)
        self.area.connect('render', self._on_render)
        self.area.connect('resize', self._on_resize)
        self.set_child(self.area)

    def _on_window_realize(self, _window):
        surface = self.get_surface()
        surface.connect('layout', lambda *_: self._pass_input_through())
        self._pass_input_through()

    def _pass_input_through(self):
        # Região de entrada vazia: cliques atravessam e chegam à área de
        # trabalho, como se a janela não existisse.
        self.get_surface().set_input_region(cairo.Region())

    # --- contexto GL ---

    def _on_realize(self, area):
        area.make_current()
        if area.get_error():
            self.engine.fail(f'OpenGL indisponível: {area.get_error().message}')
            return
        gl.glGenVertexArrays(1, gl.byref(self._vao))
        self.engine.on_window_realized(self)
        self.engine.schedule_frames()

    def _on_unrealize(self, area):
        area.make_current()
        if area.get_error():
            return
        if self._program:
            self._program.destroy()
            self._program = None
        self._target.destroy()
        if self._vao.value:
            gl.glDeleteVertexArrays(1, gl.byref(self._vao))
            self._vao = gl.c_uint(0)

    def _on_resize(self, area, width, height):
        # Tamanho do framebuffer em pixels, já com a escala HiDPI.
        self.size = (width, height)
        area.queue_render()

    def _density(self):
        """Fração do framebuffer que corresponde aos pixels reais da tela.

        Com escala fracionária (133 %, por exemplo) o GTK entrega um
        framebuffer na escala inteira de cima (200 %) e o compositor o reduz.
        Desenhar o shader nesse tamanho seria calcular mais que o dobro dos
        pixels que a tela tem; ele é desenhado no tamanho real e ampliado."""
        surface = self.get_surface()
        if surface is None:
            return 1.0
        try:
            real = surface.get_scale()
        except AttributeError:      # GTK anterior ao 4.12
            return 1.0
        whole = surface.get_scale_factor()
        return min(1.0, real / whole) if whole > 0 and real > 0 else 1.0

    def make_current(self):
        if not self.area.get_realized():
            return False
        self.area.make_current()
        return self.area.get_error() is None

    # --- quadros ---

    def tick(self):
        """Um quadro novo da animação. Quem chama é o timer do Engine."""
        self.frames += 1
        self.engine.frames += 1
        self.area.queue_render()

    # --- desenho ---

    def _sync_program(self):
        pkg = self.engine.current_package()
        wanted = pkg.id if pkg else None
        if wanted == self._program_id:
            return
        # O wallpaper em uso está com erro enquanto é editado: fica o que já
        # estava compilado (ver Engine.reload).
        broken = self.engine.package(self.engine.current)
        if (pkg is None and broken and broken.error and self._program and
                self._program_id == broken.id):
            return
        if self._program:
            self._program.destroy()
            self._program = None
        self._program_id = wanted
        if pkg:
            try:
                self._program = gl.Program(pkg.source())
            except (gl.ShaderError, OSError) as e:
                # Já foi validado em Apply; só chega aqui se o arquivo mudou.
                self.engine.report_error(pkg, str(e))

    def _on_render(self, area, _context):
        width, height = self.size
        # O GTK só ajusta o viewport ao redimensionar, e as miniaturas mexem
        # nele no mesmo contexto.
        gl.glViewport(0, 0, width, height)
        self._sync_program()
        if not self._program or width <= 0 or height <= 0:
            gl.glClearColor(0.0, 0.0, 0.0, 1.0)
            gl.glClear(gl.COLOR_BUFFER_BIT)
            return True

        now = self.engine.clock()
        delta = min(max(now - self._last_time, 0.0), MAX_DELTA)
        self._last_time = now
        scale = self.engine.render_scale / 100 * self._density()
        tw, th = max(1, round(width * scale)), max(1, round(height * scale))
        self.target_size = (tw, th)

        for cap in (gl.BLEND, gl.DEPTH_TEST, gl.SCISSOR_TEST):
            gl.glDisable(cap)
        gl.glBindVertexArray(self._vao)
        args = (now, delta, self.frames, self.engine.date(),
                self.engine.weather())
        if (tw, th) == (width, height):
            self._program.draw(width, height, *args)
        else:
            screen = gl.bound_draw_framebuffer()
            self._target.ensure(tw, th)
            gl.glBindFramebuffer(gl.FRAMEBUFFER, self._target.fbo)
            gl.glViewport(0, 0, tw, th)
            self._program.draw(tw, th, *args)
            gl.glBindFramebuffer(gl.READ_FRAMEBUFFER, self._target.fbo)
            gl.glBindFramebuffer(gl.DRAW_FRAMEBUFFER, screen)
            gl.glViewport(0, 0, width, height)
            gl.glBlitFramebuffer(0, 0, tw, th, 0, 0, width, height,
                                 gl.COLOR_BUFFER_BIT, gl.LINEAR)
            gl.glBindFramebuffer(gl.FRAMEBUFFER, screen)
        gl.glBindVertexArray(0)
        gl.glUseProgram(0)
        return True

    def render_thumbnail(self, program, path):
        """Um quadro parado em THUMB_TIME, gravado como PNG."""
        self._save_frame(program, *THUMB_SIZE, path,
                         (THUMB_TIME, 1 / 30, 150, self.engine.date(),
                          self.engine.weather()))

    def render_still(self, path):
        """O quadro que está na tela agora, gravado como PNG, no tamanho em
        que o shader é desenhado. Falso se ainda não há o que gravar."""
        width, height = self.target_size
        if (width <= 0 or height <= 0 or not self._program or
                not self.make_current()):
            return False
        self._save_frame(self._program, width, height, path,
                         (self.engine.clock(), 0.0, self.frames,
                          self.engine.date(), self.engine.weather()),
                         fast=True)
        return True

    def _save_frame(self, program, width, height, path, args, fast=False):
        target = gl.Target()
        try:
            target.ensure(width, height)
            gl.glViewport(0, 0, width, height)
            gl.glBindVertexArray(self._vao)
            program.draw(width, height, *args)
            gl.glBindVertexArray(0)
            gl.glUseProgram(0)
            data = gl.read_rgba(width, height)
        finally:
            gl.glBindFramebuffer(gl.FRAMEBUFFER, 0)
            target.destroy()
        pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, True, 8,
            width, height, width * 4)
        # O GL entrega de baixo para cima.
        pixbuf = pixbuf.flip(False)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f'{path}.tmp'
        # Compressão leve: o quadro congelado é gravado com pressa, na hora de
        # o renderer sair.
        keys, values = (['compression'], ['1']) if fast else ([], [])
        pixbuf.savev(tmp, 'png', keys, values)
        os.replace(tmp, path)


class Engine(Gtk.Application):
    def __init__(self):
        # Um renderer novo toma o lugar do antigo em vez de se dar por
        # duplicado: ao religar a extensão o antigo ainda pode estar saindo.
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.ALLOW_REPLACEMENT |
                         Gio.ApplicationFlags.REPLACE)
        self.packages = []
        self.current = ''
        self.reasons = set()
        self.power_saving = False
        self.frames = 0
        self.windows = {}
        self.gl_renderer = ''
        self.gl_version = ''
        self._elapsed = 0.0
        self._resumed_at = time.monotonic()
        self._speed = 1.0
        self._rotation = 0
        self._monitors = []
        self._reload_id = 0
        self.monitor_reasons = {}
        self._editing = False
        self._validated = False
        self._registration = 0
        self._fps_window = (time.monotonic(), 0, 0.0)
        self._weather_from = self._weather_to = weather.CLEAR
        self._weather_since = 0.0
        self._weather_next = 0.0
        self._weather_where = None
        self._weather_busy = False
        self._weather_info = {}
        self._frame_id = 0
        self._rates = {}

    # --- ciclo de vida ---

    def do_dbus_register(self, connection, object_path):
        # Aqui, e não no startup: o objeto precisa existir antes de o nome
        # aparecer no barramento, senão quem observa o nome chama cedo demais.
        Gtk.Application.do_dbus_register(self, connection, object_path)
        node = Gio.DBusNodeInfo.new_for_xml(INTERFACE_XML)
        self._registration = connection.register_object(
            OBJECT_PATH, node.interfaces[0], self._on_method_call,
            self._on_get_property, None)
        return True

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self._restore_clock()
        # SIGTERM (troca de placa, extensão desligada) guarda o relógio antes
        # de sair.
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self._on_term)
        self.settings = load_settings()
        self.settings.connect('changed::current', self._on_current_setting)
        self.settings.connect('changed::render-scale', self._on_draw_setting)
        self.settings.connect('changed::fps-limit', self._on_draw_setting)
        self.settings.connect('changed::speed', self._on_speed_setting)
        self._speed = self.settings.get_double('speed')
        self.settings.connect('changed::playlist-active', self._on_playlist_setting)
        self.settings.connect('changed::playlist-interval', self._restart_rotation)
        self._restart_rotation()
        cached, info = weather.load_cache()
        if cached:
            self._weather_from = self._weather_to = cached
            self._weather_info = info
            self._weather_where = (info.get('latitude'), info.get('longitude'))
        for key in ('weather-latitude', 'weather-longitude'):
            self.settings.connect(f'changed::{key}', lambda *_: self._weather_tick())
        GLib.timeout_add_seconds(60, self._weather_tick)
        self.packages = packages.discover()
        self.current = self.settings.get_string('current')
        self._weather_tick()

        self.hold()
        monitors = Gdk.Display.get_default().get_monitors()
        monitors.connect('items-changed', lambda *_: self._sync_monitors())
        self._sync_monitors()
        self._watch_user()

    def do_activate(self):
        pass

    def _on_term(self):
        self._save_clock()
        self.quit()
        return GLib.SOURCE_REMOVE

    def _save_clock(self):
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = f'{CLOCK_FILE}.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'elapsed': self.clock(), 'saved': time.time()}, f)
            os.replace(tmp, CLOCK_FILE)
        except OSError as e:
            print(f'gprengine: relógio: {e}', file=sys.stderr)

    def _restore_clock(self):
        try:
            with open(CLOCK_FILE, encoding='utf-8') as f:
                elapsed = float(json.load(f)['elapsed'])
            os.remove(CLOCK_FILE)
        except (OSError, ValueError, KeyError, TypeError):
            return
        if elapsed >= 0:
            self._elapsed = elapsed

    def fail(self, message):
        print(f'gprengine: {message}', file=sys.stderr)
        self.quit()

    def _sync_monitors(self):
        monitors = Gdk.Display.get_default().get_monitors()
        present = {}
        for i in range(monitors.get_n_items()):
            monitor = monitors.get_item(i)
            if monitor.get_connector():
                present[monitor.get_connector()] = monitor
        for connector in list(self.windows):
            if connector not in present:
                self.windows.pop(connector).destroy()
        for connector, monitor in present.items():
            if connector not in self.windows:
                window = WallpaperWindow(self, monitor)
                self.windows[connector] = window
                window.present()

    # --- estado ---

    @property
    def paused(self):
        return bool(self.reasons)

    @property
    def fps(self):
        limit = self.settings.get_int('fps-limit')
        return min(limit, POWER_SAVING_FPS) if self.power_saving else limit

    @property
    def render_scale(self):
        return self.settings.get_int('render-scale')

    # --- ritmo dos quadros ---

    def _content_rate(self, pkg):
        """Quantos quadros por segundo o conteúdo pede, antes do limite do
        usuário: None (o limite do usuário), 1 (só muda de segundo em
        segundo, como um relógio sem animação) ou 0 (imagem parada)."""
        try:
            source = pkg.source()
        except OSError:
            return None
        if ANIMATED_RE.search(source):
            return pkg.fps or None
        if CLOCK_RE.search(source):
            return 1
        return 0

    def frame_rate(self):
        """Quadros por segundo de verdade: o menor entre o limite do usuário
        (e o da bateria) e o que o wallpaper atual precisa."""
        pkg = self.current_package()
        if pkg is None:
            return 0
        if pkg.id not in self._rates:
            self._rates[pkg.id] = self._content_rate(pkg)
        rate = self._rates[pkg.id]
        return self.fps if rate is None else min(self.fps, rate)

    def _running_windows(self):
        return [w for c, w in self.windows.items()
                if self.runs(c) and w.area.get_realized()]

    def schedule_frames(self):
        """Liga, desliga ou refaz o timer dos quadros.

        Um timer só, na taxa do wallpaper, para todas as janelas: entre um
        quadro e outro o processo dorme. (O tick do GTK viria a cada quadro
        do monitor, 60 vezes ou mais por segundo, para usar só alguns.)"""
        if self._frame_id:
            GLib.source_remove(self._frame_id)
            self._frame_id = 0
        if not self._running_windows():
            return
        rate = self.frame_rate()
        if rate == 1:
            # No virar do segundo, para o relógio não andar atrasado.
            self._frame_id = GLib.timeout_add(self._until_next_second(),
                                              self._on_second)
        elif rate > 0:
            self._frame_id = GLib.timeout_add(max(1, round(1000 / rate)),
                                              self._on_frame)

    @staticmethod
    def _until_next_second():
        return int((1.0 - time.time() % 1.0) * 1000) + 5

    def _tick_windows(self):
        for window in self._running_windows():
            window.tick()

    def _on_frame(self):
        self._tick_windows()
        return GLib.SOURCE_CONTINUE

    def _on_second(self):
        self._tick_windows()
        self._frame_id = GLib.timeout_add(self._until_next_second(),
                                          self._on_second)
        return GLib.SOURCE_REMOVE

    def clock(self):
        """Segundos de animação. Não anda enquanto pausado."""
        if self.paused:
            return self._elapsed
        return self._elapsed + (time.monotonic() - self._resumed_at) * self._speed

    @staticmethod
    def date():
        # Como no Shadertoy, os segundos levam a fração: dá para animar
        # ponteiros e barras de segundos sem pulos.
        now = time.time()
        t = time.localtime(now)
        return (float(t.tm_year), float(t.tm_mon - 1), float(t.tm_mday),
                t.tm_hour * 3600.0 + t.tm_min * 60.0 + t.tm_sec + now % 1.0)

    # --- tempo (iWeather) ---

    def weather(self):
        """O vec4 iWeather deste quadro, passando do valor antigo ao novo."""
        k = min(max((time.monotonic() - self._weather_since) / WEATHER_BLEND, 0.0), 1.0)
        k = k * k * (3.0 - 2.0 * k)
        return tuple(a + (b - a) * k for a, b in zip(self._weather_from, self._weather_to))

    def _uses_weather(self):
        pkg = self.current_package()
        try:
            return bool(pkg) and 'iWeather' in pkg.source()
        except OSError:
            return False

    def _weather_tick(self):
        where = (self.settings.get_double('weather-latitude'),
                 self.settings.get_double('weather-longitude'))
        due = time.monotonic() >= self._weather_next or where != self._weather_where
        if due and not self._weather_busy and self._uses_weather():
            self._weather_busy = True
            threading.Thread(target=self._fetch_weather, args=(where,),
                             daemon=True).start()
        return True

    def _fetch_weather(self, where):
        try:
            value, current = weather.fetch(*where)
            weather.save_cache(value, current, *where, time.time())
            GLib.idle_add(self._on_weather, where, value, current, None)
        except (weather.WeatherError, OSError) as e:
            GLib.idle_add(self._on_weather, where, None, None, str(e))

    def _on_weather(self, where, value, current, error):
        self._weather_busy = False
        if error:
            print(f'gprengine: {error}', file=sys.stderr)
            self._weather_next = time.monotonic() + WEATHER_RETRY
            return False
        self._weather_from = self.weather()
        self._weather_to = value
        self._weather_since = time.monotonic()
        self._weather_next = self._weather_since + WEATHER_EVERY
        self._weather_where = where
        self._weather_info = {'current': current, 'fetched_at': time.time()}
        self.redraw()
        return False

    def package(self, pkg_id):
        return next((p for p in self.packages if p.id == pkg_id), None)

    def current_package(self):
        pkg = self.package(self.current)
        return pkg if pkg and pkg.usable else None

    def usable(self):
        return [p for p in self.packages if p.usable]

    def runs(self, connector):
        """Verdadeiro se a janela deste monitor deve estar desenhando."""
        return not self.paused and not self.monitor_reasons.get(connector)

    def set_paused(self, paused, reason):
        # 'covered@HDMI-1': o motivo vale só para a janela daquele monitor.
        # Os outros monitores continuam animando.
        if '@' in reason:
            connector = reason.split('@', 1)[1]
            held = self.monitor_reasons.setdefault(connector, set())
            if paused:
                held.add(reason)
            else:
                held.discard(reason)
            self.schedule_frames()
            self._emit_changed([])
            return
        was = self.paused
        if paused:
            self.reasons.add(reason)
        else:
            self.reasons.discard(reason)
        if was == self.paused:
            return
        if self.paused:
            self._elapsed += (time.monotonic() - self._resumed_at) * self._speed
        else:
            self._resumed_at = time.monotonic()
        self.schedule_frames()
        self._emit_changed(['Paused'])

    def set_current(self, pkg_id):
        if pkg_id == self.current:
            return
        self.current = pkg_id
        if self.settings.get_string('current') != pkg_id:
            self.settings.set_string('current', pkg_id)
        self.redraw()
        self.schedule_frames()
        self._emit_changed(['Current'])
        self._weather_tick()

    def redraw(self):
        for window in self.windows.values():
            window.area.queue_render()

    def report_error(self, pkg, message):
        pkg.error = message
        fallback = next((p for p in self.usable()), None)
        GLib.idle_add(self.set_current, fallback.id if fallback else '')

    def apply(self, pkg_id):
        pkg = self.package(pkg_id)
        if pkg is None:
            raise ValueError(f'wallpaper {pkg_id!r} não existe')
        if pkg.unsupported:
            raise ValueError(f'tipo {pkg.type!r} ainda não suportado')
        if pkg.error and pkg.type != 'glsl':
            raise ValueError(pkg.error)
        # Recompila sempre: o autor pode ter acabado de corrigir o arquivo.
        self._check(pkg)
        if pkg.error:
            self._emit_changed([])
            raise ValueError(pkg.error)
        self._rates.pop(pkg_id, None)
        for window in self.windows.values():
            window._program_id = None
        if pkg_id == self.current:
            self.redraw()
            self.schedule_frames()
            self._emit_changed([])
        else:
            self.set_current(pkg_id)

    def playlist(self):
        """Ids utilizáveis da lista em uso; vazio se não há lista ativa."""
        name = self.settings.get_string('playlist-active')
        if not name:
            return []
        ids = self.settings.get_value('playlists').unpack().get(name, [])
        usable = {p.id for p in self.usable()}
        return [i for i in ids if i in usable]

    def step(self, offset):
        # Com uma lista ativa, anterior/próximo andam dentro dela.
        ids = self.playlist() or [p.id for p in self.usable()]
        if not ids:
            return
        index = ids.index(self.current) if self.current in ids else -offset
        self.set_current(ids[(index + offset) % len(ids)])

    def reload(self, editing=False):
        """Relê as pastas. Com `editing` (um arquivo do usuário mudou), um
        erro no wallpaper em uso não troca de wallpaper: o último quadro que
        compilou continua na tela até o arquivo ser consertado."""
        self.packages = packages.discover()
        self._rates.clear()
        self._validated = False
        self._editing = editing
        self._validate()
        self._editing = False
        current = self.package(self.current)
        if not (editing and current and current.error):
            for window in self.windows.values():
                window._program_id = None
        self.redraw()
        self.schedule_frames()
        self._watch_user()

    def _watch_user(self):
        """Vigia a pasta de wallpapers do usuário: salvar um shader (ou
        criar, instalar, apagar um wallpaper) recarrega sozinho."""
        for monitor in self._monitors:
            monitor.cancel()
        self._monitors = []
        dirs = {packages.USER_DIR}
        for pkg in self.packages:
            if not pkg.builtin:
                dirs.add(pkg.path)
                if pkg.entry:
                    dirs.add(os.path.dirname(pkg.entry))
        for path in dirs:
            try:
                os.makedirs(path, exist_ok=True)
                monitor = Gio.File.new_for_path(path).monitor_directory(
                    Gio.FileMonitorFlags.NONE, None)
            except (GLib.Error, OSError):
                continue
            monitor.connect('changed', self._on_user_changed)
            self._monitors.append(monitor)

    def _on_user_changed(self, _monitor, file, _other, _event):
        # Arquivos temporários de editor e de instalação não contam.
        if file.get_basename().startswith('.') or self._reload_id:
            return

        def fire():
            self._reload_id = 0
            self.reload(editing=True)
            return GLib.SOURCE_REMOVE

        self._reload_id = GLib.timeout_add(400, fire)

    # --- validação e miniaturas ---

    def _primary(self):
        return next((w for w in self.windows.values()
                     if w.area.get_realized()), None)

    def _stamp(self, pkg):
        try:
            return [pkg.entry, os.path.getmtime(pkg.entry)]
        except OSError:
            return None

    def _load_validation(self):
        try:
            with open(VALIDATION_CACHE, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        # Outro driver pode aceitar o que este recusa, e vice-versa.
        if (not isinstance(data, dict) or
                data.get('renderer') != self.gl_renderer or
                data.get('version') != self.gl_version):
            return {}
        return data.get('packages') or {}

    def _save_validation(self, results):
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = f'{VALIDATION_CACHE}.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'renderer': self.gl_renderer,
                           'version': self.gl_version,
                           'packages': results}, f)
            os.replace(tmp, VALIDATION_CACHE)
        except OSError as e:
            print(f'gprengine: cache de validação: {e}', file=sys.stderr)

    def _from_cache(self, pkg, hit):
        """Aplica um resultado guardado, se ainda vale para o arquivo atual
        (e a miniatura gerada ainda existe)."""
        stamp = self._stamp(pkg)
        if not hit or not stamp or hit.get('stamp') != stamp:
            return False
        error = hit.get('error', '')
        if not error and not pkg.thumbnail:
            path = os.path.join(packages.THUMB_DIR, f'{pkg.id}.png')
            try:
                if os.path.getmtime(path) < stamp[1]:
                    return False
            except OSError:
                return False
            pkg.thumbnail = path
        pkg.error = error
        return True

    def _check(self, pkg, thumbnail=False):
        """Compila o pacote no contexto de uma janela e grava o resultado em
        pkg.error. Sem janela realizada ainda, não faz nada."""
        window = self._primary()
        if not window or not pkg.entry or not window.make_current():
            return
        try:
            program = gl.Program(pkg.source())
        except (gl.ShaderError, OSError) as e:
            pkg.error = str(e)
            return
        pkg.error = ''
        try:
            if thumbnail and not pkg.thumbnail:
                path = os.path.join(packages.THUMB_DIR, f'{pkg.id}.png')
                if (not os.path.exists(path) or
                        os.path.getmtime(path) < os.path.getmtime(pkg.entry)):
                    window.render_thumbnail(program, path)
                pkg.thumbnail = path
        except (GLib.Error, OSError, RuntimeError) as e:
            print(f'gprengine: miniatura de {pkg.id}: {e}', file=sys.stderr)
        finally:
            program.destroy()

    def on_window_realized(self, window):
        if not self.gl_renderer:
            self.gl_renderer = gl.gl_string(gl.RENDERER)
            self.gl_version = gl.gl_string(gl.VERSION)
        self._validate()

    def _validate(self):
        if self._validated or not self._primary():
            return
        self._validated = True
        cache = self._load_validation()
        results = {}
        for pkg in self.packages:
            if pkg.type == 'glsl' and pkg.entry:
                if not self._from_cache(pkg, cache.get(pkg.id)):
                    self._check(pkg, thumbnail=True)
                stamp = self._stamp(pkg)
                if stamp:
                    results[pkg.id] = {'stamp': stamp, 'error': pkg.error}
        if results != cache:
            self._save_validation(results)
        broken = self.package(self.current)
        if not self.current_package() and not (
                self._editing and broken and broken.error):
            fallback = next(iter(self.usable()), None)
            self.current = fallback.id if fallback else ''
        self.redraw()
        self._emit_changed(['Current'])

    # --- GSettings ---

    def _on_current_setting(self, settings, _key):
        wanted = settings.get_string('current')
        if wanted == self.current:
            return
        try:
            self.apply(wanted)
        except ValueError as e:
            print(f'gprengine: {e}', file=sys.stderr)

    def _restart_rotation(self, *_):
        if self._rotation:
            GLib.source_remove(self._rotation)
            self._rotation = 0
        if self.settings.get_string('playlist-active'):
            self._rotation = GLib.timeout_add_seconds(
                self.settings.get_int('playlist-interval'), self._rotate)

    def _on_playlist_setting(self, *_):
        self._restart_rotation()
        ids = self.playlist()
        if ids and self.current not in ids:
            self.set_current(ids[0])

    def _rotate(self):
        ids = self.playlist()
        others = [i for i in ids if i != self.current]
        if not others:
            return True
        if self.settings.get_boolean('playlist-shuffle'):
            self.set_current(random.choice(others))
        else:
            self.step(1)
        return True

    def _on_speed_setting(self, settings, _key):
        # Fecha a conta do tempo já decorrido na velocidade antiga: a animação
        # segue de onde está, sem saltar.
        now = time.monotonic()
        if not self.paused:
            self._elapsed += (now - self._resumed_at) * self._speed
        self._resumed_at = now
        self._speed = settings.get_double('speed')

    def _on_draw_setting(self, *_):
        self.redraw()
        self.schedule_frames()

    # --- congelar ---

    def freeze(self):
        """Grava o quadro atual de cada monitor e o relógio da animação, para
        a extensão encerrar o renderer sem o fundo mudar. Devolve conector ->
        caminho do PNG."""
        try:
            for name in os.listdir(FROZEN_DIR):
                os.remove(os.path.join(FROZEN_DIR, name))
        except OSError:
            pass
        stamp = int(time.time() * 1000)
        frozen = {}
        for connector, window in self.windows.items():
            path = os.path.join(FROZEN_DIR, f'{connector}-{stamp}.png')
            try:
                if window.render_still(path):
                    frozen[connector] = path
            except (GLib.Error, OSError, RuntimeError) as e:
                print(f'gprengine: congelar {connector}: {e}', file=sys.stderr)
        self._save_clock()
        return frozen

    # --- D-Bus ---

    def _emit_changed(self, properties):
        connection = self.get_dbus_connection()
        if not connection or not self._registration:
            return
        values = {'Current': GLib.Variant('s', self.current),
                  'Paused': GLib.Variant('b', self.paused)}
        changed = {name: values[name] for name in properties}
        if changed:
            connection.emit_signal(
                None, OBJECT_PATH, 'org.freedesktop.DBus.Properties',
                'PropertiesChanged',
                GLib.Variant('(sa{sv}as)', (APP_ID, changed, [])))
        connection.emit_signal(None, OBJECT_PATH, APP_ID, 'Changed', None)

    def _measured_fps(self):
        started, frames, last = self._fps_window
        now = time.monotonic()
        if now - started >= 1.0:
            last = (self.frames - frames) / (now - started)
            self._fps_window = (now, self.frames, last)
        return round(last, 1)

    def stats(self):
        return {
            'frames': self.frames,
            'time': round(self.clock(), 3),
            'fps': self._measured_fps(),
            'fps_limit': self.fps,
            'frame_rate': self.frame_rate(),
            'paused': self.paused,
            'reasons': sorted(self.reasons),
            'power_saving': self.power_saving,
            'current': self.current,
            'render_scale': self.render_scale,
            'speed': self._speed,
            'monitor_reasons': {c: sorted(r) for c, r in self.monitor_reasons.items() if r},
            'playlist': self.settings.get_string('playlist-active'),
            'weather': {'city': self.settings.get_string('weather-city'),
                        'value': [round(v, 3) for v in self._weather_to],
                        'current': self._weather_info.get('current')},
            'gl_renderer': self.gl_renderer,
            'gl_version': self.gl_version,
            'windows': [{'title': w.get_title(), 'size': w.size,
                         'target': w.target_size, 'frames': w.frames}
                        for w in self.windows.values()],
        }

    def _on_method_call(self, _conn, _sender, _path, _iface, method, params,
                        invocation):
        try:
            result = None
            if method == 'Apply':
                self.apply(params.unpack()[0])
            elif method == 'Next':
                self.step(1)
            elif method == 'Previous':
                self.step(-1)
            elif method == 'SetPaused':
                self.set_paused(*params.unpack())
            elif method == 'SetPowerSaving':
                self.power_saving = params.unpack()[0]
                self.schedule_frames()
            elif method == 'Reload':
                self.reload()
            elif method == 'List':
                result = json.dumps([p.to_dict() for p in self.packages])
            elif method == 'Stats':
                result = json.dumps(self.stats())
            elif method == 'Freeze':
                result = json.dumps(self.freeze())
            invocation.return_value(
                GLib.Variant('(s)', (result,)) if result is not None else None)
        except ValueError as e:
            invocation.return_dbus_error(f'{APP_ID}.Error', str(e))

    def _on_get_property(self, _conn, _sender, _path, _iface, name):
        if name == 'Current':
            return GLib.Variant('s', self.current)
        if name == 'Paused':
            return GLib.Variant('b', self.paused)
        return None


def main():
    return Engine().run(sys.argv)
