import os
import sys
import threading

FRAMES = ("C", "c", "ᗧ", "●")
ENV_KEY = "ORDERCART_TERM_BAR"
TICK_SECONDS = 0.12
CLEAR = "\r\033[2K"
YELLOW = "\033[93m"
RESET = "\033[0m"


def _console_attached():
    if os.name != "nt":
        return True
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        return False


def _resolve_stream(stream):
    if stream is not None:
        return stream
    if sys.__stdout__ is not None:
        return sys.__stdout__
    if os.name == "nt":
        try:
            return open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        except Exception:
            return None
    return sys.stdout


def _resolve_enabled(stream):
    if stream is None:
        return False
    override = os.environ.get(ENV_KEY)
    if override is not None:
        return override.strip().lower() not in ("", "0", "false", "off", "no")
    try:
        if stream.isatty():
            return True
    except Exception:
        pass
    return _console_attached()


class TerminalPacman:
    def __init__(self, stream=None, width=32, force=None):
        self.stream = _resolve_stream(stream)
        self.width = max(8, int(width))
        self.lock = threading.RLock()
        self.current = 0
        self.total = 0
        self.frame = 0
        self.active = False
        self._forced = force is not None
        self.enabled = bool(force) if force is not None else _resolve_enabled(self.stream)
        self._ansi_ready = False
        self._stop = threading.Event()
        self._ticker = None

    def _enable_ansi(self):
        if self._ansi_ready:
            return
        self._ansi_ready = True
        if os.name != "nt":
            return
        try:
            os.system("")
        except Exception:
            pass
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass

    def _write(self, text):
        if self.stream is None:
            self.enabled = False
            return
        try:
            self.stream.write(text)
            self.stream.flush()
        except Exception:
            self.enabled = False

    def _draw(self):
        pct = min(100, round((self.current / self.total) * 100)) if self.total else 0
        eaten = round((self.width * pct) / 100)
        face = YELLOW + FRAMES[self.frame % len(FRAMES)] + RESET
        trail = "-" * eaten
        balls = "•" * (self.width - eaten)
        line = " " + face + trail + balls + " %d/%d %d%%" % (
            self.current,
            self.total,
            pct,
        )
        self._write(CLEAR + line)

    def start(self, total=0):
        with self.lock:
            if self.stream is None:
                self.stream = _resolve_stream(None)
                if not self._forced:
                    self.enabled = _resolve_enabled(self.stream)
            self.active = True
            self.current = 0
            self.total = max(0, int(total or 0))
            self.frame = 0
            self._stop.clear()
            if self.enabled:
                self._enable_ansi()
                self._draw()
            ticker = self._ticker
        if not self.enabled:
            return
        if ticker is not None and ticker.is_alive():
            return
        thread = threading.Thread(
            target=self._tick_loop, name="PacmanTicker", daemon=True
        )
        self._ticker = thread
        thread.start()

    def _tick_loop(self):
        while not self._stop.wait(TICK_SECONDS):
            with self.lock:
                if not self.active or not self.enabled:
                    return
                self.frame = (self.frame + 1) % len(FRAMES)
                self._draw()

    def render(self, current, total):
        if not self.enabled:
            return
        with self.lock:
            self.current = max(0, int(current or 0))
            self.total = max(0, int(total or 0))
            self._draw()

    def redraw(self):
        if not self.enabled:
            return
        with self.lock:
            self._draw()

    def log(self, message):
        text = str(message or "")
        if not self.enabled:
            return
        with self.lock:
            if self.active:
                self._write(CLEAR)
            self._write(text + "\n")
            if self.active:
                self._draw()

    def finish(self):
        self._stop.set()
        ticker = self._ticker
        self._ticker = None
        if (
            ticker is not None
            and ticker.is_alive()
            and ticker is not threading.current_thread()
        ):
            ticker.join(timeout=0.5)
        with self.lock:
            if self.enabled and self.active:
                if self.total:
                    self.current = self.total
                    self._draw()
                else:
                    self._write(CLEAR)
                self._write("\n")
            self.active = False
            self.current = 0
            self.total = 0
