"""Client for the Wayland portal bridge.

The bridge (:mod:`remote_desktop_mcp.protocol.portal_bridge`) needs PyGObject,
which is normally unavailable inside the MCP server's virtualenv.  This client
locates an interpreter that can import ``gi``, starts the bridge as a child
process and proxies commands to it over JSON lines.

Coordinates crossing this boundary are screenshot pixels, matching the
behaviour of the X11 backend: callers pass the pixel position they saw in a
captured image and the client converts it into the compositor's logical space.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from pathlib import Path

import structlog

logger = structlog.get_logger()

BRIDGE_PATH = Path(__file__).with_name('portal_bridge.py')

CANDIDATE_INTERPRETERS = ('/usr/bin/python3', 'python3')

START_TIMEOUT = 660.0
COMMAND_TIMEOUT = 120.0


class PortalError(RuntimeError):
    """Raised when the portal bridge cannot be used."""


def _gi_python() -> str | None:
    """Return an interpreter that can import PyGObject, if there is one."""
    seen: set[str] = set()
    for candidate in (sys.executable, *CANDIDATE_INTERPRETERS):
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            probe = subprocess.run(
                [candidate, '-c', 'import gi; gi.require_version("Gio", "2.0"); '
                                   'from gi.repository import Gio, GLib'],
                capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return candidate
    return None


def restore_token_path() -> Path:
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(base) / 'remote-desktop-mcp' / 'portal-restore-token'


def _read_png_size(path: str) -> tuple[int, int]:
    with open(path, 'rb') as handle:
        header = handle.read(24)
    if header[:8] != b'\x89PNG\r\n\x1a\n' or header[12:16] != b'IHDR':
        raise PortalError(f'not a PNG file: {path}')
    return (
        int.from_bytes(header[16:20], 'big'),
        int.from_bytes(header[20:24], 'big'),
    )


class PortalClient:
    """Owns one RemoteDesktop portal session for the life of the MCP server."""

    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._streams: list[dict] = []
        self._bounds: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._image_size: tuple[int, int] | None = None
        self.devices = 0

    # -- lifecycle --------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def stream_count(self) -> int:
        return len(self._streams)

    def start(self) -> None:
        if self.running:
            return

        interpreter = _gi_python()
        if interpreter is None:
            raise PortalError(
                'no Python interpreter with PyGObject (gi) was found; '
                'install python-gobject to use the Wayland backend',
            )

        self._process = subprocess.Popen(
            [interpreter, '-u', str(BRIDGE_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        token = ''
        token_file = restore_token_path()
        if token_file.exists():
            token = token_file.read_text(encoding='utf-8').strip()

        try:
            result = self._rpc(
                {'cmd': 'init', 'restore_token': token}, timeout=START_TIMEOUT,
            )
        except Exception:
            self.close()
            raise

        self._streams = result.get('streams') or []
        self.devices = result.get('devices', 0)
        self._recompute_bounds()

        new_token = result.get('restore_token') or ''
        if new_token:
            try:
                token_file.parent.mkdir(parents=True, exist_ok=True)
                token_file.write_text(new_token, encoding='utf-8')
            except OSError as error:  # noqa: BLE001 - token caching is optional
                logger.warning('portal_restore_token_save_failed', error=str(error))

        logger.info(
            'portal_session_started',
            devices=self.devices,
            streams=len(self._streams),
            restored=bool(token),
        )

    def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.poll() is None and process.stdin:
                process.stdin.write(json.dumps({'cmd': 'close'}) + '\n')
                process.stdin.flush()
                process.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):
            process.kill()
        finally:
            for stream in (process.stdin, process.stdout):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

    # -- plumbing ---------------------------------------------------------
    def _rpc(self, message: dict, timeout: float = COMMAND_TIMEOUT) -> dict:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise PortalError('portal bridge is not running')
        if process.poll() is not None:
            raise PortalError(f'portal bridge exited with {process.returncode}')

        try:
            process.stdin.write(json.dumps(message) + '\n')
            process.stdin.flush()
        except OSError as error:
            raise PortalError(f'portal bridge is not writable: {error}') from error

        ready, _, _ = select.select([process.stdout], [], [], timeout)
        if not ready:
            raise PortalError(f'portal bridge timed out on {message["cmd"]!r}')

        line = process.stdout.readline()
        if not line:
            raise PortalError(
                f'portal bridge closed unexpectedly during {message["cmd"]!r}',
            )
        try:
            reply = json.loads(line)
        except json.JSONDecodeError as error:
            raise PortalError(f'portal bridge sent invalid JSON: {line[:200]}') from error
        if not reply.get('ok'):
            raise PortalError(reply.get('error') or 'portal bridge reported a failure')
        return reply

    def _recompute_bounds(self) -> None:
        if not self._streams:
            self._bounds = (0.0, 0.0, 0.0, 0.0)
            return
        min_x = min(stream['position'][0] for stream in self._streams)
        min_y = min(stream['position'][1] for stream in self._streams)
        max_x = max(
            stream['position'][0] + stream['size'][0] for stream in self._streams
        )
        max_y = max(
            stream['position'][1] + stream['size'][1] for stream in self._streams
        )
        self._bounds = (float(min_x), float(min_y), float(max_x - min_x), float(max_y - min_y))

    # -- geometry ---------------------------------------------------------
    def _remember_image_size(self, path: str) -> None:
        try:
            self._image_size = _read_png_size(path)
        except (OSError, PortalError) as error:
            logger.warning('portal_image_size_unavailable', error=str(error))

    def _ensure_image_size(self) -> tuple[int, int]:
        if self._image_size is None:
            result = self._rpc({'cmd': 'size'}, timeout=COMMAND_TIMEOUT)
            self._image_size = (int(result['width']), int(result['height']))
        return self._image_size

    def _to_logical(self, x: float, y: float) -> tuple[float, float]:
        """Convert screenshot pixels into compositor logical coordinates."""
        image_width, image_height = self._ensure_image_size()
        min_x, min_y, bounds_width, bounds_height = self._bounds
        if image_width <= 0 or image_height <= 0:
            return x, y
        scale_x = bounds_width / image_width if bounds_width else 1.0
        scale_y = bounds_height / image_height if bounds_height else 1.0
        return min_x + x * scale_x, min_y + y * scale_y

    # -- commands ---------------------------------------------------------
    def take_screenshot(self, output_path: str) -> None:
        result = self._rpc(
            {'cmd': 'screenshot', 'path': str(Path(output_path).absolute())},
            timeout=COMMAND_TIMEOUT,
        )
        logger.info('screenshot', protocol='local-wayland', backend=result.get('backend'))
        self._remember_image_size(output_path)

    def screen_size(self) -> tuple[int, int]:
        return self._ensure_image_size()

    def move(self, x: float, y: float) -> None:
        logical_x, logical_y = self._to_logical(x, y)
        self._rpc({'cmd': 'move', 'x': logical_x, 'y': logical_y})

    def click(self, x: float, y: float, button: str = 'left') -> None:
        logical_x, logical_y = self._to_logical(x, y)
        self._rpc({'cmd': 'click', 'x': logical_x, 'y': logical_y, 'button': button})

    def scroll(self, clicks: int) -> None:
        self._rpc({'cmd': 'scroll', 'clicks': int(clicks)})

    def type_text(self, text: str) -> None:
        self._rpc({'cmd': 'type', 'text': text})

    def key_event(self, key: str) -> None:
        self._rpc({'cmd': 'key', 'key': key})

    def hotkey(self, keys: list[str]) -> None:
        self._rpc({'cmd': 'hotkey', 'keys': list(keys)})
