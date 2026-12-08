"""Endpoint identity resolution must never substitute another device."""

import unittest
from unittest.mock import Mock, patch

from vcpi.audio.routes import AudioRoute, directional_catalog, resolve_output
from vcpi.host import VcpiCore
from vcpi.models import NUM_TRACKS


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

        def request(operation, **arguments):
            if operation == 'start_audio':
                # The driver closes its previous stream before trying the new
                # one: simply putting the old route back in the cache is wrong.
                self.engine.running = False
                self.active = None
                name = arguments['output_device']['name']
                if name not in self.available:
                    raise ValueError(f'{name} unavailable')
                self.engine.running = True
                self.engine.output_channels = max(arguments['master_channels'])
                self.active = name
            else:
                self.fail(f'unexpected device operation: {operation}')

        self.engine.request.side_effect = request
        with patch('vcpi.host.RemoteAudioEngine', return_value=self.engine):
            self.host = VcpiCore()
        self.addCleanup(self.host.shutdown, save=False)
        self.host.start_audio('USB', (2, 1))

    def test_failed_open_reopens_previous_role_and_channel_order(self):
        with self.assertRaisesRegex(ValueError, 'DAC unavailable'):
            self.host.start_audio('DAC')
        self.assertEqual(self.active, 'USB')
        self.assertEqual(self.host.master_route, AudioRoute('USB', 'ALSA', (2, 1)))

    def test_failed_rollback_retains_saved_identity_but_not_an_active_master(self):
        self.available.clear()
        with self.assertLogs('vcpi.host', level='ERROR'), self.assertRaises(ValueError):
            self.host.start_audio('DAC')
        self.assertIsNone(self.active)
        self.assertIsNone(self.host.master_route)
        self.assertEqual(self.host.preferred_master_route, AudioRoute('USB', 'ALSA', (2, 1)))
