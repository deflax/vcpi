"""Endpoint identity resolution must never substitute another device."""

import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vcpi.audio.routes import AudioRoute, directional_catalog, resolve_input, resolve_output
from vcpi.commands.audio_setup import audio_setup_request
from vcpi.host import VcpiCore
from vcpi.models import InstrumentTrack, NUM_TRACKS


def endpoint(name, backend, index, outputs=4):
    return dict(name=name, hostapi_name=backend, index=index,
                max_input_channels=1, max_output_channels=outputs)


class AudioIdentityTests(unittest.TestCase):
    def test_qualified_selector_still_opens_when_other_backend_disappears(self):
        interface = endpoint('USB', 'ALSA', 8)
        devices = directional_catalog([interface, endpoint('USB', 'JACK', 1)], 'output')
        selector = devices[0]['selector']
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            resolve_output(devices, 'USB', (4, 2))
        after_replug = directional_catalog([dict(interface, index=1)], 'output')
        self.assertEqual(resolve_output(after_replug, selector, (4, 2)),
                         AudioRoute('USB', 'ALSA', (4, 2)))

    def test_indistinguishable_backend_duplicates_cannot_be_restored_by_old_index(self):
        first = endpoint('USB', 'ALSA', 2)
        route = resolve_output(directional_catalog([first], 'output'), 'USB', (2, 1))
        devices = directional_catalog([dict(first, index=3), first], 'output')
        self.assertIsNone(devices[0]['selector'])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            resolve_output(devices, AudioRoute.from_saved(route.saved()), route.channels)

    def test_calibration_follows_renumbering_but_not_another_pair_or_input(self):
        route = AudioRoute('USB (hw:1,0)', 'ALSA', (2, 1), delay_ms=12.25)
        devices = [dict(endpoint('USB (hw:3,0)', 'ALSA', 1), max_input_channels=2)]
        restored = AudioRoute.from_saved(route.saved())
        self.assertEqual(resolve_output(devices, restored, (2, 1)).delay_ms, 12.25)
        self.assertEqual(resolve_output(devices, restored, (1, 2)).delay_ms, 0)
        self.assertEqual(resolve_input(devices, restored, (2, 1)).delay_ms, 0)
        with self.assertRaises(ValueError):
            AudioRoute.from_saved(route.saved(), is_input=True)
        for value in (True, None, '10', -0.5, 1001, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AudioRoute.from_saved(dict(route.saved(), delay_ms=value))

    def test_saved_route_does_not_match_another_device_or_backend_at_the_old_card_number(self):
        route = AudioRoute('USB Audio (hw:1,0)', 'ALSA')
        for name, backend in (('Different DAC (hw:1,0)', 'ALSA'),
                              ('USB Audio (hw:1,1)', 'ALSA'),
                              ('USB Audio (hw:1,0)', 'JACK')):
            with self.subTest(name=name, backend=backend), self.assertRaisesRegex(ValueError, 'missing'):
                resolve_output([endpoint(name, backend, 1)], route, route.channels)

    def test_non_alsa_routes_keep_exact_names_even_if_they_look_like_alsa_hardware(self):
        route = AudioRoute('USB Audio (hw:1,0)', 'JACK')
        with self.assertRaisesRegex(ValueError, 'missing'):
            resolve_output([endpoint('USB Audio (hw:2,0)', 'JACK', 1)], route, route.channels)

    def test_saved_route_rejects_lookalike_alsa_cards_even_at_the_old_address(self):
        old = 'USB Audio (hw:1,0)'
        current = 'USB Audio (hw:2,0)'
        devices = [endpoint(old, 'ALSA', 5), endpoint(current, 'ALSA', 6)]
        route = AudioRoute(old, 'ALSA')
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            resolve_output(devices, route, route.channels)
        # An explicit selection in the current catalog still knows which to open.
        self.assertEqual(resolve_output(devices, current, route.channels), AudioRoute(current, 'ALSA'))

    def test_real_name_wins_over_a_colliding_qualified_selector(self):
        devices = directional_catalog([endpoint('USB', 'ALSA', 1), endpoint('USB', 'JACK', 2),
                                       endpoint('ALSA::USB', 'Test', 3)], 'output')
        self.assertIsNone(devices[0]['selector'])
        self.assertEqual(resolve_output(devices, 'ALSA::USB', (1, 2)).hostapi_name, 'Test')
        self.assertEqual(resolve_output(devices, 'JACK::USB', (1, 2)).hostapi_name, 'JACK')


class RouteReplacementTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock(running=False, output_channels=0, tracks=[None] * NUM_TRACKS,
                           audio_devices=[endpoint('USB', 'ALSA', 5), endpoint('DAC', 'ALSA', 2)])
        self.available = {'USB'}
        self.active = None
        self.delays = {}

        def request(operation, **arguments):
            if operation in ('start_audio', 'set_output_channels'):
                if operation == 'set_output_channels':
                    return
                # The driver closes its previous stream before trying the new
                # one: simply putting the old route back in the cache is wrong.
                self.engine.running = False
                self.active = None
                name = arguments['output_device']['name']
                if name not in self.available:
                    raise ValueError(f'{name} unavailable')
                self.engine.running = True
                pairs = [arguments['master_channels'], arguments['cue_channels'],
                         *arguments.get('direct_channels', {}).values()]
                self.engine.output_channels = max((max(pair) for pair in pairs if pair), default=2)
                self.active = name
            elif operation == 'stop_audio':
                self.engine.running = False
                self.active = None
            elif operation == 'set_output_delays':
                self.delays = arguments['delays']
            elif operation in ('attach_output_buses', 'set_track_input'):
                pass  # The device edge is simulated in this fixture.
            else:
                self.fail(f'unexpected device operation: {operation}')

        self.engine.request.side_effect = request
        with patch('vcpi.host.RemoteAudioEngine', return_value=self.engine):
            self.host = VcpiCore()
        self.addCleanup(self.host.shutdown, save=False)
        self.host.outputs.start_master('USB', (2, 1))

    def test_failed_open_reopens_previous_role_and_channel_order(self):
        with self.assertRaisesRegex(ValueError, 'DAC unavailable'):
            self.host.outputs.start_master('DAC')
        self.assertEqual(self.active, 'USB')
        self.assertEqual(self.host.outputs.master_route, AudioRoute('USB', 'ALSA', (2, 1)))

    def test_live_calibration_is_independent_for_all_pairs_and_clears_on_reassignment(self):
        outputs = self.host.outputs
        self.engine.audio_devices[0]['max_output_channels'] = 6
        outputs.set_output(15, 'USB', (3, 4))
        outputs.start_cue('USB', (5, 6), armed=False)
        self.engine.request.reset_mock()
        outputs.set_output_delay('master', 7.5)
        outputs.set_output_delay(15, 1000)
        outputs.set_output_delay('cue', 20)
        self.assertEqual(self.delays, {-2: 7.5, 15: 1000, -1: 20})
        self.assertFalse(outputs.cue.snapshot().armed)
        self.assertEqual([call.args[0] for call in self.engine.request.call_args_list],
                         ['set_output_delays'] * 3)
        outputs.set_output(15, 'ALSA::USB', (3, 4))
        self.assertEqual(outputs.output_preference(15).delay_ms, 1000)
        outputs.set_output(15, 'USB', (4, 3))
        self.assertEqual(self.delays, {-2: 7.5, -1: 20})
        self.assertEqual(outputs.output_preference(15).delay_ms, 0)
        outputs.stop_cue()
        self.assertEqual(self.delays, {-2: 7.5})
        outputs.set_output_delay('master', 0)
        self.assertEqual(self.delays, {})

    def test_failed_delay_or_device_change_keeps_old_master_calibration(self):
        outputs = self.host.outputs
        outputs.set_output_delay('master', 3)
        with patch.object(self.engine, 'request', side_effect=RuntimeError('owner refused')):
            with self.assertRaisesRegex(RuntimeError, 'owner refused'):
                outputs.set_output_delay('master', 42)
        self.assertEqual(outputs.master_route.delay_ms, 3)
        self.assertEqual(outputs.master_preference.delay_ms, 3)
        with self.assertRaisesRegex(ValueError, 'DAC unavailable'):
            outputs.start_master('DAC', (2, 1))
        self.assertEqual(self.delays, {-2: 3})
        self.assertEqual(outputs.master_route.delay_ms, 3)
        self.available.add('DAC')
        outputs.start_master('DAC', (2, 1))
        self.assertEqual(self.delays, {})
        self.assertEqual(outputs.master_route.delay_ms, 0)

    def test_renumbered_direct_pair_keeps_its_calibration_while_waiting_for_more_channels(self):
        outputs = self.host.outputs
        old, new = 'USB (hw:1,0)', 'USB (hw:3,0)'
        outputs.pause()
        outputs.master_preference = AudioRoute(old, 'ALSA', (2, 1), 2)
        outputs.direct_preferences[0] = AudioRoute(old, 'ALSA', (3, 4), 8)
        self.engine.audio_devices = [endpoint(new, 'ALSA', 5, outputs=2)]
        self.available.add(new)
        self.engine.failure = None
        self.assertIn('only 2', '; '.join(outputs.resume()))
        self.assertEqual(self.delays, {-2: 2})
        self.assertEqual(outputs.output_preference(0), AudioRoute(new, 'ALSA', (3, 4), 8))
        outputs.set_output_delay(0, 9.5)
        self.assertEqual(self.delays, {-2: 2})
        with patch('vcpi.audio.cue._probe_devices', return_value=[endpoint(new, 'ALSA', 5)]):
            outputs.retry_pending()
        self.assertTrue(outputs.direct_is_active(0))
        self.assertEqual(self.delays, {-2: 2, 0: 9.5})

    def test_device_recovery_reopens_a_stopped_master_with_its_existing_route(self):
        self.engine.running = False  # A master edit stopped playback and failed to reopen it.
        self.engine.failure = None
        self.active = None
        with patch('vcpi.audio.cue._probe_devices', return_value=self.engine.audio_devices) as probe:
            self.host.outputs.retry_pending()
            self.host.outputs.retry_pending()
        self.assertTrue(self.engine.running)
        self.assertEqual(self.active, 'USB')
        self.assertEqual(self.engine.request.call_args.kwargs['master_channels'], (2, 1))
        probe.assert_called_once()

    def test_device_recovery_does_not_retire_master_during_effect_edits(self):
        self.engine.failure = None
        expected = AudioRoute('USB', 'ALSA', (2, 1))
        outputs = self.host.outputs
        for operation, edit in (('load_effect', lambda: self.host.load_effect('plugin.vst3')),
                                ('remove_effect', lambda: self.host.remove_effect(None, 0))):
            with self.subTest(operation=operation):
                paused, resume = threading.Event(), threading.Event()

                def request(op, **arguments):
                    if op != operation:
                        self.fail(f'unexpected device operation: {op}')
                    self.engine.running = False
                    paused.set()
                    resume.wait(2)
                    self.engine.running = True

                self.engine.request.side_effect = request
                worker = threading.Thread(target=edit)
                worker.start()
                try:
                    self.assertTrue(paused.wait(2))
                    with patch('vcpi.audio.cue._probe_devices', return_value=[]):
                        if outputs.transaction.acquire(blocking=False):
                            try:
                                outputs.retry_pending()
                            finally:
                                outputs.transaction.release()
                finally:
                    resume.set()
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                outputs.retry_pending()
                self.assertEqual(outputs.master_route, expected)

    def test_failed_renumbered_master_recovery_never_rolls_back_to_stale_address(self):
        old, new = 'USB (hw:1,0)', 'USB (hw:3,0)'
        self.engine.audio_devices.append(endpoint(old, 'ALSA', 8))
        self.available.add(old)
        outputs = self.host.outputs
        outputs.start_master(old, (2, 1))
        self.engine.running = False
        self.engine.failure = None
        self.engine.request.reset_mock()
        with patch('vcpi.audio.cue._probe_devices', return_value=[endpoint(new, 'ALSA', 4)]):
            outputs.retry_pending()  # The current address is still busy.
            self.assertFalse(self.engine.running)
            self.engine.request.assert_called_once_with(
                'start_audio', output_device=AudioRoute(new, 'ALSA').endpoint,
                master_channels=(2, 1), cue_channels=None)
            self.available.add(new)
            outputs.retry_pending()
        self.assertEqual(self.active, new)
        self.assertEqual(outputs.preferred_master_route, AudioRoute(new, 'ALSA', (2, 1)))

    def test_failed_rollback_retains_saved_identity_but_not_an_active_master(self):
        self.available.clear()
        with self.assertLogs('vcpi.audio.outputs', level='ERROR'), self.assertRaises(ValueError):
            self.host.outputs.start_master('DAC')
        self.assertIsNone(self.active)
        self.assertIsNone(self.host.outputs.master_route)
        self.assertEqual(self.host.outputs.preferred_master_route, AudioRoute('USB', 'ALSA', (2, 1)))

    def test_two_direct_pairs_survive_turning_off_hardware_master(self):
        outputs = self.host.outputs
        self.engine.audio_devices[0]['max_output_channels'] = 8
        outputs.start_master('USB', (7, 8))
        outputs.set_output(0, 'USB', (1, 2))
        outputs.set_output(1, 'USB', (3, 4))
        self.engine.request.reset_mock()
        outputs.set_output('master', None)
        self.engine.request.assert_called_once_with(
            'set_output_channels', master_channels=None, cue_channels=None,
            direct_channels={0: (1, 2), 1: (3, 4)})
        self.assertIsNone(outputs.master_name)
        self.assertTrue(outputs.direct_is_active(0))
        self.assertTrue(outputs.direct_is_active(1))

        with self.assertRaisesRegex(ValueError, 'overlap'):
            outputs.set_output(1, 'USB', (2, 4))
        self.assertEqual(outputs.output_preference(1).channels, (3, 4))
        self.assertEqual(self.engine.request.call_count, 1)

    def test_disconnected_secondary_master_does_not_restart_the_direct_clock(self):
        outputs = self.host.outputs
        self.available.add('DAC')
        outputs.start_master('DAC')
        self.engine.failure = None
        with patch('vcpi.audio.outputs._DeviceSink') as worker_class:
            worker = worker_class.return_value
            worker.error = None
            worker.capture_routes = {}

            def open_sink(engine, directory, routes, paths):
                worker.routes = routes
                worker.paths = paths
                worker.close.side_effect = directory.cleanup
                return worker

            worker_class.side_effect = open_sink
            outputs.set_output(0, 'USB', (3, 4))
            self.assertEqual(self.active, 'USB')
            self.assertEqual(outputs.master_name, 'DAC')
            outputs.set_output_delay('master', 5)
            outputs.set_output_delay(0, 10)
            outputs.set_output(0, 'USB', (4, 3))
            self.assertEqual(self.delays, {-2: 5})
            worker.close.assert_not_called()

            worker.error = 'device disconnected'
            self.engine.audio_devices = [endpoint('USB', 'ALSA', 5)]
            self.engine.request.reset_mock()
            with patch('vcpi.audio.cue._probe_devices', return_value=self.engine.audio_devices):
                outputs.retry_pending()
            worker.close.assert_called_once()
            self.assertEqual(self.active, 'USB')
            self.assertTrue(outputs.direct_is_active(0))
            self.assertIsNone(outputs.master_name)
            self.assertEqual(outputs.output_preference('master').name, 'DAC')
            self.assertEqual(self.delays, {})
            self.assertEqual(outputs.master_preference.delay_ms, 5)
            self.assertEqual([call.args[0] for call in self.engine.request.call_args_list],
                             ['attach_output_buses', 'set_output_delays'])

    def test_saved_input_waits_for_a_source_and_shares_its_playback_device(self):
        outputs = self.host.outputs
        self.engine.audio_devices[0]["max_input_channels"] = 12
        self.engine.sample_rate = 44100
        self.engine.buffer_size = 64
        self.engine.failure = None
        self.engine.request.reset_mock()
        outputs.set_input(0, "USB", (12, 9))
        self.assertIn("waiting for", outputs.input_status(0, running=True))
        self.assertEqual(outputs.input_preference(0).channels, (12, 9))
        self.engine.request.assert_not_called()

        self.engine.tracks[0] = InstrumentTrack("Synth", "", SimpleNamespace(input_channels=2),
                                                source_type="pd")
        with patch("vcpi.audio.cue._probe_devices", return_value=self.engine.audio_devices):
            outputs.retry_pending()
        self.assertEqual(outputs.input_status(0, running=True), "feeding source plugin")
        self.assertEqual([request.args[0] for request in self.engine.request.call_args_list],
                         ["start_audio", "set_track_input"])
        start, attach = self.engine.request.call_args_list
        self.assertEqual(start.kwargs["output_device"], outputs.master_route.endpoint)
        self.assertEqual(start.kwargs["capture_paths"], [(attach.kwargs["path"], (12, 9))])

        outputs.set_input(0, None)
        self.assertIsNone(outputs.input_preference(0))
        self.assertEqual(outputs.master_name, "USB")
        self.engine.request.assert_called_with("set_track_input", track_index=0, path=None)

    def test_loop_capture_is_ready_without_source_plugin_inputs(self):
        outputs = self.host.outputs
        self.engine.audio_devices[0]["max_input_channels"] = 4
        self.engine.buffer_size = 64
        self.engine.tracks[0] = InstrumentTrack("Loop", "", SimpleNamespace(input_channels=0),
                                                source_type="loop")
        outputs.set_input(0, "USB", (4, 3))
        path = outputs.loop_capture_path(0)
        self.assertIsNotNone(path)
        self.assertEqual(outputs.input_status(0, running=True), "ready for loop recording")
        self.assertIn([(path, (4, 3))], [request.kwargs.get("capture_paths")
                                         for request in self.engine.request.call_args_list])
        outputs.set_input(0, None)
        self.assertIsNone(outputs.loop_capture_path(0))

    def test_setup_lists_only_loaded_outputs_and_eligible_inputs(self):
        plugin = SimpleNamespace(input_channels=2)
        self.engine.tracks[1] = InstrumentTrack("Synth", "", plugin, source_type="pd")
        self.engine.tracks[2] = InstrumentTrack("Deck", "", None, source_type="deck")
        self.engine.tracks[15] = InstrumentTrack("Loop", "", None, source_type="loop")

        self.assertEqual(audio_setup_request(self.host, "{}")["targets"], [
            ("output", "master"), ("output", "cue"), ("output", 2), ("input", 2),
            ("output", 3), ("output", 16), ("input", 16),
        ])

        # A controller or another shell can replace a track while its form is open.
        self.engine.tracks[1] = None
        request = {"target": 2, "selector": "USB", "channels": [1, 2]}
        for direction in ("input", "output"):
            with self.subTest(direction=direction), self.assertRaisesRegex(ValueError, "Track 2 is empty"):
                audio_setup_request(self.host, json.dumps({**request, "direction": direction}))
        self.assertIsNone(self.host.outputs.input_preference(1))
        self.assertIsNone(self.host.outputs.output_preference(1))
