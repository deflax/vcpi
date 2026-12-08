"""MIDI selectors must identify one port, not an enumeration slot or pattern."""

from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from vcpi.commands.context import CommandContext
from vcpi.commands.devices import midi
from vcpi.host import VcpiCore


class MidiIdentityTests(unittest.TestCase):
    def setUp(self):
        self.names = []
        self.opened = []
        names, opened = self.names, self.opened

        class MidiIn:
            def get_port_count(self):
                return len(names)

            def get_port_name(self, index):
                return names[index]

            def open_port(self, index):
                opened.append(names[index])

            def get_message(self):
                return None

            def close_port(self):
                pass

            def delete(self):
                pass

        self.enterContext(patch('vcpi.midi.HAS_RTMIDI', True))
        self.enterContext(patch('vcpi.midi.rtmidi', SimpleNamespace(MidiIn=MidiIn)))
        self.host = VcpiCore.__new__(VcpiCore)
        self.host._controller_lock = RLock()
        self.host.midi_inputs = []
        self.host.engine = None
        self.host.beatstep = self.host.xonek2 = SimpleNamespace(input_port_name=None)

    def tearDown(self):
        for port in self.host.midi_inputs:
            port.close()

    def command(self, args):
        lines = []
        midi(CommandContext(self.host, lines.append), args)
        return '\n'.join(lines)

    def test_numeric_and_reserved_names_select_real_endpoints_and_stop_after_unplug(self):
        self.names[:] = ['Other', '0', 'stop']
        self.command('generic 0')
        self.command('generic "stop"')
        self.assertEqual(self.opened, ['0', 'stop'])
        self.assertEqual(self.host.midi_input_names, ['0', 'stop'])
        self.names.clear()
        self.command('generic stop 0')
        self.assertEqual(self.host.midi_input_names, ['stop'])
        self.command('generic stop stop')
        self.assertFalse(self.host.midi_inputs)

    def test_rejects_duplicate_partial_and_glob_names_without_opening_a_port(self):
        self.names[:] = ['Studio Keys', 'Studio Keys', 'Drums']
        self.assertIn('ambiguous', self.command('input').lower())
        for selector in ('"Studio Keys"', 'Studio', 'drums', '"D*"', '2'):
            with self.subTest(selector=selector):
                self.assertIn('Error:', self.command('generic ' + selector))
        self.assertFalse(self.opened)

    def test_only_restore_can_follow_a_unique_alsa_client_change(self):
        self.names[:] = ['Keys 31:0', 'Keys 31:1']
        self.assertIn('Error:', self.command('generic "Keys 20:1"'))
        self.host.open_midi_input('Keys 20:1', restoring=True)
        self.assertEqual(self.opened, ['Keys 31:1'])
        self.host.close_midi_input('Keys 31:1')
        # Even an exact old address can have been reassigned to the other box.
        self.names.append('Keys 20:1')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.host.open_midi_input('Keys 20:1', restoring=True)
        self.assertEqual(self.opened, ['Keys 31:1'])
