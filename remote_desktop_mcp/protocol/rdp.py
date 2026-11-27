import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import structlog
from mss import mss

from .base import DesktopSession
from .base import Key
from .base import MouseButton

logger = structlog.get_logger()

# FreeRDP 3 renamed the client binary; both spellings are in the wild.
FREERDP_CANDIDATES = ('xfreerdp', 'xfreerdp3')
XVFB_CANDIDATES = ('Xvfb',)
XVFB_TIMEOUT = 15.0
RDP_TIMEOUT = 45.0
PROBE_INTERVAL = 0.2
# Ignore the window manager's own decorations when looking for the RDP window.
MIN_WINDOW_WIDTH = 200
MIN_WINDOW_HEIGHT = 150


class SessionStartError(RuntimeError):
    """Raised when the RDP session cannot be started."""


def find_executable(candidates: tuple[str, ...]) -> str | None:
    """Return the first executable of ``candidates`` found on PATH."""
    for name in candidates:
        path = shutil.which(name)
        if path is not None:
            return path
    return None


def build_xfreerdp_command(
    binary: str,
    host: str,
    user: str,
    password: str,
    resolution: str,
) -> list[str]:
    """Build the FreeRDP command line.

    There is deliberately no ``/kbd`` flag: FreeRDP 3 rejects the historical
    ``/kbd:0x00000409`` form and aborts with "Command line parsing failed"
    before it ever connects. The Xvfb display we render into already uses the
    default US layout, so letting FreeRDP negotiate keeps both sides agreeing.
    """
    return [
        binary,
        f'/v:{host}',
        f'/u:{user}',
        f'/p:{password}',
        f'/size:{resolution}',
        '/cert:ignore',
        '/bpp:24',
        '+clipboard',
        '/relax-order-checks',
        '+fonts',
        '+aero',
        '+window-drag',
        '+menu-anims',
        '/network:auto',
        '/gdi:sw',
    ]


def wait_until(
    probe,
    timeout: float,
    description: str,
    interval: float = PROBE_INTERVAL,
    fail_check=None,
) -> None:
    """Poll ``probe`` until it is true, a fatal condition appears, or we time out.

    ``fail_check`` returns an error message when the thing we are waiting for
    can no longer arrive (for example the child process already exited).
    """
    deadline = time.monotonic() + timeout
    while True:
        if probe():
            return
        if fail_check is not None:
            failure = fail_check()
            if failure:
                raise SessionStartError(failure)
        if time.monotonic() >= deadline:
            raise SessionStartError(
                f'{description} did not become ready within {timeout:.0f}s',
            )
        time.sleep(interval)


class X11DisplayProbe:
    """Detect a mapped, plausibly sized window on an X display."""

    def __init__(self, display_name: str) -> None:
        self.display_name = display_name
        self._display = None

    def connect(self) -> bool:
        """Return True once the X server answers on the configured display."""
        if self._display is not None:
            return True
        try:
            from Xlib import display as xdisplay
            self._display = xdisplay.Display(self.display_name)
        except Exception:  # noqa: BLE001 - driver not up yet, or no X server
            self._display = None
            return False
        return True

    def has_window(self) -> bool:
        if not self.connect():
            return False
        try:
            from Xlib import X
            root = self._display.screen().root
            for window in root.query_tree().children:
                if window.get_attributes().map_state != X.IsViewable:
                    continue
                geometry = window.get_geometry()
                if (
                    geometry.width >= MIN_WINDOW_WIDTH
                    and geometry.height >= MIN_WINDOW_HEIGHT
                ):
                    return True
        except Exception:  # noqa: BLE001 - window vanished mid-query
            self.close()
            return False
        return False

    def screen_size(self) -> tuple[int, int]:
        if not self.connect():
            raise SessionStartError(
                f'cannot query display {self.display_name}: the X server is not responding',
            )
        try:
            # Xvfb is created with exactly ``resolution``, so the root window is
            # the display's true size. It also covers the same pixel space mss
            # captures on a single-screen Xvfb.
            geometry = self._display.screen().root.get_geometry()
            return geometry.width, geometry.height
        except Exception as error:  # noqa: BLE001 - display went away
            self.close()
            raise SessionStartError(
                f'cannot query the root window of {self.display_name}: {error}',
            ) from error

    def close(self) -> None:
        if self._display is not None:
            try:
                self._display.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass
            self._display = None

    __call__ = has_window


def _log_tail(path: Path, limit: int = 600) -> str:
    try:
        content = path.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return ''
    if not content:
        return ''
    return content[-limit:]


class RDPSession(DesktopSession):
    protocol = 'rdp'

    host: str
    user: str
    password: str
    display_num: str
    resolution: str
    xvfb_proc: subprocess.Popen[bytes] | None
    rdp_proc: subprocess.Popen[bytes] | None

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        display_num: str = ':99',
        resolution: str = '1280x720',
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.display_num = display_num
        self.resolution = resolution
        self.xvfb_proc = None
        self.rdp_proc = None
        self.probe = X11DisplayProbe(display_num)
        self._log_path: Path | None = None
        self._screen_size: tuple[int, int] | None = None

    def _set_display_env(self) -> None:
        os.environ['DISPLAY'] = self.display_num

    def start(self) -> None:
        xvfb_bin = find_executable(XVFB_CANDIDATES)
        if xvfb_bin is None:
            raise SessionStartError(
                'Xvfb is required for RDP sessions but was not found on PATH. '
                'Install it first: apt install xvfb (Debian/Ubuntu) or '
                'pacman -S xorg-server-xvfb (Arch).',
            )

        freerdp_bin = find_executable(FREERDP_CANDIDATES)
        if freerdp_bin is None:
            raise SessionStartError(
                'FreeRDP is required for RDP sessions but neither "xfreerdp" nor '
                '"xfreerdp3" was found on PATH. Install it first: '
                'apt install freerdp3-x11 (Debian/Ubuntu) or '
                'pacman -S freerdp (Arch).',
            )

        if self.probe.connect():
            raise SessionStartError(
                f'display {self.display_num} already has an X server running. '
                'Pass a free --display (for example --display :98) or stop the '
                'process using it.',
            )

        self._set_display_env()
        logger.info('starting_xvfb', protocol='rdp', display=self.display_num)
        self.xvfb_proc = subprocess.Popen(
            [xvfb_bin, self.display_num, '-screen', '0', f'{self.resolution}x24'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_until(
                self.probe.connect,
                XVFB_TIMEOUT,
                f'Xvfb on {self.display_num}',
                fail_check=self._xvfb_exited,
            )
        except SessionStartError:
            self.stop()
            raise
        logger.info('xvfb_ready', protocol='rdp', display=self.display_num)

        handle = tempfile.NamedTemporaryFile(
            prefix='remote-desktop-rdp-', suffix='.log', delete=False,
        )
        handle.close()
        self._log_path = Path(handle.name)

        logger.info('starting_xfreerdp', protocol='rdp', host=self.host,
                    binary=freerdp_bin)
        command = build_xfreerdp_command(
            freerdp_bin, self.host, self.user, self.password, self.resolution,
        )
        with self._log_path.open('a', encoding='utf-8') as log:
            self.rdp_proc = subprocess.Popen(
                command, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            )

        try:
            wait_until(
                self.probe.has_window,
                RDP_TIMEOUT,
                f'the RDP window for {self.host}',
                fail_check=self._freerdp_exited,
            )
        except SessionStartError:
            self.stop()
            raise

        self._screen_size = self.probe.screen_size()
        logger.info(
            'rdp_session_ready', protocol='rdp', host=self.host,
            resolution=f'{self._screen_size[0]}x{self._screen_size[1]}',
        )

    def _xvfb_exited(self) -> str | None:
        if self.xvfb_proc is None:
            return None
        code = self.xvfb_proc.poll()
        if code is None:
            return None
        return (
            f'Xvfb exited with code {code} while starting display '
            f'{self.display_num}'
        )

    def _freerdp_exited(self) -> str | None:
        if self.rdp_proc is None:
            return None
        code = self.rdp_proc.poll()
        if code is None:
            return None
        detail = _log_tail(self._log_path) if self._log_path else ''
        message = (
            f'FreeRDP exited with code {code} before the remote desktop '
            f'appeared. Check reachability of {self.host}, the credentials, '
            'and the server certificate.'
        )
        if detail:
            message = f'{message}\nFreeRDP said:\n{detail}'
        return message

    def _terminate(self, process: subprocess.Popen[bytes] | None, label: str) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning('process_kill', protocol='rdp', process=label)
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning('process_reap_failed', protocol='rdp', process=label)

    def stop(self) -> None:
        logger.info('stopping_processes', protocol='rdp')
        self._terminate(self.rdp_proc, 'xfreerdp')
        self._terminate(self.xvfb_proc, 'Xvfb')
        self.rdp_proc = None
        self.xvfb_proc = None
        self.probe.close()
        self._screen_size = None
        if self._log_path is not None:
            try:
                self._log_path.unlink()
            except OSError:
                pass
            self._log_path = None

    def take_screenshot(self, output_path: str) -> None:
        logger.info('screenshot', protocol='rdp', path=output_path)
        self._set_display_env()
        with mss(display=self.display_num) as sct:
            sct.shot(output=output_path)

    def _get_scale_factors(self) -> tuple[float, float]:
        """Calculate the scale factors between physical pixels and logical coordinates."""
        self._set_display_env()
        import pyautogui
        with mss(display=self.display_num) as sct:
            monitor = sct.monitors[1]
            phys_width = monitor['width']
            phys_height = monitor['height']

        log_width, log_height = pyautogui.size()

        scale_x = phys_width / log_width
        scale_y = phys_height / log_height
        return scale_x, scale_y

    def click(self, x: int, y: int, button: MouseButton = MouseButton.LEFT) -> None:
        self._set_display_env()
        scale_x, scale_y = self._get_scale_factors()
        lx, ly = round(x / scale_x), round(y / scale_y)

        logger.info(
            'click', protocol='rdp', x=x, y=y,
            logical_x=lx, logical_y=ly, button=button.value,
        )
        import pyautogui
        pyautogui.click(x=lx, y=ly, button=button.value)

    def move(self, x: int, y: int) -> None:
        self._set_display_env()
        scale_x, scale_y = self._get_scale_factors()
        lx, ly = round(x / scale_x), round(y / scale_y)

        logger.info(
            'move', protocol='rdp', x=x,
            y=y, logical_x=lx, logical_y=ly,
        )
        import pyautogui
        pyautogui.moveTo(lx, ly)

    def scroll(self, clicks: int) -> None:
        logger.info('scroll', protocol='rdp', clicks=clicks)
        self._set_display_env()
        import pyautogui
        pyautogui.scroll(clicks)

    def type_text(self, text: str) -> None:
        logger.info('type_text', protocol='rdp', text=text)
        self._set_display_env()
        import pyautogui
        pyautogui.write(text, interval=0.05)

    def key_event(self, key: Key) -> None:
        logger.info('key_event', protocol='rdp', key=key.value)
        self._set_display_env()
        import pyautogui
        pyautogui.press(key.value)

    def hotkey(self, *keys: str) -> None:
        logger.info('hotkey', protocol='rdp', keys=list(keys))
        self._set_display_env()
        import pyautogui
        pyautogui.hotkey(*keys)

    def get_screen_size(self) -> tuple[int, int]:
        """Return the size of the X display we actually render into.

        Reading the X server instead of the requested ``resolution`` string keeps
        the reported geometry truthful: the old implementation echoed whatever
        was asked for even when no session had been established.
        """
        if self._screen_size is not None:
            return self._screen_size
        return self.probe.screen_size()
