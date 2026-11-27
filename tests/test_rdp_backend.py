"""Unit tests for the RDP session bootstrap (no X server or host required)."""

import subprocess

import pytest

from remote_desktop_mcp.protocol import rdp


class TestCommand:
    def test_has_no_kbd_flag(self):
        # FreeRDP 3 rejects /kbd:0x00000409 with "Command line parsing failed".
        command = rdp.build_xfreerdp_command(
            'xfreerdp3', '10.0.0.5', 'ubuntu', 'secret', '1280x720',
        )
        assert not [part for part in command if part.startswith('/kbd')]

    def test_carries_connection_settings(self):
        command = rdp.build_xfreerdp_command(
            '/usr/bin/xfreerdp3', '10.0.0.5', 'ubuntu', 'secret', '1920x1080',
        )
        assert command[0] == '/usr/bin/xfreerdp3'
        for expected in ('/v:10.0.0.5', '/u:ubuntu', '/p:secret', '/size:1920x1080'):
            assert expected in command

    def test_mentions_the_binary_that_was_found(self):
        command = rdp.build_xfreerdp_command(
            'xfreerdp', 'h', 'u', 'p', '800x600',
        )
        assert command[0] == 'xfreerdp'


class TestExecutableDiscovery:
    @pytest.mark.parametrize(
        ('available', 'expected'),
        [
            ({'xfreerdp3': '/usr/bin/xfreerdp3'}, '/usr/bin/xfreerdp3'),
            (
                {'xfreerdp': '/usr/bin/xfreerdp', 'xfreerdp3': '/usr/bin/xfreerdp3'},
                '/usr/bin/xfreerdp',
            ),
            ({}, None),
        ],
    )
    def test_prefers_plain_xfreerdp(self, monkeypatch, available, expected):
        monkeypatch.setattr(rdp.shutil, 'which', lambda name: available.get(name))
        assert rdp.find_executable(rdp.FREERDP_CANDIDATES) == expected

    def test_reports_missing_xvfb_with_install_hint(self, monkeypatch):
        monkeypatch.setattr(rdp.shutil, 'which', lambda name: None)
        session = rdp.RDPSession('host', 'user', 'pass')
        with pytest.raises(rdp.SessionStartError) as error:
            session.start()
        assert 'Xvfb' in str(error.value)
        assert 'install' in str(error.value).lower()

    def test_reports_missing_freerdp_with_install_hint(self, monkeypatch):
        monkeypatch.setattr(
            rdp.shutil, 'which',
            lambda name: '/usr/bin/Xvfb' if name == 'Xvfb' else None,
        )
        session = rdp.RDPSession('host', 'user', 'pass')
        with pytest.raises(rdp.SessionStartError) as error:
            session.start()
        message = str(error.value)
        assert 'xfreerdp3' in message
        assert 'install' in message.lower()

    def test_refuses_a_display_that_already_has_an_x_server(self, monkeypatch):
        monkeypatch.setattr(rdp.shutil, 'which', lambda name: f'/usr/bin/{name}')
        session = rdp.RDPSession('host', 'user', 'pass', display_num=':99')
        monkeypatch.setattr(session.probe, 'connect', lambda: True)
        with pytest.raises(rdp.SessionStartError) as error:
            session.start()
        assert ':99' in str(error.value)
        assert '--display' in str(error.value)


class TestWaitUntil:
    def test_returns_as_soon_as_probe_succeeds(self):
        calls = {'n': 0}

        def probe():
            calls['n'] += 1
            return calls['n'] >= 3

        rdp.wait_until(probe, 5.0, 'thing', interval=0.001)
        assert calls['n'] == 3

    def test_times_out_with_the_description(self):
        with pytest.raises(rdp.SessionStartError) as error:
            rdp.wait_until(lambda: False, 0.05, 'the RDP window', interval=0.01)
        assert 'the RDP window' in str(error.value)

    def test_surfaces_a_fatal_condition_before_the_timeout(self):
        with pytest.raises(rdp.SessionStartError) as error:
            rdp.wait_until(
                lambda: False, 30.0, 'the RDP window',
                interval=0.01, fail_check=lambda: 'process died',
            )
        assert 'process died' in str(error.value)


class TestFreeRdpExitReporting:
    def test_message_includes_return_code_and_log_tail(self, tmp_path, monkeypatch):
        log = tmp_path / 'rdp.log'
        log.write_text('Authentication failure, check your credentials')
        session = rdp.RDPSession('host', 'user', 'pass')
        session._log_path = log
        session.rdp_proc = subprocess.Popen(['true'])
        session.rdp_proc.wait()
        message = session._freerdp_exited()
        assert message is not None
        assert 'exited with code 0' in message
        assert 'Authentication failure' in message

    def test_returns_none_while_the_process_is_alive(self):
        session = rdp.RDPSession('host', 'user', 'pass')
        session.rdp_proc = subprocess.Popen(['sleep', '5'])
        try:
            assert session._freerdp_exited() is None
        finally:
            session.rdp_proc.kill()
            session.rdp_proc.wait()

    def test_screen_size_is_not_the_requested_string(self):
        session = rdp.RDPSession('host', 'user', 'pass', resolution='1280x720')

        def explode():
            raise rdp.SessionStartError('X server is not responding')

        session.probe.screen_size = explode
        with pytest.raises(rdp.SessionStartError):
            session.get_screen_size()

    def test_screen_size_prefers_the_measured_value(self):
        session = rdp.RDPSession('host', 'user', 'pass', resolution='1280x720')
        session._screen_size = (1600, 900)
        assert session.get_screen_size() == (1600, 900)
