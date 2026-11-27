"""Unit tests for the Wayland portal backend (no desktop session required)."""

import struct
import zlib

import pytest

from remote_desktop_mcp.protocol import local
from remote_desktop_mcp.protocol import portal_bridge
from remote_desktop_mcp.protocol.portal import PortalClient
from remote_desktop_mcp.protocol.portal import _read_png_size


class TestKeysyms:
    @pytest.mark.parametrize(
        ('name', 'expected'),
        [
            ('a', 0x61),
            ('Z', 0x5a),
            ('1', 0x31),
            (' ', 0x20),
            ('enter', 0xff0d),
            ('Return', 0xff0d),
            ('esc', 0xff1b),
            ('tab', 0xff09),
            ('backspace', 0xff08),
            ('delete', 0xffff),
            ('pageup', 0xff55),
            ('ctrl', 0xffe3),
            ('cmd', 0xffeb),
            ('f1', 0xffbe),
            ('f12', 0xffc9),
            ('volumemute', 0x1008ff12),
        ],
    )
    def test_named_and_printable_keys(self, name, expected):
        assert portal_bridge.keysym_for(name) == expected

    def test_latin1_keysyms_are_not_unicode_escaped(self):
        # 'ñ' lives in the Latin-1 keysym range, so it keeps the legacy value.
        assert portal_bridge.keysym_for('ñ') == 0x00f1

    def test_non_latin1_uses_unicode_keysym(self):
        assert portal_bridge.keysym_for('€') == 0x010020ac

    def test_unknown_key_raises(self):
        with pytest.raises(ValueError):
            portal_bridge.keysym_for('not-a-key')


def _png(width: int, height: int) -> bytes:
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)
    chunk = (
        struct.pack('>I', len(ihdr)) + b'IHDR' + ihdr
        + struct.pack('>I', zlib.crc32(b'IHDR' + ihdr) & 0xFFFFFFFF)
    )
    return b'\x89PNG\r\n\x1a\n' + chunk


class TestPngSize:
    def test_reads_dimensions(self, tmp_path):
        path = tmp_path / 'shot.png'
        path.write_bytes(_png(6912, 2160))
        assert _read_png_size(str(path)) == (6912, 2160)

    def test_rejects_non_png(self, tmp_path):
        path = tmp_path / 'shot.png'
        path.write_bytes(b'not a png at all, really not')
        with pytest.raises(Exception):
            _read_png_size(str(path))


class TestStreamSelection:
    STREAMS = [
        (1, {'position': (0, 0), 'size': (1920, 1080)}),
        (2, {'position': (1920, 0), 'size': (1536, 864)}),
    ]

    def test_point_inside_first_stream(self):
        assert portal_bridge.locate_in_streams(self.STREAMS, 500, 500) == (1, 500, 500)

    def test_point_inside_second_stream_is_offset(self):
        assert portal_bridge.locate_in_streams(
            self.STREAMS, 2000, 100,
        ) == (2, 80, 100)

    def test_far_corner_is_clamped_to_a_valid_stream(self):
        # get_screen_size() maps normalized 1000 to the full width/height, so
        # the bottom-right corner sits outside every stream rectangle.
        node, x, y = portal_bridge.locate_in_streams(self.STREAMS, 3456, 1080)
        assert (node, x, y) == (2, 1535, 863)

    def test_no_streams_raises(self):
        with pytest.raises(RuntimeError):
            portal_bridge.locate_in_streams([], 10, 10)


class TestCoordinateMapping:
    def _client(self, streams, image_size):
        client = PortalClient()
        client._streams = streams
        client._image_size = image_size
        client._recompute_bounds()
        return client

    def test_maps_pixels_to_logical_space(self):
        client = self._client(
            [
                {'node': 1, 'position': [0, 0], 'size': [1920, 1080]},
                {'node': 2, 'position': [1920, 0], 'size': [1536, 864]},
            ],
            (6912, 2160),
        )
        # bounds are 3456x1080 logical for a 6912x2160 screenshot: scale 2
        assert client._bounds == (0.0, 0.0, 3456.0, 1080.0)
        assert client._to_logical(0, 0) == (0.0, 0.0)
        assert client._to_logical(3456, 1080) == (1728.0, 540.0)
        assert client._to_logical(6912, 2160) == (3456.0, 1080.0)

    def test_zero_sized_stream_does_not_divide_by_zero(self):
        client = self._client([], (100, 100))
        assert client._to_logical(10, 20) == (10, 20)


class TestBackendChoice:
    @pytest.mark.parametrize(
        ('env', 'expected'),
        [
            ({'REMOTE_DESKTOP_BACKEND': 'x11'}, 'x11'),
            ({'REMOTE_DESKTOP_BACKEND': 'wayland'}, 'wayland'),
            ({'REMOTE_DESKTOP_BACKEND': 'portal'}, 'wayland'),
            ({'REMOTE_DESKTOP_BACKEND': 'auto', 'WAYLAND_DISPLAY': 'wayland-1'}, 'wayland'),
            ({'REMOTE_DESKTOP_BACKEND': 'auto', 'XDG_SESSION_TYPE': 'wayland'}, 'wayland'),
            ({'REMOTE_DESKTOP_BACKEND': 'auto', 'XDG_SESSION_TYPE': 'x11'}, 'x11'),
            ({'REMOTE_DESKTOP_BACKEND': 'auto'}, 'x11'),
        ],
    )
    def test_resolution(self, monkeypatch, env, expected):
        for key in ('REMOTE_DESKTOP_BACKEND', 'WAYLAND_DISPLAY', 'XDG_SESSION_TYPE'):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        assert local._backend_choice() == expected

    def test_explicit_x11_wins_over_wayland_session(self, monkeypatch):
        monkeypatch.setenv('REMOTE_DESKTOP_BACKEND', 'x11')
        monkeypatch.setenv('WAYLAND_DISPLAY', 'wayland-1')
        monkeypatch.setenv('XDG_SESSION_TYPE', 'wayland')
        assert local._backend_choice() == 'x11'
