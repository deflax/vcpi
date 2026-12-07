"""Exercise the cue lifeline and real mmap/spawn with only the device edges faked."""

import multiprocessing as mp
from multiprocessing.connection import wait
from multiprocessing.reduction import DupFd
import os
from pathlib import Path
import signal
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

from vcpi.audio import cue
from vcpi.audio.cue import _cue_child as run_child
from vcpi.audio.cue import _probe_child as run_probe
from vcpi.commands.context import CommandContext
from vcpi.commands.devices import audio
from vcpi.host import VcpiCore
from vcpi.midi import MidiOutPort
from vcpi.models import InstrumentTrack, NUM_TRACKS


class DeviceOutput:
    """PortAudio substitute, installed only inside the spawned cue process."""

    def __init__(self, buffer, rate, frames):
        self.callbacks = 0

    def start(self, index, name):
        self.name = name
        if name == 'Busy K2':
            raise RuntimeError('device is busy')
        if name == 'Wedged open':
            threading.Event().wait()

    def stats(self):
        if self.callbacks and self.name == 'Stalled K2':
            threading.Event().wait()
        self.callbacks += 1
        return {'active': not (self.callbacks > 1 and self.name == 'Unplugged K2'),
                'callbacks': self.callbacks, 'sample_rate': 48000, 'channels': 4}

    def stop(self):
        if self.name == 'Stalled K2':
            threading.Event().wait()


def _device_child(*args):
    from vcpi.audio_deps import require_native

    with patch.object(require_native(), 'CueOutput', DeviceOutput):
        run_child(*args)


def _replugged_probe(*args):
    outputs = [dict(index=0, name='Replugged K2', max_output_channels=4),
               dict(index=2, name='Pi DAC (hw:3,0)', max_output_channels=2)]
    with patch('vcpi.audio.owner._discover_devices', return_value=outputs):
        run_probe(*args)


class MasterOwner:
    """Replace the master IPC boundary; the producer mapping is real."""

    def __init__(self):
        names = ('Pi DAC', 'Xone K2', 'Busy K2', 'Stalled K2', 'Unplugged K2', 'default', 'Wedged open')
        self.audio_devices = [dict(index=i, name=n, max_output_channels=4) for i, n in enumerate(names)]
        self.audio_output_index = 0
        self.audio_output_name = names[0]
        self.running = True
        self.sample_rate = 44100
        self.buffer_size = 512
        self.tracks = [None] * NUM_TRACKS
        self.add_state_listener = Mock()
        self.remove_state_listener = Mock()
        self.enqueue_cue = Mock()
        self.buffer = None
        self.requests = []

    def attach_cue(self, path):
        from vcpi.audio_deps import require_native

        self.buffer = require_native().CueBuffer(path, self.buffer_size, True) if path is not None else None

    def track_peak(self, index):
        return 0.0

    def request(self, operation, **kwargs):
        self.requests.append(operation)
        self.running = operation == 'start_audio'

    def shutdown(self):
        self.running = False


def _abandon_cue(connection):
    # Sentinels let the grandparent observe exit even for an unreaped zombie.
    from vcpi.audio_deps import require_native

    with tempfile.TemporaryDirectory(prefix='vcpi-cue-test-') as directory:
        path = str(Path(directory) / 'ring')
        buffer = require_native().CueBuffer(path, 512, True)
        with patch.object(cue, '_cue_child', _device_child):
            worker = cue._CueProcess(path, 44100, 512, 3, 'Stalled K2')
        connection.send((worker.process.pid, DupFd(worker.process.sentinel)))
        try:
            connection.recv()
        finally:
            worker.close()
            worker.reports.close()
            del buffer


class HeadphoneCueTests(unittest.TestCase):
    def setUp(self):
        self.engine = MasterOwner()
        self.enterContext(patch('vcpi.host.RemoteAudioEngine', return_value=self.engine))
        self.enterContext(patch.object(cue, '_cue_child', _device_child))
        self.host = VcpiCore()
        self.addCleanup(self.host.shutdown, save=False)
        self.host._stop_deck_clock()

    def command(self, args):
        lines = []
        audio(CommandContext(self.host, lines.append), args)
        return '\n'.join(lines)

    def test_start_follows_shared_focus_until_disarm_and_reopen(self):
        self.host.track_focus.select(3)
        self.assertIn('on (track 4) | level=0.1 | mix=0', self.command('cue start "Xone K2"'))
        self.engine.enqueue_cue.assert_called_once_with(3, 0.1, 0)
        self.command('cue level 0.25')
        self.assertIn('mix=0.5', self.command('cue mix 0.5'))
        self.engine.enqueue_cue.assert_called_with(3, 0.25, 0.5)
        self.host.track_focus.select(8)
        self.engine.enqueue_cue.assert_called_with(8, 0.25, 0.5)
        self.assertIn('level=0.05', self.command('cue level 0.05'))
        self.engine.enqueue_cue.assert_called_with(8, 0.05, 0.5)
        for invalid in ('nan', 'inf', '-0.01', '1.001'):
            for knob in ('level', 'mix'):
                self.assertIn('Error:', self.command(f'cue {knob} {invalid}'))
        self.assertIn('off | level=0.05', self.command('cue off'))
        self.engine.enqueue_cue.assert_called_with(-1, 0.05, 0.5)
        self.engine.enqueue_cue.reset_mock()
        self.host.track_focus.select(0)
        self.engine.enqueue_cue.assert_not_called()
        self.assertIn('on (track 1)', self.command('cue on'))
        self.engine.enqueue_cue.assert_called_once_with(0, 0.05, 0.5)
        self.assertIn('on (track 1) | level=0.1 | mix=0', self.command('cue start 1'))
        self.engine.enqueue_cue.assert_called_with(0, 0.1, 0)
        self.assertEqual(self.engine.requests, [])

    def test_k2_phones_shift_adjusts_headphones_and_keeps_all_strip_eq(self):
        self.engine.enqueue_track_change = Mock()
        self.engine.tracks[3] = InstrumentTrack("Synth", "", None, source_type="pd", generation=4)
        k2 = self.host.xonek2
        k2.on_midi(([0x9E, 27, 127], 0))  # Tap P for Phones Shift.
        k2.on_midi(([0x8E, 27, 127], 0))
        k2.on_midi(([0xBE, 20, 1], 0))  # Turning in Phones Shift can't open the cue device.
        self.assertIn('closed', self.command('cue'))
        self.assertEqual(self.host.track_focus.snapshot()[0], 0)
        self.host.start_cue(1)

        for cc, value in ((7, 127), (11, 0), (15, 64)):
            k2.on_midi(([0xBE, cc, value], 0))
        self.assertEqual(self.engine.enqueue_track_change.call_args_list, [
            call(3, generation=4, eq_high=6.0), call(3, generation=4, eq_mid=-24.0),
            call(3, generation=4, eq_low=0.0),
        ])
        self.assertIn('on (track 1) | level=0.1 | mix=0', self.command('cue'))

        for cc, value in ((20, 5), (21, 10)):
            k2.on_midi(([0xBE, cc, value], 0))
        self.engine.enqueue_cue.assert_called_with(0, 0.2, 0.5)
        self.engine.enqueue_cue.reset_mock()
        self.engine.tracks[0] = InstrumentTrack("Deck", "", None, source_type="deck", generation=3)
        self.engine.enqueue_deck_command = Mock()
        for note in (26, 27, 27):  # O resets phase; neither O nor P toggles cue.
            k2.on_midi(([0x9E, note, 127], 0))
            k2.on_midi(([0x8E, note, 127], 0))
        self.engine.enqueue_cue.assert_not_called()
        self.assertIn('on (track 1) | level=0.2 | mix=0.5', self.command('cue'))
        for cc, value in ((20, 64), (21, 63)):
            k2.on_midi(([0xBE, cc, value], 0))  # Two's complement: -64 and +63.
        self.engine.enqueue_cue.assert_called_with(0, 0, 1)

        self.engine.enqueue_cue.reset_mock()
        k2.close_input()  # Closing the input resets the latched mode.
        k2.on_midi(([0xBE, 20, 1], 0))
        self.assertEqual(self.host.track_focus.snapshot()[0], 0)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "phase_reset", generation=3), call(0, "phase_adjust", 1 / 128, generation=3),
        ])
        self.engine.enqueue_cue.assert_not_called()

    def test_master_identity_required_and_rejection_does_not_replace_open_preview(self):
        self.engine.running = False
        self.assertIn('start master', self.command('cue start 1'))
        self.engine.running = True
        self.engine.audio_output_name = 'sysdefault:CARD=K2'
        self.assertIn('physical master', self.command('cue start 1'))
        self.engine.audio_output_name = 'Pi DAC'
        self.command('cue start 1')
        for selector in ('0', '"Pi DAC"', 'default', 'unknown'):
            self.assertIn('Error:', self.command('cue start ' + selector))
            self.assertIn('on (track 1)', self.command('cue'))
        self.assertEqual(self.engine.requests, [])

    def test_isolated_device_refresh_after_replug_handles_changed_indexes(self):
        self.engine.audio_output_name = 'Pi DAC (hw:1,0)'
        with patch.object(cue, '_probe_child', _replugged_probe):
            listing = self.command('cue devices')
        self.assertIn('[0] Replugged K2', listing)
        self.assertIn('different audio devices', self.command('cue start 2'))
        self.assertIn('[0] Replugged K2', self.command('cue start 0'))
        self.assertEqual(self.engine.audio_devices[0]['name'], 'Pi DAC')
        self.assertEqual(self.engine.requests, [])

    def test_master_stop_and_restart_release_cue(self):
        for action in (self.host.start_audio, self.host.stop_audio):
            self.host.start_cue(1)
            pid = self.host.cue._worker.process.pid
            action()
            self.assertIn('closed', self.command('cue'))
            self.assertIsNone(self.engine.buffer)
            self.assertNotIn(pid, [p.pid for p in mp.active_children()])
        self.assertEqual(self.engine.requests, ['start_audio', 'stop_audio'])

    def test_driver_start_failure_is_bounded_and_leaves_master_running(self):
        self.assertIn('device is busy', self.command('cue start 2'))
        with patch.object(cue, '_START_TIMEOUT', 0.5):
            self.assertIn('did not start in time', self.command('cue start 6'))
        self.assertIsNone(self.engine.buffer)
        self.assertTrue(self.engine.running)
        self.assertIn('closed', self.command('cue'))
        self.assertEqual(self.engine.requests, [])

    def test_stalled_worker_extinguishes_cue_led_without_affecting_master(self):
        off = threading.Event()
        messages = []
        port = Mock(spec=MidiOutPort)
        port.name = 'K2'

        def led(message):
            messages.append(message)
            if message == [0x8E, 26, 127] and [0x9E, 26, 127] in messages:
                off.set()

        port.send.side_effect = led
        self.host.xonek2._output = port
        with patch.object(cue, '_STALL_TIMEOUT', 1.0):
            self.host.start_cue(3)
        pid = self.host.cue._worker.process.pid
        self.engine.enqueue_cue.assert_called_once_with(0, 0.1, 0)
        self.assertIn([0x9E, 26, 127], messages)
        self.assertTrue(off.wait(6), 'watchdog did not extinguish preview LED')
        self.assertIn('callbacks stalled', self.command('cue'))
        self.assertIsNone(self.engine.buffer)
        self.assertNotIn(pid, [p.pid for p in mp.active_children()])
        self.assertTrue(self.engine.running)
        self.assertEqual(self.engine.requests, [])

    def test_failed_focus_enqueue_silences_sink_and_disconnected_device_is_reported(self):
        for device, reason in ((1, 'queue full'), (4, 'disconnected')):
            failed = threading.Event()
            self.host.cue.on_change = lambda: failed.set() if self.host.cue.snapshot().error else None
            self.host.start_cue(device)
            if device == 1:
                self.engine.enqueue_cue.side_effect = BufferError('queue full')
                self.host.track_focus.select(1)
            self.assertTrue(failed.wait(5))
            self.assertIn(reason, self.command('cue'))
            self.assertIsNone(self.engine.buffer)
            self.engine.enqueue_cue.side_effect = None
        self.assertEqual(self.engine.requests, [])

    def test_blocked_worker_exits_when_control_process_dies(self):
        parent, child = mp.get_context('spawn').Pipe()
        process = mp.get_context('spawn').Process(target=_abandon_cue, args=(child,))
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(8))
            pid, sent = parent.recv()
            sentinel = sent.detach()
            try:
                process.kill()
                process.join(2)
                if not wait([sentinel], timeout=3):
                    os.kill(pid, signal.SIGKILL)
                    self.fail('blocked cue child survived daemon death')
            finally:
                os.close(sentinel)
        finally:
            if process.is_alive():
                parent.close()
                process.join(2)
                if process.is_alive():
                    process.kill()
                    process.join(2)
            parent.close()
            process.close()
