import os

import structlog
from mss import mss

from .base import DesktopSession
from .base import Key
from .base import MouseButton
from .portal import PortalClient
from .portal import PortalError

logger = structlog.get_logger()

BACKEND_ENV = 'REMOTE_DESKTOP_BACKEND'


def _backend_choice() -> str:
    """Resolve the requested input backend: ``auto``, ``wayland`` or ``x11``."""
    choice = os.environ.get(BACKEND_ENV, 'auto').strip().lower()
    if choice in {'x11', 'mss', 'xorg'}:
        return 'x11'
    if choice in {'wayland', 'portal', 'wayland-portal'}:
        return 'wayland'
    if choice in {'auto', ''}:
        if os.environ.get('WAYLAND_DISPLAY'):
            return 'wayland'
        if os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland':
            return 'wayland'
        return 'x11'
    logger.warning('unknown_backend', requested=choice, fallback='auto')
    return 'wayland' if os.environ.get('WAYLAND_DISPLAY') else 'x11'


class LocalSession(DesktopSession):
    protocol = 'local'

    display_num: str | None

    def __init__(self, display_num: str | None = None) -> None:
        self.display_num = display_num
        self._portal: PortalClient | None = None
        self._portal_failed = False

    def _portal_session(self) -> PortalClient | None:
        """Return the Wayland portal client, or ``None`` when it is unavailable.

        The X11 implementation stays available as a fallback: if the portal
        negotiation fails (for example the user denies the request), the
        session keeps working through mss/pyautogui.
        """
        if _backend_choice() != 'wayland':
            return None
        if self._portal is not None and self._portal.running:
            return self._portal
        if self._portal_failed:
            return None

        client = PortalClient()
        try:
            client.start()
        except (PortalError, OSError, RuntimeError) as error:
            logger.warning('wayland_portal_unavailable', error=str(error))
            self._portal_failed = True
            return None

        self._portal = client
        return client

    def _set_display_env(self) -> None:
        if self.display_num:
            os.environ['DISPLAY'] = self.display_num
        elif 'DISPLAY' not in os.environ:
            os.environ['DISPLAY'] = ':0'

    def start(self) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info(
                'local_session_ready', protocol='local', backend='wayland-portal',
                streams=portal.stream_count,
            )
            return
        logger.info('local_session_ready', protocol='local', backend='x11')

    def stop(self) -> None:
        if self._portal is not None:
            self._portal.close()
            self._portal = None

    def take_screenshot(self, output_path: str) -> None:
        portal = self._portal_session()
        if portal is not None:
            portal.take_screenshot(output_path)
            return
        logger.info('screenshot', protocol='local', path=output_path)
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
        portal = self._portal_session()
        if portal is not None:
            logger.info(
                'click', protocol='local', backend='wayland-portal',
                x=x, y=y, button=button.value,
            )
            portal.click(x, y, button.value)
            return

        scale_x, scale_y = self._get_scale_factors()
        lx, ly = round(x / scale_x), round(y / scale_y)

        logger.info(
            'click', protocol='local', x=x, y=y,
            logical_x=lx, logical_y=ly, button=button.value,
        )
        import pyautogui
        pyautogui.click(x=lx, y=ly, button=button.value)

    def move(self, x: int, y: int) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info(
                'move', protocol='local', backend='wayland-portal', x=x, y=y,
            )
            portal.move(x, y)
            return

        scale_x, scale_y = self._get_scale_factors()
        lx, ly = round(x / scale_x), round(y / scale_y)

        logger.info(
            'move', protocol='local', x=x,
            y=y, logical_x=lx, logical_y=ly,
        )
        import pyautogui
        pyautogui.moveTo(lx, ly)

    def scroll(self, clicks: int) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info('scroll', protocol='local', backend='wayland-portal', clicks=clicks)
            portal.scroll(clicks)
            return

        logger.info('scroll', protocol='local', clicks=clicks)
        self._set_display_env()
        import pyautogui
        pyautogui.scroll(clicks)

    def type_text(self, text: str) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info('type_text', protocol='local', backend='wayland-portal', text=text)
            portal.type_text(text)
            return

        logger.info('type_text', protocol='local', text=text)
        self._set_display_env()
        import pyautogui
        pyautogui.write(text)

    def key_event(self, key: Key) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info('key_event', protocol='local', backend='wayland-portal', key=key.value)
            portal.key_event(key.value)
            return

        logger.info('key_event', protocol='local', key=key.value)
        self._set_display_env()
        import pyautogui
        pyautogui.press(key.value)

    def hotkey(self, *keys: str) -> None:
        portal = self._portal_session()
        if portal is not None:
            logger.info(
                'hotkey', protocol='local', backend='wayland-portal', keys=list(keys),
            )
            portal.hotkey(list(keys))
            return

        logger.info('hotkey', protocol='local', keys=list(keys))
        self._set_display_env()
        import pyautogui
        pyautogui.hotkey(*keys)

    def get_screen_size(self) -> tuple[int, int]:
        portal = self._portal_session()
        if portal is not None:
            return portal.screen_size()
        with mss(display=self.display_num) as sct:
            monitor = sct.monitors[1]
            return monitor['width'], monitor['height']
