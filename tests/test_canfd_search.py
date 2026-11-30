"""Finding a 1494X CAN FD relay: the S32K scan, the flash search, and the batch
listener letting go of the adapter. Data is from the Applics traces and the
failures of 2026-11-30."""
from __future__ import annotations

import os
import time
import types

import pytest

from mrs_protocol import console_flasher as cf
from mrs_protocol import protocol as P

CHIP = bytes.fromhex('BB504178')
NO_DEVICE = ('INFO - Scanning CAN Interface\n'
             'ERROR - No devices found. Please make sure a module is connected.')
IN_USE = ('ERROR - Hardware in use.\nERROR - Scan: HardwareInUse\n'
          'ERROR - No devices found.')


def _memory(name: bytes, version: bytes) -> bytes:
    mem = bytearray(0x200)
    for addr, size, data in (
        (0x1B, 4, bytes.fromhex('14000847')), (0x35, 30, b'1.158.300.00'),
        (0x53, 40, b'MCCR CANWU S40 KL15'), (0x7B, 2, b'D'),
        (0xE0, 20, version), (0xF4, 32, name),
    ):
        mem[addr:addr + size] = data.ljust(size)
    return bytes(mem)


class _Relay:
    """Answers only what the real relay answered in the trace."""

    def __init__(self, mem, fd=False, deaf=0):
        self.mem, self.fd, self.deaf, self.sent = mem, fd, deaf, []
        self.q = [(P.CAN_ID_PLC_BOOT, b'\x10' + CHIP + bytes.fromhex('000025'))]

    def recv(self, timeout=0):
        if not self.q:
            return None
        arb, data = self.q.pop(0)
        return types.SimpleNamespace(
            arbitration_id=arb, data=data, is_fd=self.fd,
            bitrate_switch=self.fd, is_error_frame=False)

    def send(self, msg):
        d = bytes(msg.data)
        self.sent.append(msg)
        if d == b'\x22\x10' + CHIP:
            if self.deaf:
                self.deaf -= 1
                return
            self.q.append((P.CAN_ID_PLC_TO_PC,
                           b'\x23' + CHIP + bytes.fromhex('000E01')))
        elif d[:2] == b'\x20\x03':
            a = int.from_bytes(d[2:4], 'big')
            self.q.append((P.CAN_ID_PLC_DATA, self.mem[a:a + d[4]]))

    def shutdown(self):
        pass


def _scan(monkeypatch, relay, *args):
    monkeypatch.setattr(P, 'open_pcan', lambda *a: relay)
    return P.scan_plc('X', *args)


def test_scan_programmed_relay(monkeypatch):
    relay = _Relay(_memory(b'Highbeam X', b'V: AB1.3.0'), fd=True)
    info = _scan(monkeypatch, relay, 500_000, True, 2_000_000)
    assert (info.serial, info.app_version, info.app_name) == (
        2119, 'V: AB1.3.0', 'Highbeam X')
    assert (info.article, info.revision) == ('1.158.300.00', 'D')
    assert bytes(relay.sent[0].data) == P.BOOT_ACK        # queued before boot
    assert [bytes(m.data).hex() for m in relay.sent[1:3]] == [
        '2010ffffffff', '2210bb504178']                   # as in the trace
    assert all(m.is_fd for m in relay.sent[1:])           # mirrors the relay


def test_scan_blank_relay_uses_classical_frames(monkeypatch):
    relay = _Relay(_memory(b'Modulname', b'NO SOFTWARE'.ljust(20, b'\0')))
    info = _scan(monkeypatch, relay, 125_000)
    assert (info.serial, info.app_version) == (2119, 'NO SOFTWARE')
    assert not any(m.is_fd for m in relay.sent)


def test_scan_repeats_a_missed_handshake(monkeypatch):
    relay = _Relay(_memory(b'Highbeam X', b'V: AB1.3.0'), deaf=2)
    assert _scan(monkeypatch, relay, 125_000).serial == 2119


def test_scan_survives_error_passive(monkeypatch):
    relay = _Relay(_memory(b'Highbeam X', b'V: AB1.3.0'))
    good, state = relay.recv, {'n': 0}

    def recv(timeout=0):
        state['n'] += 1
        if state['n'] == 1:
            raise OSError('The CAN controller is error passive')
        return good(timeout)
    relay.recv = recv
    assert _scan(monkeypatch, relay, 125_000).serial == 2119


def _flash(monkeypatch, outputs, **kw):
    seen, clock = [], {'t': 0.0}
    monkeypatch.setattr(cf, 'find_net_flasher', lambda: 'flasher.exe')
    monkeypatch.setattr(cf, 'time', types.SimpleNamespace(
        monotonic=lambda: clock['t'], sleep=lambda s: None))

    def attempt(exe, cmd, *a):
        out = outputs[min(len(seen), len(outputs) - 1)]
        seen.append(cmd[cmd.index('--baudrate') + 1])
        clock['t'] += 1.2
        ok = out == 'OK'
        return cf.FlashResult(success=ok, exit_code=0 if ok else 16, output=out)
    monkeypatch.setattr(cf, '_flash_attempt', attempt)
    fw = types.SimpleNamespace(s19_text='S9030000FC\n')
    return cf.run_flash(fw, retries=4, **kw), seen


def test_search_tries_both_speeds(monkeypatch):
    r, seen = _flash(monkeypatch, [NO_DEVICE, 'OK'],
                     net_baud=['125k', '500k:2000k'], search_seconds=30)
    assert r.success and seen == ['125k', cf.FD_TIMING]


def test_only_the_fd_search_waits_for_power_up(monkeypatch):
    cmds = []
    monkeypatch.setattr(cf, 'find_net_flasher', lambda: 'flasher.exe')
    monkeypatch.setattr(cf, '_flash_attempt', lambda exe, cmd, *a: (
        cmds.append(cmd), cf.FlashResult(success=len(cmds) == 3, exit_code=16,
                                         output=NO_DEVICE))[1])
    monkeypatch.setattr(cf.time, 'sleep', lambda s: None)
    fw = types.SimpleNamespace(s19_text='S9030000FC\n')
    cf.run_flash(fw, net_baud=['500k:2000k', '125k'], search_seconds=30)
    assert ['--await-module-start' in c for c in cmds] == [True, False, True]
    assert all(c.count('--await-module-start') <= 1 for c in cmds)
    assert all('--ignore-hw-check' not in c for c in cmds)


def test_search_lasts_thirty_seconds(monkeypatch):
    r, seen = _flash(monkeypatch, [NO_DEVICE], net_baud='125k',
                     search_seconds=30)
    assert not r.success and 20 <= len(seen) <= 30
    assert r.error_message.startswith('No module answered at 125k')


def test_busy_adapter_is_named_and_not_retried(monkeypatch):
    r, seen = _flash(monkeypatch, [IN_USE], net_baud='125k', search_seconds=30)
    assert len(seen) == 1 and r.error_message == cf.ADAPTER_IN_USE


HALF_READ = ('INFO - Module found: Baudrate: 500K:2000K, BLP: V15, DTN: 215\n'
             'ERROR - CAN Module addressing timed out.\n'
             'INFO - Serial number: 0\nERROR - MCU Type is not readable')


def test_half_read_module_is_retried(monkeypatch):
    r, seen = _flash(monkeypatch, [HALF_READ, 'OK'],
                     net_baud=['500k:2000k', '125k'], search_seconds=30)
    assert r.success and len(seen) == 2


def test_module_that_never_identifies_gives_up_with_a_reason(monkeypatch):
    r, seen = _flash(monkeypatch, [HALF_READ], net_baud='125k', search_seconds=30)
    assert not r.success and r.error_message == cf.HALF_READ and len(seen) < 35


def test_failure_after_writing_started_is_not_retried_as_half_read(monkeypatch):
    r, seen = _flash(monkeypatch, [HALF_READ + '\n[##] 12 %'],
                     net_baud='125k', search_seconds=30)
    assert r.error_message != cf.HALF_READ


def test_other_errors_keep_the_short_retry(monkeypatch):
    r, seen = _flash(monkeypatch, ['ERROR - ErrorWhileFlashing'],
                     net_baud='125k', search_seconds=30)
    assert len(seen) == 4


_leaked = []   # threads a failing test must not let Qt destroy


def test_changing_the_dropdown_does_not_orphan_the_listener(monkeypatch):
    """The old thread's queued ``finished`` must not drop the new listener."""
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt6.QtCore import QThread
    from PyQt6.QtWidgets import QApplication, QMainWindow
    import programmer_app as A
    app = QApplication.instance() or QApplication([])
    held = set()

    class Bus:
        def __init__(self):
            held.add(self)

        def recv(self, timeout=0):
            time.sleep(0.02)

        def shutdown(self):
            held.discard(self)

    monkeypatch.setattr(P, 'open_pcan', lambda *a, **k: Bus())

    class W(QMainWindow):
        def _on_batch_plc_detected(self, *a): pass
        def _on_trace_frame(self, *a): pass
        def _on_batch_listener_error(self, *a): pass
        def _append_log(self, *a): pass

    for n in ('_start_batch_listener', '_on_batch_thread_finished',
              '_stop_batch_listener', '_thread_is_running'):
        setattr(W, n, A.MainWindow.__dict__[n])
    w = W()
    w._batch_listener = w._batch_thread = None
    w._detected_channel = 'X'
    w._status_label = types.SimpleNamespace(setText=lambda t: None)
    w._module_combo = types.SimpleNamespace(
        currentText=lambda: 'Boot mode (125 kbit/s)')

    def spin(sec):
        end = time.time() + sec
        while time.time() < end:
            app.processEvents()
            time.sleep(0.005)

    try:
        w._start_batch_listener()
        spin(0.2)
        w._stop_batch_listener()
        w._start_batch_listener()
        time.sleep(0.1)     # a busy window: the new listener opens the adapter
        spin(0.2)
        assert w._batch_listener is not None and len(held) == 1
        assert w._stop_batch_listener()
        spin(0.2)
        assert not held
        assert not any(t.isRunning() for t in w.findChildren(QThread))
    finally:
        for t in w.findChildren(QThread):
            if t.isRunning():
                t.setParent(None)
                _leaked.append(t)


@pytest.mark.parametrize('text', ['NO SOFTWARE', '----V0.1', 'NO PROG', ''])
def test_blank_units_read_as_no_software(text):
    import programmer_app as A
    assert A._format_sw(text) == 'NO SW installed'
