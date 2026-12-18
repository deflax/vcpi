"""Sample-exact recording and four-bar WAV alignment without an audio device."""
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np

from vcpi.audio.backend import require_native


class LoopCaptureTests(unittest.TestCase):
    rate, frames = 44100, 64

    def setUp(self):
        self.native = require_native()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def capture(self):
        path = str(self.root / "input.mmap")
        writer = self.native.CueBuffer(path, self.frames, True)
        device = self.native.MultiOutput([], self.rate, self.frames, capture=[(writer, (3, 1))])
        self.addCleanup(device.stop)
        return device, self.native.CueBuffer(path, self.frames, False)

    def test_skip_at_live_head_and_read_partial_blocks_across_wrap(self):
        device, reader = self.capture()
        blocks = np.arange(10 * self.frames * 3, dtype=np.float32).reshape(10, self.frames, 3) / 4096
        for block in blocks[:6]:
            device.capture_block(block)
        reader.begin_recording(skip_frames=self.frames + 5)
        output = np.full((3 * self.frames, 2), -1, dtype=np.float32)
        device.capture_block(blocks[6])
        self.assertEqual(reader.read_recording(output), 0)
        device.capture_block(blocks[7])
        self.assertEqual(reader.read_recording(output[:11]), 11)
        for block in blocks[8:]:
            device.capture_block(block)
        self.assertEqual(reader.read_recording(output[11:]), len(output) - 16)
        self.assertEqual(reader.read_recording(output), 0)
        expected = blocks[7:].reshape(-1, 3)[5:, [2, 0]]
        np.testing.assert_array_equal(output[:-5], expected)
        np.testing.assert_array_equal(output[-5:], -1)

    def test_reset_and_overrun_invalidate_take_until_rearmed(self):
        device, reader = self.capture()
        output = np.empty((self.frames, 2), np.float32)
        block = np.full((self.frames, 3), 0.125, np.float32)
        reader.begin_recording()
        device.stop()  # Even a reset at the same head, with no samples yet.
        with self.assertRaisesRegex(RuntimeError, "reset"):
            reader.read_recording(output)
        reader.begin_recording()
        for _ in range(9):
            device.capture_block(block)
        with self.assertRaisesRegex(RuntimeError, "overrun"):
            reader.read_recording(output)
        reader.begin_recording()
        device.capture_block(block)
        self.assertEqual(reader.read_recording(output), self.frames)
        np.testing.assert_array_equal(output, 0.125)

    def test_reject_implicit_output_copies_without_consuming_input(self):
        device, reader = self.capture()
        with self.assertRaises(ValueError):
            reader.begin_recording(-1)
        reader.begin_recording()
        device.capture_block(np.full((self.frames, 3), 0.5, np.float32))
        output = np.empty((self.frames, 2), np.float32)
        for invalid in (output[::2], np.empty(output.shape, np.float64), output.ravel()):
            with self.assertRaises((TypeError, ValueError)):
                reader.read_recording(invalid)
        self.assertEqual(reader.read_recording(output), self.frames)
        np.testing.assert_array_equal(output, 0.5)

    def test_rotate_at_repeated_beat_not_louder_pickup_and_keep_every_frame(self):
        period = self.rate * 60 / 127
        audio = np.zeros((round(16 * period), 2), np.float32)
        audio[103] = (1, -0.5)
        first = 3547
        for beat in range(16):
            i = first + round(beat * period)
            audio[i:i + 30] = (0.125, -0.125)
        audio[-1] = (0.01, 0.02)
        path = self.root / "take.tmp"
        audio.flags.writeable = False
        self.assertEqual(self.native.save_loop(str(path), audio, self.rate, 127), first)
        wav = path.read_bytes()
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(struct.unpack_from("<I", wav, 4)[0], len(wav) - 8)
        self.assertEqual(wav[8:16], b"WAVEfmt ")
        self.assertEqual(struct.unpack_from("<HHI", wav, 20), (3, 2, self.rate))
        data = wav.index(b"data", 36)
        self.assertEqual(struct.unpack_from("<I", wav, data + 4)[0], audio.nbytes)
        saved = np.frombuffer(wav, "<f4", offset=data + 8).reshape(-1, 2)
        np.testing.assert_array_equal(saved, np.roll(audio, -first, axis=0))

    def test_no_grid_for_silence_or_isolated_attack_and_no_overwrite(self):
        audio = np.zeros((self.rate * 8, 2), np.float32)
        path = self.root / "silence.wav"
        self.assertEqual(self.native.save_loop(str(path), audio, self.rate, 120), 0)
        silence = path.read_bytes()
        audio[1357:1457] = 0.75
        with self.assertRaises(RuntimeError):
            self.native.save_loop(str(path), audio, self.rate, 120)
        self.assertEqual(path.read_bytes(), silence)
        self.assertEqual(self.native.save_loop(str(self.root / "attack.wav"), audio, self.rate, 120), 0)
