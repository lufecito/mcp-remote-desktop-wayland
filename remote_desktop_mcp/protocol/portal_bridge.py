"""Wayland input bridge backed by the xdg-desktop-portal RemoteDesktop API.

This module is executed as a standalone script by an interpreter that provides
PyGObject (usually the system ``python3``), because the MCP server runs inside an
isolated virtualenv where ``gi`` is not importable.

It speaks JSON lines over stdin/stdout::

    {"cmd": "init", "restore_token": "..."}        -> {"ok": true, ...}
    {"cmd": "move", "x": 100.0, "y": 200.0}        -> {"ok": true}
    {"cmd": "click", "x": 1.0, "y": 2.0, "button": "left"}
    {"cmd": "scroll", "clicks": -3}
    {"cmd": "type", "text": "hello"}
    {"cmd": "key", "key": "Return"}
    {"cmd": "hotkey", "keys": ["ctrl", "c"]}
    {"cmd": "screenshot", "path": "/tmp/x.png"}
    {"cmd": "size"}
    {"cmd": "close"}

Coordinates are in the compositor's global logical coordinate space.  The caller
converts screenshot pixels into that space before sending them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

PORTAL = 'org.freedesktop.portal.Desktop'
PORTAL_PATH = '/org/freedesktop/portal/desktop'
REQUEST_IFACE = 'org.freedesktop.portal.Request'
SESSION_IFACE = 'org.freedesktop.portal.Session'
REMOTE_DESKTOP = 'org.freedesktop.portal.RemoteDesktop'
SCREEN_CAST = 'org.freedesktop.portal.ScreenCast'
SCREENSHOT = 'org.freedesktop.portal.Screenshot'

# AvailableDeviceTypes bitmask: KEYBOARD | POINTER
DEVICES_KEYBOARD = 1
DEVICES_POINTER = 2
# ScreenCast source type: MONITOR
SOURCE_MONITOR = 1
# cursor_mode: EMBEDDED, so screenshots include the pointer like a real desktop
CURSOR_EMBEDDED = 2

BUTTON_CODES = {'left': 0x110, 'right': 0x111, 'middle': 0x112}

# One pyautogui wheel click ≈ 40 px of smooth axis motion.
SCROLL_PIXELS_PER_CLICK = 40

KEYSYMS = {
    'return': 0xff0d, 'enter': 0xff0d, 'tab': 0xff09, 'escape': 0xff1b,
    'esc': 0xff1b, 'backspace': 0xff08, 'delete': 0xffff, 'del': 0xffff,
    'space': 0x0020, 'home': 0xff50, 'end': 0xff57, 'insert': 0xff63,
    'pageup': 0xff55, 'pagedown': 0xff56,
    'up': 0xff52, 'down': 0xff54, 'left': 0xff51, 'right': 0xff53,
    'ctrl': 0xffe3, 'control': 0xffe3, 'shift': 0xffe1, 'alt': 0xffe9,
    'option': 0xffe9, 'super': 0xffeb, 'meta': 0xffeb, 'win': 0xffeb,
    'cmd': 0xffeb, 'capslock': 0xffe5, 'numlock': 0xff7f,
    'scrolllock': 0xff14, 'menu': 0xff67, 'print': 0xff61,
    'printscreen': 0xff61, 'volumeup': 0x1008ff13,
    'volumedown': 0x1008ff11, 'volumemute': 0x1008ff12,
}
for i in range(1, 13):
    KEYSYMS[f'f{i}'] = 0xffbd + i


def keysym_for(text: str) -> int:
    """Translate a character or key name into an X11 keysym."""
    lowered = text.lower()
    if lowered in KEYSYMS:
        return KEYSYMS[lowered]
    if len(text) == 1:
        code = ord(text)
        if 0x20 <= code <= 0xff:
            return code
        return 0x01000000 | code
    raise ValueError(f'unknown key: {text!r}')


def _load_gi():
    import gi
    gi.require_version('Gio', '2.0')
    gi.require_version('GLib', '2.0')
    from gi.repository import Gio, GLib
    return Gio, GLib


def locate_in_streams(
    streams: list[tuple[int, dict]], x: float, y: float,
) -> tuple[int, float, float]:
    """Map a global logical point onto the closest stream, clamped.

    Screenshot coordinates reach the far edge of the virtual desktop
    (normalized 1000 maps to ``width``), so a point can land just outside
    every stream rectangle.  Clamping onto the nearest stream keeps the
    compositor from rejecting the event with ``Invalid position``.
    """
    best: tuple[float, int, float, float] | None = None
    for node, props in streams:
        px, py = props.get('position', (0, 0))
        width, height = props.get('size', (0, 0))
        if px <= x < px + width and py <= y < py + height:
            return node, x - px, y - py
        clamped_x = min(max(x, px), px + width - 1)
        clamped_y = min(max(y, py), py + height - 1)
        distance = (x - clamped_x) ** 2 + (y - clamped_y) ** 2
        if best is None or distance < best[0]:
            best = (distance, node, clamped_x - px, clamped_y - py)
    if best is None:
        raise RuntimeError('no screen cast streams are available')
    return best[1], best[2], best[3]


class PortalBridge:
    def __init__(self) -> None:
        self.Gio, self.GLib = _load_gi()
        self.bus = self.Gio.bus_get_sync(self.Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace('.', '_')
        self.counter = 0
        self.session: str | None = None
        self.streams: list[tuple[int, dict]] = []
        self.devices = 0

    # -- plumbing ---------------------------------------------------------
    def _token(self, prefix: str) -> str:
        self.counter += 1
        return f'{prefix}{self.counter}'

    def _call(self, iface: str, method: str, signature: str, values: tuple):
        return self.bus.call_sync(
            PORTAL, PORTAL_PATH, iface, method,
            self.GLib.Variant(signature, values),
            None, self.Gio.DBusCallFlags.NONE, -1, None,
        )

    def _request(
        self, iface: str, method: str, signature: str, values: tuple,
        options: dict | None = None, timeout: int = 600,
    ) -> tuple[int, dict]:
        token = self._token('req')
        opts = dict(options or {})
        opts['handle_token'] = self.GLib.Variant('s', token)
        request_path = f'{PORTAL_PATH}/request/{self.sender}/{token}'

        loop = self.GLib.MainLoop()
        box: dict = {}

        def on_signal(_conn, _sender, path, _iface, signal, args):
            if path == request_path and signal == 'Response':
                box['response'], box['results'] = args[0], args[1]
                loop.quit()

        subscription = self.bus.signal_subscribe(
            PORTAL, REQUEST_IFACE, 'Response', request_path, None,
            self.Gio.DBusSignalFlags.NONE, on_signal,
        )
        try:
            self._call(iface, method, f'({signature}a{{sv}})', tuple(values) + (opts,))
            timer = self.GLib.timeout_add_seconds(timeout, loop.quit)
            loop.run()
            self.GLib.source_remove(timer)
        finally:
            self.bus.signal_unsubscribe(subscription)
        if 'response' not in box:
            raise RuntimeError(f'{method}: timed out waiting for a portal response')
        return box['response'], box.get('results', {})

    # -- session ----------------------------------------------------------
    def init(self, restore_token: str = '', persist_mode: int = 2) -> dict:
        session_token = self._token('ses')
        response, results = self._request(
            REMOTE_DESKTOP, 'CreateSession', '', (),
            {'session_handle_token': self.GLib.Variant('s', session_token)},
        )
        if response != 0:
            raise RuntimeError(f'CreateSession denied (response={response})')
        self.session = results['session_handle']

        self._request(SCREEN_CAST, 'SelectSources', 'o', (self.session,), {
            'types': self.GLib.Variant('u', SOURCE_MONITOR),
            'multiple': self.GLib.Variant('b', True),
            'cursor_mode': self.GLib.Variant('u', CURSOR_EMBEDDED),
        })

        device_opts = {
            'types': self.GLib.Variant('u', DEVICES_KEYBOARD | DEVICES_POINTER),
            'persist_mode': self.GLib.Variant('u', persist_mode),
        }
        if restore_token:
            device_opts['restore_token'] = self.GLib.Variant('s', restore_token)
        self._request(REMOTE_DESKTOP, 'SelectDevices', 'o', (self.session,), device_opts)

        response, results = self._request(
            REMOTE_DESKTOP, 'Start', 'os', (self.session, ''),
        )
        if response != 0:
            raise RuntimeError(f'Start denied by the user (response={response})')

        self.devices = results.get('devices', 0)
        self.streams = [
            (node, props) for node, props in (results.get('streams') or [])
        ]
        if not self.streams:
            raise RuntimeError('no screen cast streams were granted')
        return {
            'ok': True,
            'devices': self.devices,
            'restore_token': results.get('restore_token', ''),
            'streams': [
                {
                    'node': node,
                    'position': list(props.get('position', (0, 0))),
                    'size': list(props.get('size', (0, 0))),
                    'mapping_id': props.get('mapping_id', ''),
                }
                for node, props in self.streams
            ],
        }

    def close(self) -> dict:
        if self.session:
            try:
                self._call(SESSION_IFACE, 'Close', '(o)', (self.session,))
            except Exception:  # noqa: BLE001 - closing is best effort
                pass
            self.session = None
        return {'ok': True}

    # -- input ------------------------------------------------------------
    def _require_session(self) -> str:
        if not self.session:
            raise RuntimeError('portal session is not initialized')
        return self.session

    def _locate(self, x: float, y: float) -> tuple[int, float, float]:
        return locate_in_streams(self.streams, x, y)

    def move(self, x: float, y: float) -> dict:
        node, lx, ly = self._locate(x, y)
        self._call(
            REMOTE_DESKTOP, 'NotifyPointerMotionAbsolute', '(oa{sv}udd)',
            (self._require_session(), {}, node, lx, ly),
        )
        return {'ok': True, 'node': node, 'x': lx, 'y': ly}

    def _button(self, code: int, state: int) -> None:
        self._call(
            REMOTE_DESKTOP, 'NotifyPointerButton', '(oa{sv}iu)',
            (self._require_session(), {}, code, state),
        )

    def click(self, x: float, y: float, button: str = 'left') -> dict:
        code = BUTTON_CODES.get(button, BUTTON_CODES['left'])
        self.move(x, y)
        time.sleep(0.05)
        self._button(code, 1)
        time.sleep(0.05)
        self._button(code, 0)
        return {'ok': True}

    def scroll(self, clicks: int) -> dict:
        # Smooth axis events use pointer-motion units. 40 px per wheel click
        # matches the ~1 line per notch pyautogui produces on X11.
        dy = int(clicks) * SCROLL_PIXELS_PER_CLICK
        self._call(
            REMOTE_DESKTOP, 'NotifyPointerAxis', '(oa{sv}dd)',
            (self._require_session(), {'finish': self.GLib.Variant('b', True)},
             0.0, float(dy)),
        )
        return {'ok': True}

    def _keysym(self, keysym: int, state: int) -> None:
        self._call(
            REMOTE_DESKTOP, 'NotifyKeyboardKeysym', '(oa{sv}iu)',
            (self._require_session(), {}, keysym, state),
        )

    def tap(self, keysym: int) -> None:
        self._keysym(keysym, 1)
        time.sleep(0.01)
        self._keysym(keysym, 0)

    def type_text(self, text: str) -> dict:
        for char in text:
            self.tap(keysym_for(char))
            time.sleep(0.005)
        return {'ok': True}

    def key(self, name: str) -> dict:
        self.tap(keysym_for(name))
        return {'ok': True}

    def hotkey(self, keys: list[str]) -> dict:
        keysyms = [keysym_for(key) for key in keys]
        for keysym in keysyms[:-1]:
            self._keysym(keysym, 1)
            time.sleep(0.02)
        self.tap(keysyms[-1])
        for keysym in reversed(keysyms[:-1]):
            time.sleep(0.02)
            self._keysym(keysym, 0)
        return {'ok': True}

    # -- capture ----------------------------------------------------------
    def screenshot(self, path: str) -> dict:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)

        spectacle = shutil.which('spectacle')
        if spectacle:
            completed = subprocess.run(
                [spectacle, '-b', '-n', '-o', path],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if completed.returncode == 0 and os.path.exists(path):
                return {'ok': True, 'backend': 'spectacle'}

        grim = shutil.which('grim')
        if grim:
            completed = subprocess.run(
                [grim, path], capture_output=True, text=True, timeout=60,
                check=False,
            )
            if completed.returncode == 0 and os.path.exists(path):
                return {'ok': True, 'backend': 'grim'}

        response, results = self._request(
            SCREENSHOT, 'Screenshot', 's', ('',),
            {'interactive': self.GLib.Variant('b', False)},
        )
        if response != 0 or 'uri' not in results:
            raise RuntimeError(f'Screenshot portal denied (response={response})')
        source = self.GLib.filename_from_uri(results['uri'])[0]
        shutil.move(source, path)
        return {'ok': True, 'backend': 'portal'}

    def size(self) -> dict:
        with tempfile.TemporaryDirectory(prefix='remote-desktop-mcp-') as tmp:
            probe = os.path.join(tmp, 'probe.png')
            result = self.screenshot(probe)
            width, height = read_png_size(probe)
        return {'ok': True, 'width': width, 'height': height, **result}


def read_png_size(path: str) -> tuple[int, int]:
    with open(path, 'rb') as handle:
        header = handle.read(24)
    if header[:8] != b'\x89PNG\r\n\x1a\n' or header[12:16] != b'IHDR':
        raise RuntimeError(f'not a PNG file: {path}')
    return (
        int.from_bytes(header[16:20], 'big'),
        int.from_bytes(header[20:24], 'big'),
    )


COMMANDS = {
    'init', 'move', 'click', 'scroll', 'type', 'key', 'hotkey',
    'screenshot', 'size', 'close',
}


def handle(bridge: PortalBridge, message: dict) -> dict:
    command = message.get('cmd')
    if command == 'init':
        return bridge.init(message.get('restore_token', ''),
                           message.get('persist_mode', 2))
    if command == 'move':
        return bridge.move(float(message['x']), float(message['y']))
    if command == 'click':
        return bridge.click(float(message['x']), float(message['y']),
                            message.get('button', 'left'))
    if command == 'scroll':
        return bridge.scroll(int(message['clicks']))
    if command == 'type':
        return bridge.type_text(message['text'])
    if command == 'key':
        return bridge.key(message['key'])
    if command == 'hotkey':
        return bridge.hotkey(list(message['keys']))
    if command == 'screenshot':
        return bridge.screenshot(message['path'])
    if command == 'size':
        return bridge.size()
    if command == 'close':
        return bridge.close()
    raise ValueError(f'unknown command: {command!r}')


def main() -> int:
    bridge = PortalBridge()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as error:
            reply = {'ok': False, 'error': f'invalid JSON: {error}'}
        else:
            try:
                reply = handle(bridge, message)
            except Exception as error:  # noqa: BLE001 - reported to the parent
                reply = {'ok': False, 'error': f'{type(error).__name__}: {error}'}
            if message.get('cmd') == 'close':
                print(json.dumps(reply), flush=True)
                return 0
        print(json.dumps(reply), flush=True)
    bridge.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
