"""Exercise the cue lifeline and real mmap/spawn with only the device edges faked."""

import io
import json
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

from _test_context import enter_context
from vcpi.audio import cue
from vcpi.audio.cue import _cue_child as run_child
from vcpi.audio.cue import _probe_child as run_probe
from vcpi.audio.routes import AudioRoute
from vcpi.commands.cli import HostCLI
from vcpi.host import VcpiCore
from vcpi.main import _boot_host, _build_parser
from vcpi.models import InstrumentTrack, NUM_TRACKS
from vcpi.presentation.health import output_health
from vcpi.presentation.status import format_headphone_cue
from vcpi.sessions.snapshot import SESSION_VERSION


class DeviceOutput:
    """PortAudio substitute, installed only inside the spawned cue process."""

    def __init__(self, buffer, rate, frames):
        self.callbacks = 0

    def start(self, index, name, channels, hostapi_name):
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
                'callbacks': self.callbacks, 'sample_rate': 48000, 'channels': 4,
                'block_period_ms': 8000 if self.name == 'Slow K2' else 10}

    def stop(self):
        if self.name == 'Stalled K2':
            threading.Event().wait()


def _device_child(*args):
    from vcpi.audio.backend import require_native

    with patch.object(require_native(), 'CueOutput', DeviceOutput):
        run_child(*args)


def endpoint(index, name, outputs=4, inputs=0):
    return dict(index=index, name=name, hostapi_name='ALSA',
                max_input_channels=inputs, max_output_channels=outputs)


def saved_route(name, channels=(1, 2)):
    return dict(name=name, hostapi_name='ALSA', channels=list(channels))


def _replugged_probe(*args):
    outputs = [endpoint(0, 'Replugged K2'), endpoint(2, 'Pi DAC', outputs=2),
               endpoint(4, 'Mic Only', outputs=0, inputs=1)]
    with patch('vcpi.audio.backend.discover_devices', return_value=outputs):
        run_probe(*args)


class MasterOwner:
    """Replace the master IPC boundary; the producer mapping is real."""

    def __init__(self):
        names = ('Pi DAC', 'Xone K2', 'Busy K2', 'Stalled K2', 'Unplugged K2', 'default', 'Wedged open')
        self.audio_devices = [endpoint(i, n) for i, n in enumerate(names)]
        self.audio_output_index = None
        self.audio_output_name = None
        self.running = False
        self.failure = None
        self.output_channels = 0
        self.pairs = None, None
        self.sample_rate = 44100
        self.buffer_size = 512
        self.tracks = [None] * NUM_TRACKS
        self.master_effects = []
        self.master_gain = 1.0
        self.channel_map = {}
        self.state_lock = threading.RLock()
        self.sync_state = Mock()
        self.add_state_listener = Mock()
        self.remove_state_listener = Mock()
        self.enqueue_cue = Mock()
        self.disarm_cue = Mock()
        self.buffer = None
        self.cue_detached = threading.Event()
        self.requests = []
        self.delays = {}

    _closed = False
    _failure = None

    @property
    def _health(self):
        return self.running, 0

    def attach_cue(self, path):
        from vcpi.audio.backend import require_native

        self.buffer = require_native().CueBuffer(path, self.buffer_size, True) if path is not None else None
        if path is None:
            self.cue_detached.set()
        else:
            self.cue_detached.clear()

    def set_master_gain(self, gain):
        self.master_gain = gain

    def track_peak(self, index):
        return 0.0

    def request(self, operation, **kwargs):
        self.requests.append(operation)
        if operation in ('start_audio', 'set_output_channels'):
            master, phones = kwargs['master_channels'], kwargs['cue_channels']
            if operation == 'start_audio':
                target = kwargs['output_device']
                device = next((entry for entry in self.audio_devices
                               if all(entry[key] == value for key, value in target.items())), None)
                if device is None:
                    raise ValueError(f'unknown output {target!r}')
                self.audio_output_index = device['index']
                self.audio_output_name = device['name']
                self.output_channels = max(*(master or (0, 0)), *(phones or (0, 0)))
            self.pairs = master, phones
            self.running = True
        elif operation == 'set_output_delays':
            self.delays = kwargs['delays']
        elif operation == 'stop_audio':
            self.running = False
            self.output_channels = 0
            self.pairs = None, None
        else:
            raise AssertionError(operation)

    def shutdown(self):
        self.running = False


def _abandon_cue(connection):
    # Sentinels let the grandparent observe exit even for an unreaped zombie.
    from vcpi.audio.backend import require_native

    with tempfile.TemporaryDirectory(prefix='vcpi-cue-test-') as directory:
        path = str(Path(directory) / 'ring')
        buffer = require_native().CueBuffer(path, 512, True)
        with patch.object(cue, '_cue_child', _device_child):
            worker = cue._CueProcess(path, 44100, 512, AudioRoute('Stalled K2', 'ALSA'))
        connection.send((worker.process.pid, DupFd(worker.process.sentinel)))
        try:
            connection.recv()
        finally:
            worker.close()
            worker.reports.close()
            del buffer


class CuePeriodTests(unittest.TestCase):
    def test_negotiated_period_allows_slow_first_and_later_callbacks(self):
        from vcpi.audio.backend import require_native

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'ring')
            buffer = require_native().CueBuffer(path, 512, True)
            report = cue._CueProcess._report
            timeouts = []

            def slow_report(worker, timeout, message):
                # The format arrives immediately; subsequent callbacks
                # consume the negotiated eight seconds, without sleeping.
                if timeouts and timeout <= 8:
                    raise RuntimeError(message)
                timeouts.append(timeout)
                return report(worker, timeout, message)

            with patch.object(cue, '_cue_child', _device_child), \
                 patch.object(cue._CueProcess, '_report', slow_report):
                worker = cue._CueProcess(path, 44100, 512, AudioRoute('Slow K2', 'ALSA'))
                try:
                    worker._report(worker.stall_timeout, 'callbacks stalled')
                    self.assertTrue(worker.process.is_alive())
                finally:
                    worker.close()
                    worker.reports.close()
                    del buffer


class HeadphoneCueTests(unittest.TestCase):
    def setUp(self):
        self.engine = MasterOwner()
        enter_context(self, patch('vcpi.host.RemoteAudioEngine', return_value=self.engine))
        enter_context(self, patch.object(cue, '_cue_child', _device_child))
        self.host = VcpiCore()
        self.addCleanup(self.host.shutdown, save=False)
        self.host._stop_deck_clock()
        self.host.outputs.start_master('Pi DAC')
        self.engine.requests.clear()

    def command(self, args):
        output = io.StringIO()
        HostCLI(self.host, stdout=output, owns_host=False).onecmd(args)
        return output.getvalue()

    def cue_status(self):
        return format_headphone_cue(output_health(self.host), self.host.track_focus)

    def boot(self, path, engine, *flags):
        engine.running = False
        args = _build_parser().parse_args(['serve', '--session', str(path), *flags])
        with patch('vcpi.host.RemoteAudioEngine', return_value=engine):
            host = _boot_host(args)
        self.addCleanup(host.shutdown, save=False)
        host._stop_deck_clock()
        return host

    def test_start_follows_shared_focus_until_disarm_and_reopen(self):
        self.host.track_focus.select(3)
        self.command('set cue .out "Xone K2" 1 2')
        self.assertIn('on: track 4 (post-EQ, pre-fader) | level=0.1 | mix=0', self.cue_status())
        self.engine.enqueue_cue.assert_called_once_with(3, 0.1, 0)
        self.command('set cue .level 0.25')
        self.assertIn('.mix = 0.5', self.command('set cue .mix 0.5'))
        self.engine.enqueue_cue.assert_called_with(3, 0.25, 0.5)
        self.host.track_focus.select(8)
        self.engine.enqueue_cue.assert_called_with(8, 0.25, 0.5)
        self.assertIn('.level = 0.05', self.command('set cue .level 0.05'))
        self.engine.enqueue_cue.assert_called_with(8, 0.05, 0.5)
        for invalid in ('nan', 'inf', '-0.01', '1.001'):
            for knob in ('level', 'mix'):
                self.assertIn('Error:', self.command(f'set cue .{knob} {invalid}'))
        self.assertIn('.enabled = off', self.command('set cue .enabled off'))
        self.engine.enqueue_cue.assert_called_with(-1, 0.05, 0.5)
        self.engine.enqueue_cue.reset_mock()
        self.host.track_focus.select(0)
        self.engine.enqueue_cue.assert_not_called()
        self.assertIn('.enabled = on', self.command('set cue .enabled on'))
        self.engine.enqueue_cue.assert_called_once_with(0, 0.05, 0.5)
        self.command('set cue .out "Xone K2" 1 2')
        self.assertIn('on: track 1 (post-EQ, pre-fader) + master mix | level=0.05 | mix=0.5', self.cue_status())
        self.engine.enqueue_cue.assert_called_with(0, 0.05, 0.5)
        self.assertEqual(self.engine.requests, [])

    def test_follow_shows_overview_only_for_successful_cue_controls(self):
        self.host.outputs.start_cue('Pi DAC', (3, 4))
        pages = self.host.screen_pages
        pages.enable_follow()
        for control in ('.enabled off', '.level 0.3', '.mix 0.5', '.enabled on'):
            with self.subTest(control=control):
                pages.activity('mixer')
                self.assertIn(' = ', self.command(f'set cue {control}'))
                self.assertEqual(pages.snapshot(), ('overview', 'follow'))

        pages.activity('mixer')
        self.assertIn('.mix = 0.5', self.command('get cue'))
        self.assertEqual(pages.page, 'mixer')
        self.assertIn('Error:', self.command('set cue .mix 2'))
        self.assertEqual(pages.page, 'mixer')
        pages.select('track')
        self.assertIn('.level = 0.2', self.command('set cue .level 0.2'))
        self.assertEqual(pages.snapshot(), ('track', 'pinned'))

    def test_explicit_cue_stop_persists_controls_without_reopening_the_device(self):
        self.command('set cue .out "Xone K2" 1 2')
        self.command('set cue .level 0.35')
        self.command('set cue .mix 0.75')
        self.command('set cue .out off')

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            self.host.save_session(str(path))
            saved = json.loads(path.read_text())
            self.assertEqual(saved['headphone_cue'],
                             {'device': None, 'armed': False, 'level': 0.35, 'mix': 0.75})

            engine = MasterOwner()
            engine.running = False
            with patch('vcpi.host.RemoteAudioEngine', return_value=engine):
                restored = VcpiCore(session_path=str(path))
            self.addCleanup(restored.shutdown, save=False)
            restored._stop_deck_clock()
            restored.restore_session(start_audio=False)
            self.assertIsNone(engine.buffer)
            engine.enqueue_cue.assert_not_called()
            restored.outputs.start_master('Pi DAC')
            self.assertIsNone(engine.buffer)
            restored.outputs.start_cue('Xone K2')
            engine.enqueue_cue.assert_called_once_with(0, 0.35, 0.75)

            # Current-format snapshots without cue settings use the defaults.
            del saved['headphone_cue']
            path.write_text(json.dumps(saved))
            restored.restore_session()
            self.assertIsNone(engine.buffer)
            restored.outputs.start_cue('Xone K2')
            engine.enqueue_cue.assert_called_with(0, 0.1, 0)

    def test_session_reopens_named_cue_with_saved_arm_state(self):
        self.host.track_focus.select(5)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            for armed in (True, False):
                with self.subTest(armed=armed):
                    self.command('set cue .out "Xone K2" 4 3')
                    self.command('set cue .level 0.35')
                    self.command('set cue .mix 0.75')
                    if not armed:
                        self.command('set cue .enabled off')
                    self.host.save_session(str(path))
                    self.assertEqual(json.loads(path.read_text())['headphone_cue'], {
                        'device': saved_route('Xone K2', (4, 3)),
                        'armed': armed, 'level': 0.35, 'mix': 0.75,
                    })

                    engine = MasterOwner()
                    engine.audio_devices[1]['index'] = 8
                    engine.audio_devices[2]['index'] = 1  # The old cue index is no longer the K2.
                    engine.audio_devices.append(endpoint(9, 'Alternate DAC', outputs=2))
                    flags = ('--output', 'Alternate DAC') if armed else ()
                    restored = self.boot(path, engine, *flags)
                    self.assertEqual(engine.requests, ['start_audio'])
                    self.assertEqual(engine.audio_output_name, 'Alternate DAC' if armed else 'Pi DAC')
                    self.assertEqual(restored.outputs.cue.snapshot().route, AudioRoute('Xone K2', 'ALSA', (4, 3)))
                    engine.enqueue_cue.assert_called_once_with(5 if armed else -1, 0.35, 0.75)

                    if armed:
                        skipped_engine = MasterOwner()
                        skipped = self.boot(path, skipped_engine, '--no-restore', '--output', 'Pi DAC')
                        self.assertTrue(skipped_engine.running)
                        self.assertIsNone(skipped.outputs.cue.snapshot().route)
                        skipped_engine.enqueue_cue.assert_not_called()

    def test_secondary_cue_calibration_does_not_reopen_and_survives_session_restore(self):
        outputs = self.host.outputs
        outputs.start_cue('Xone K2', (4, 3))
        buffer = self.engine.buffer
        self.engine.requests.clear()
        self.assertIn('7.25 ms', self.command('set cue .out_delay 7.25'))
        self.assertIs(buffer, self.engine.buffer)
        self.assertEqual(self.engine.requests, ['set_output_delays'])
        self.assertEqual(self.engine.delays, {-1: 7.25})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            self.host.save_session(str(path))
            engine = MasterOwner()
            restored = self.boot(path, engine)
            self.assertEqual(engine.delays, {-1: 7.25})
            self.assertEqual(restored.outputs.cue.snapshot().route.delay_ms, 7.25)
            restored.outputs.stop_cue()
            self.assertEqual(engine.delays, {})

    def test_conflicting_output_override_checkpoints_and_restores_the_set(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            path.write_text(json.dumps({
                'version': SESSION_VERSION,
                'focus': 6,
                'connections': {'audio_output': saved_route('Pi DAC')},
                'headphone_cue': {'device': saved_route('Xone K2'), 'armed': True},
            }))

            with self.assertLogs('vcpi.main', level='WARNING'):
                overridden = self.boot(path, MasterOwner(), '--output', 'Xone K2')
            self.assertEqual(overridden.outputs.master_name, 'Xone K2')
            self.assertIsNone(overridden.outputs.cue.snapshot().route)
            overridden.shutdown()

            with self.assertLogs('vcpi.sessions.persistence', level='WARNING'):
                restored = self.boot(path, MasterOwner())
            self.assertEqual(restored.track_focus.snapshot()[0], 5)
            self.assertEqual(restored.outputs.master_name, 'Xone K2')
            self.assertIsNone(restored.outputs.cue.snapshot().route)
            self.assertEqual(restored.outputs.cue.snapshot().preferred_route, AudioRoute('Xone K2', 'ALSA'))

    def test_unavailable_saved_cue_leaves_master_running_and_keeps_selection(self):
        self.host.outputs.start_cue('Xone K2')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            self.host.save_session(str(path))
            engine = MasterOwner()
            device = engine.audio_devices.pop(1)
            with self.assertLogs('vcpi.sessions.persistence', level='WARNING'):
                restored = self.boot(path, engine)
            self.assertTrue(engine.running)
            self.assertIsNone(engine.buffer)
            self.assertIn('Xone K2', restored.outputs.cue.snapshot().error)
            restored.save_session()
            self.assertEqual(json.loads(path.read_text())['headphone_cue']['device'], saved_route('Xone K2'))

            engine.requests.clear()
            with patch.object(cue, '_probe_devices', return_value=[*engine.audio_devices, device]):
                restored.outputs.retry_pending()
            self.assertEqual(restored.outputs.cue.snapshot().route, AudioRoute('Xone K2', 'ALSA'))
            engine.enqueue_cue.assert_called_once_with(0, 0.1, 0)
            self.assertEqual(engine.requests, [])  # The independent cue didn't restart master.

    def test_late_shared_device_opens_both_saved_pairs_once_and_keeps_cue_off(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            path.write_text(json.dumps({
                'version': SESSION_VERSION,
                'connections': {'audio_output': saved_route('Pi DAC', (2, 1))},
                'headphone_cue': {'device': saved_route('Pi DAC', (4, 3)), 'armed': False,
                                  'level': 0.35, 'mix': 0.75},
            }))
            engine = MasterOwner()
            device = engine.audio_devices.pop(0)
            with self.assertLogs('vcpi.sessions.persistence', level='WARNING'):
                restored = self.boot(path, engine)
            self.assertFalse(engine.running)
            # The native open can now see the device as well as the separate probe.
            engine.audio_devices.append(device)
            with patch.object(cue, '_probe_devices', return_value=engine.audio_devices):
                restored.outputs.retry_pending()
            self.assertEqual(engine.requests, ['start_audio'])
            self.assertEqual(engine.pairs, ((2, 1), (4, 3)))
            self.assertTrue(engine.running)
            engine.enqueue_cue.assert_called_once_with(-1, 0.35, 0.75)

    def test_rejected_shared_width_does_not_keep_interrupting_master(self):
        outputs = self.host.outputs
        outputs.pause()
        saved = AudioRoute('Pi DAC', 'ALSA', (4, 3))
        outputs.cue.restore_settings(level=0.25, mix=0.5, route=saved, armed=False)
        request = self.engine.request

        def reject_wide(operation, **kwargs):
            if operation == 'start_audio' and kwargs['cue_channels']:
                self.engine.running = False  # The owner stops before opening the new format.
                raise RuntimeError('unsupported stream width')
            request(operation, **kwargs)

        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices), \
                patch.object(self.engine, 'request', side_effect=reject_wide) as attempts:
            self.assertIn('unsupported stream width', '; '.join(outputs.resume()))
            self.assertEqual(outputs.master_name, 'Pi DAC')
            self.assertEqual(self.engine.pairs, ((1, 2), None))
            attempts.reset_mock()
            self.engine.audio_devices[1]['index'] = 22
            outputs.retry_pending()
            outputs.retry_pending()
            attempts.assert_not_called()
            self.assertEqual(outputs.cue.snapshot().preferred_route, saved)
            self.assertIn('unsupported stream width', outputs.cue.snapshot().error)

            # A capability change warrants one more attempt, not a retry loop.
            self.engine.audio_devices[0]['max_output_channels'] = 6
            outputs.retry_pending()
            self.assertEqual(attempts.call_count, 2)  # Wider open and master rollback.
            self.assertEqual(outputs.master_name, 'Pi DAC')
            attempts.reset_mock()
            outputs.retry_pending()
            attempts.assert_not_called()

        outputs.start_cue('Pi DAC', (4, 3))
        self.assertEqual(self.engine.pairs, ((1, 2), (4, 3)))
        self.assertEqual(outputs.cue.snapshot().route, saved)

    def test_rejected_wider_master_keeps_cue_only_rollback_until_format_changes(self):
        outputs = self.host.outputs
        outputs.stop_master()
        outputs.start_cue('Pi DAC')
        master = AudioRoute('Pi DAC', 'ALSA', (3, 4))
        request = self.engine.request

        def reject_wide(operation, **kwargs):
            if operation == 'start_audio' and kwargs['master_channels']:
                self.engine.running = False
                raise RuntimeError('unsupported stream width')
            request(operation, **kwargs)

        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices), \
                patch.object(self.engine, 'request', side_effect=reject_wide) as attempts:
            self.assertIn('unsupported stream width', '; '.join(outputs.resume(master_override=master)))
            self.assertEqual(self.engine.pairs, (None, (1, 2)))
            self.assertTrue(self.engine.running)
            self.assertTrue(outputs.cue.snapshot().armed)
            attempts.reset_mock()
            outputs.retry_pending()
            outputs.retry_pending()
            attempts.assert_not_called()
            self.engine.audio_devices[0]['max_output_channels'] = 6
            outputs.retry_pending()
            outputs.retry_pending()
            self.assertEqual(attempts.call_count, 2)  # Combined open, then cue-only rollback.
            self.assertEqual(self.engine.pairs, (None, (1, 2)))

        outputs.start_master('Pi DAC', (3, 4))
        self.assertEqual(self.engine.pairs, ((3, 4), (1, 2)))

    def test_rejected_master_upgrade_keeps_live_cue_without_reopening_or_retrying(self):
        outputs = self.host.outputs
        outputs.stop_master()
        outputs.start_cue('Pi DAC', (4, 3))
        master = AudioRoute('Pi DAC', 'ALSA')
        before = outputs.cue.snapshot()
        request = self.engine.request

        def alternate_rate(operation, **kwargs):
            if operation == 'set_output_channels' and kwargs['master_channels']:
                raise ValueError('Master output requires the graph sample rate')
            request(operation, **kwargs)

        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices), \
                patch.object(self.engine, 'request', side_effect=alternate_rate) as attempts:
            self.assertIn('graph sample rate', '; '.join(outputs.resume(master_override=master)))
            outputs.retry_pending()
            outputs.retry_pending()
            attempts.assert_called_once_with('set_output_channels', master_channels=(1, 2),
                                             cue_channels=(4, 3))
            self.assertTrue(self.engine.running)
            self.assertEqual(self.engine.pairs, (None, (4, 3)))
            self.assertEqual(outputs.cue.snapshot(), before)
            self.assertIsNone(outputs.master_route)
            self.assertEqual(outputs.master_preference, master)

        # An explicit upgrade still uses the open stream when the format allows it.
        self.engine.requests.clear()
        outputs.start_master('Pi DAC')
        self.assertEqual(self.engine.requests, ['set_output_channels'])
        self.assertEqual(self.engine.pairs, ((1, 2), (4, 3)))
        self.assertEqual(outputs.master_route, master)

    def test_rejected_separate_master_does_not_interrupt_cue_only_fallback(self):
        outputs = self.host.outputs
        outputs.pause()
        phones = AudioRoute('Xone K2', 'ALSA', (4, 3))
        outputs.cue.restore_settings(level=0.25, mix=0.5, route=phones, armed=True)
        request = self.engine.request

        def busy_master(operation, **kwargs):
            if operation == 'start_audio' and kwargs['master_channels']:
                self.engine.running = False
                raise RuntimeError('master busy')
            request(operation, **kwargs)

        master = self.engine.audio_devices[0]
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices), \
                patch.object(self.engine, 'request', side_effect=busy_master) as attempts:
            self.assertIn('master busy', '; '.join(outputs.resume()))
            self.assertEqual(self.engine.pairs, (None, (4, 3)))
            self.assertTrue(outputs.cue.snapshot().armed)
            attempts.reset_mock()
            master['index'] = 27  # PortAudio indices are not device identities.
            outputs.retry_pending()
            outputs.retry_pending()
            attempts.assert_not_called()
            self.engine.disarm_cue.assert_not_called()

            master['max_output_channels'] = 6
            outputs.retry_pending()
            outputs.retry_pending()
            self.assertEqual(attempts.call_count, 2)  # Master open and cue-only rollback.
            self.assertTrue(self.engine.running)
            self.assertEqual(outputs.cue.snapshot().route, phones)
            self.assertEqual(self.engine.pairs, (None, (4, 3)))
            self.assertIn('master busy', '; '.join(outputs.resume()))  # Explicit retry.
            self.assertEqual(attempts.call_count, 4)

        outputs.start_master('Pi DAC')
        self.assertEqual(outputs.master_name, 'Pi DAC')
        self.assertEqual(outputs.cue.snapshot().route, phones)

    def test_rejected_late_master_retries_after_disappearance_and_replug(self):
        outputs = self.host.outputs
        outputs.pause()
        phones = AudioRoute('Xone K2', 'ALSA')
        outputs.cue.restore_settings(level=0.25, mix=0.5, route=phones, armed=False)
        master = self.engine.audio_devices.pop(0)
        self.assertIn('missing', '; '.join(outputs.resume()))
        catalog = self.engine.audio_devices.copy()
        with patch.object(cue, '_probe_devices', return_value=catalog), \
                patch.object(self.engine, 'request', wraps=self.engine.request) as attempts:
            catalog.append(master)  # Discoverable, but not yet openable by the owner.
            outputs.retry_pending()
            outputs.retry_pending()
            self.assertEqual(attempts.call_count, 2)
            self.assertEqual(self.engine.pairs, (None, (1, 2)))
            catalog.remove(master)
            outputs.retry_pending()
            self.assertEqual(attempts.call_count, 2)
            catalog.append(master)
            self.engine.audio_devices.append(master)
            outputs.retry_pending()
            self.assertEqual(outputs.master_name, 'Pi DAC')
            self.assertEqual(outputs.cue.snapshot().route, phones)
            self.assertFalse(outputs.cue.snapshot().armed)

    def test_distinct_saved_alsa_cards_cannot_collapse_onto_one_output(self):
        outputs = self.host.outputs
        outputs.pause()
        master = AudioRoute('USB (hw:1,0)', 'ALSA')
        phones = 'USB (hw:2,0)'
        self.engine.audio_devices[:] = [endpoint(2, phones)]
        self.engine.requests.clear()
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices):
            for channels in ((1, 2), (4, 3)):
                with self.subTest(channels=channels):
                    saved = AudioRoute(phones, 'ALSA', channels)
                    outputs.cue.restore_settings(level=0.25, mix=0.5, route=saved, armed=True)
                    self.assertIn('ambiguous', '; '.join(outputs.resume(master_override=master)))
                    outputs.retry_pending()
                    self.assertFalse(self.engine.running)
                    self.assertEqual(self.engine.requests, [])
                    self.assertEqual(outputs.master_preference, master)
                    self.assertEqual(outputs.cue.snapshot().preferred_route, saved)
                    self.assertIn('ambiguous', outputs.cue.snapshot().error)

            # Explicitly selecting the remaining card for cue must not allow
            # the next scan to add the pending master to it.
            outputs.start_cue(phones, (4, 3))
            outputs.retry_pending()
            self.assertEqual(self.engine.pairs, (None, (4, 3)))
            self.assertEqual(outputs.master_preference, master)

    def test_renumbered_shared_alsa_device_keeps_both_preferences_when_one_pair_is_unavailable(self):
        outputs = self.host.outputs
        old, new = 'USB (hw:1,0)', 'USB (hw:3,0)'
        self.engine.audio_devices[:] = [endpoint(3, new, outputs=2)]
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices):
            for master, phones in (((1, 2), (3, 4)), ((3, 4), (1, 2))):
                with self.subTest(master=master):
                    outputs.pause()
                    self.engine.audio_devices[0]['max_output_channels'] = 2
                    outputs.cue.restore_settings(level=0.25, mix=0.5, route=AudioRoute(old, 'ALSA', phones, 5),
                                                 armed=True)
                    errors = outputs.resume(master_override=AudioRoute(old, 'ALSA', master, 12))
                    self.assertIn('only 2', '; '.join(errors))
                    self.assertEqual(outputs.master_preference, AudioRoute(new, 'ALSA', master, 12))
                    self.assertEqual(outputs.cue.snapshot().preferred_route, AudioRoute(new, 'ALSA', phones, 5))
                    self.engine.audio_devices[0]['max_output_channels'] = 4
                    outputs.retry_pending()
                    self.assertEqual(self.engine.pairs, (master, phones))
                    self.assertEqual(self.engine.delays, {-2: 12, -1: 5})

    def test_stopped_shared_pairs_wait_for_unique_alsa_identity_and_reopen_together(self):
        old, new = 'USB (hw:1,0)', 'USB (hw:3,0)'
        outputs = self.host.outputs
        self.engine.audio_devices[:] = [endpoint(1, old)]
        outputs.start_master(old, (2, 1))
        outputs.start_cue(old, (4, 3), armed=False)
        self.engine.running = False
        self.engine.requests.clear()
        self.engine.audio_devices.append(endpoint(3, new))
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices):
            outputs.retry_pending()
            self.assertEqual(self.engine.requests, [])
            self.assertIsNone(outputs.master_name)
            self.assertIsNone(outputs.cue.snapshot().route)
            self.assertIn('ambiguous', outputs.cue.snapshot().error)
            self.engine.audio_devices.pop(0)
            outputs.retry_pending()
        self.assertEqual(self.engine.requests, ['start_audio'])
        self.assertEqual(self.engine.pairs, ((2, 1), (4, 3)))
        self.assertEqual(outputs.master_name, new)
        self.assertEqual(outputs.cue.snapshot().route, AudioRoute(new, 'ALSA', (4, 3)))
        self.assertFalse(outputs.cue.snapshot().armed)

    def test_stopped_cue_only_primary_follows_renumbered_alsa_endpoint(self):
        old, new = 'Phones (hw:1,0)', 'Phones (hw:3,0)'
        outputs = self.host.outputs
        outputs.stop_master()
        self.engine.audio_devices[:] = [endpoint(1, old)]
        outputs.start_cue(old, (4, 3))
        self.engine.running = False
        self.engine.requests.clear()
        self.engine.audio_devices[:] = [endpoint(3, new)]
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices):
            outputs.retry_pending()
        self.assertEqual(self.engine.requests, ['start_audio'])
        self.assertEqual(self.engine.audio_output_name, new)
        self.assertEqual(self.engine.pairs, (None, (4, 3)))
        self.assertEqual(outputs.cue.snapshot().preferred_route, AudioRoute(new, 'ALSA', (4, 3)))
        self.assertTrue(outputs.cue.snapshot().armed)

    def test_missing_master_promotes_surviving_secondary_then_rejoins_it(self):
        outputs = self.host.outputs
        outputs.start_cue('Xone K2', (4, 3))
        self.engine.running = False
        master = self.engine.audio_devices.pop(0)
        with patch.object(cue, '_probe_devices', return_value=self.engine.audio_devices):
            outputs.retry_pending()
            self.assertTrue(self.engine.running)
            self.assertEqual(self.engine.audio_output_name, 'Xone K2')
            self.assertEqual(self.engine.pairs, (None, (4, 3)))
            self.assertIsNone(outputs.cue._worker)
            self.assertTrue(outputs.cue.snapshot().armed)
            self.engine.audio_devices.append(master)
            outputs.retry_pending()
        self.assertEqual(outputs.master_name, 'Pi DAC')
        self.assertIsNotNone(outputs.cue._worker)
        self.assertEqual(outputs.cue.snapshot().route, AudioRoute('Xone K2', 'ALSA', (4, 3)))

    def test_failed_primary_recovery_does_not_reopen_a_running_secondary_cue(self):
        outputs = self.host.outputs
        outputs.start_cue('Xone K2')
        worker = outputs.cue._worker
        self.engine.running = False
        self.engine.requests.clear()
        # Discovery sees the master, but the owner cannot open it yet.
        catalog = self.engine.audio_devices.copy()
        master = self.engine.audio_devices.pop(0)
        with patch.object(cue, '_probe_devices', return_value=catalog):
            outputs.retry_pending()
            self.assertEqual(self.engine.requests, ['start_audio'])
            self.assertIs(outputs.cue._worker, worker)
            self.engine.audio_devices.append(master)
            outputs.retry_pending()
        self.assertEqual(outputs.master_name, 'Pi DAC')
        self.assertIs(outputs.cue._worker, worker)
        self.assertEqual(outputs.cue.snapshot().route, AudioRoute('Xone K2', 'ALSA'))

    def test_renumbered_alsa_master_restores_and_late_cue_recovers_without_restarting_it(self):
        dac = 'RPi DAC Pro: Raspberry Pi DAC Pro HiFi pcm512x-hifi-0 (hw:0,0)'
        phones = 'XONE:K2: USB Audio (hw:2,0)'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            path.write_text(json.dumps({
                'version': SESSION_VERSION,
                'connections': {'audio_output': saved_route(dac.replace('hw:0,0', 'hw:2,0'))},
                'headphone_cue': {'device': saved_route(phones.replace('hw:2,0', 'hw:1,0'), (4, 3)),
                                  'armed': True},
            }))
            engine = MasterOwner()
            engine.audio_devices[:] = [endpoint(0, dac, outputs=2), endpoint(1, 'default')]
            with self.assertLogs('vcpi.sessions.persistence', level='WARNING') as logs:
                restored = self.boot(path, engine)
            self.assertNotIn('audio master:', '\n'.join(logs.output))
            self.assertEqual(restored.outputs.master_name, dac)
            self.assertIsNone(restored.outputs.cue.snapshot().route)

            engine.audio_devices.append(endpoint(2, phones))
            with patch.object(cue, '_probe_devices', return_value=engine.audio_devices) as probe:
                restored.outputs.retry_pending()
                restored.outputs.retry_pending()
            probe.assert_called_once()
            self.assertEqual(restored.outputs.cue.snapshot().route, AudioRoute(phones, 'ALSA', (4, 3)))
            self.assertEqual(engine.requests, ['start_audio'])
            restored.save_session()
            saved = json.loads(path.read_text())
            self.assertEqual(saved['connections']['audio_output'], saved_route(dac))
            self.assertEqual(saved['headphone_cue']['device'], saved_route(phones, (4, 3)))

    def test_k2_phones_shift_adjusts_headphones_and_keeps_all_strip_eq(self):
        self.engine.enqueue_track_change = Mock()
        self.engine.tracks[3] = InstrumentTrack("Synth", "", None, source_type="pd", generation=4)
        k2 = self.host.midi.xonek2
        k2.on_midi(([0x9E, 27, 127], 0))  # Tap P for Phones Shift.
        k2.on_midi(([0x8E, 27, 127], 0))
        k2.on_midi(([0xBE, 20, 1], 0))  # Turning in Phones Shift can't open the cue device.
        self.assertIn('closed', self.cue_status())
        self.assertEqual(self.host.track_focus.snapshot()[0], 0)
        self.host.outputs.start_cue('Xone K2')

        for cc, value in ((7, 127), (11, 0), (15, 64)):
            k2.on_midi(([0xBE, cc, value], 0))
        self.assertEqual(self.engine.enqueue_track_change.call_args_list, [
            call(3, generation=4, eq_high=6.0), call(3, generation=4, eq_mid=-24.0),
            call(3, generation=4, eq_low=0.0),
        ])
        self.assertIn('on: track 1 (post-EQ, pre-fader) | level=0.1 | mix=0', self.cue_status())

        for cc, value in ((20, 5), (21, 10)):
            k2.on_midi(([0xBE, cc, value], 0))
        self.engine.enqueue_cue.assert_called_with(0, 0.2, 0.5)
        self.engine.enqueue_cue.reset_mock()
        self.engine.tracks[0] = InstrumentTrack("Deck", "", None, source_type="deck", generation=3)
        self.engine.enqueue_deck_command = Mock()
        for note in (13, 27, 13, 27):  # Reset only works unshifted; neither button toggles cue.
            k2.on_midi(([0x9E, note, 127], 0))
            k2.on_midi(([0x8E, note, 127], 0))
        self.engine.enqueue_cue.assert_not_called()
        self.assertIn('on: track 1 (post-EQ, pre-fader) + master mix | level=0.2 | mix=0.5', self.cue_status())
        for cc, value in ((20, 64), (21, 63)):
            k2.on_midi(([0xBE, cc, value], 0))  # Two's complement: -64 and +63.
        self.engine.enqueue_cue.assert_called_with(0, 0, 1)

        self.engine.enqueue_cue.reset_mock()
        k2.close_input()  # Closing the input resets the latched mode.
        k2.on_midi(([0xBE, 20, 1], 0))
        k2.on_midi(([0xBE, 20, 126], 0))  # Turn two detents in the other direction.
        self.assertEqual(self.host.track_focus.snapshot()[0], 0)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "phase_reset", generation=3), call(0, "jog", (1, 1), generation=3),
            call(0, "jog", (-2, 1), generation=3),
        ])
        self.engine.enqueue_cue.assert_not_called()

    def test_bad_pair_does_not_replace_open_preview(self):
        self.command('set cue .out "Xone K2" 1 2')
        for selector in ('"Pi DAC" 1 3', '"Xone K2" 2 2', '"Xone K2" 0 2',
                         '"Xone K2" 1 5', 'unknown 1 2'):
            with self.subTest(selector=selector):
                self.assertIn('Error:', self.command('set cue .out ' + selector))
                self.assertIn('Xone K2 (ALSA) ch 1 2 | on: track 1', self.cue_status())
        self.assertEqual(self.engine.requests, [])

    def test_isolated_directional_refresh_exposes_names_after_replug(self):
        with patch.object(cue, '_probe_child', _replugged_probe):
            listing = self.command('audio output')
            inputs = self.command('audio input')
        self.assertIn('Replugged K2', listing)
        self.assertNotIn('Mic Only', listing)
        self.assertIn('Mic Only', inputs)
        self.assertNotIn('Pi DAC', inputs)
        self.command('set cue .out "Replugged K2" 2 4')
        self.assertIn('Replugged K2 (ALSA) ch 2 4', self.cue_status())
        self.assertEqual(self.engine.audio_devices[0]['name'], 'Pi DAC')
        self.assertEqual(self.engine.requests, [])

    def test_backend_qualification_survives_other_backend_disappearing(self):
        studio = endpoint(10, 'Studio')
        other = dict(endpoint(11, 'Studio'), hostapi_name='Other backend')
        self.engine.audio_devices.extend((studio, other))
        self.assertIn('ambiguous', self.command('set master .out Studio 1 2'))
        self.assertEqual(self.host.outputs.master_route, AudioRoute('Pi DAC', 'ALSA'))
        self.assertIn('.out = ALSA::Studio 2 1', self.command('set master .out ALSA::Studio 2 1'))
        self.engine.audio_devices.remove(other)
        self.assertIn('.out = ALSA::Studio 2 1', self.command('set master .out ALSA::Studio 2 1'))

    def test_master_stop_keeps_distinct_cue_and_releases_secondary_worker(self):
        self.host.outputs.start_cue('Xone K2', (4, 3))
        pid = self.host.outputs.cue._worker.process.pid
        self.host.outputs.stop_master()
        self.assertIsNone(self.host.outputs.master_route)
        self.assertEqual(self.engine.audio_output_name, 'Xone K2')
        self.assertIn('Xone K2 (ALSA) ch 4 3 | on: track 1', self.cue_status())
        self.assertEqual(self.engine.pairs, (None, (4, 3)))
        self.assertIsNone(self.engine.buffer)
        self.assertNotIn(pid, [p.pid for p in mp.active_children()])
        self.host.outputs.start_master('Pi DAC')
        self.assertEqual(self.engine.audio_output_name, 'Pi DAC')
        self.assertIn('Xone K2 (ALSA) ch 4 3 | on: track 1', self.cue_status())
        self.host.outputs.stop_cue()
        self.assertIn('closed', self.cue_status())
        self.assertEqual(self.engine.pairs, ((1, 2), None))

    def test_one_endpoint_shares_pairs_and_stops_either_role_in_place(self):
        self.command('set cue .out "Pi DAC" 4 3')
        self.assertIn('Pi DAC (ALSA) ch 4 3', self.cue_status())
        self.assertEqual(self.engine.pairs, ((1, 2), (4, 3)))
        self.assertIsNone(self.engine.buffer)
        self.assertIsNone(self.host.outputs.cue._worker)
        self.command('set master .out off')
        self.assertEqual(self.engine.pairs, (None, (4, 3)))
        self.assertTrue(self.engine.running)
        self.command('set master .out "Pi DAC" 1 2')
        self.command('set cue .out off')
        self.assertEqual(self.engine.pairs, ((1, 2), None))
        self.command('set master .out off')
        self.assertFalse(self.engine.running)

    def test_driver_start_failure_is_bounded_and_leaves_master_running(self):
        self.assertIn('device is busy', self.command('set cue .out "Busy K2" 1 2'))
        with patch.object(cue, '_START_TIMEOUT', 0.5):
            self.assertIn('did not start in time', self.command('set cue .out "Wedged open" 1 2'))
        self.assertIsNone(self.engine.buffer)
        self.assertTrue(self.engine.running)
        self.assertIn('closed', self.cue_status())
        self.assertEqual(self.engine.requests, [])

    def test_stalled_worker_is_closed_without_affecting_master(self):
        with patch.object(cue, '_STALL_TIMEOUT', 1.0):
            self.host.outputs.start_cue('Stalled K2')
        pid = self.host.outputs.cue._worker.process.pid
        self.engine.enqueue_cue.assert_called_once_with(0, 0.1, 0)
        self.assertTrue(self.engine.cue_detached.wait(6), 'watchdog did not detach the cue')
        self.assertIn('callbacks stalled', self.cue_status())
        self.assertIsNone(self.engine.buffer)
        self.assertNotIn(pid, [p.pid for p in mp.active_children()])
        self.assertTrue(self.engine.running)
        self.assertEqual(self.engine.requests, [])

    def test_failed_focus_enqueue_silences_sink_and_disconnected_device_is_reported(self):
        for device, reason in (('Xone K2', 'queue full'), ('Unplugged K2', 'disconnected')):
            self.host.outputs.start_cue(device)
            if device == 'Xone K2':
                self.engine.enqueue_cue.side_effect = BufferError('queue full')
                self.host.track_focus.select(1)
            self.assertTrue(self.engine.cue_detached.wait(5))
            self.assertIn(reason, self.cue_status())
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
