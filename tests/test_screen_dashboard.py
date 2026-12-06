"""Check dashboard state and the image sent to a Rev A panel."""

import unittest
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from PIL import Image

from vcpi.models import ScreenPages, TrackFocus
from vcpi.presentation.screen_dashboard import (
    Dashboard, DashboardState, DecksState, MixerState, MixerStrip, Notice, UnderrunMonitor,
    dashboard_state, rgb565, screen_state,
)

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


class ScreenDashboardTests(unittest.TestCase):
    def test_selected_clock_and_last_device_do_not_mask_actual_state(self):
        timeline = SimpleNamespace(cached_snapshot=SimpleNamespace(
            bpm=127.24, source="beatstep", active_source="internal", running=True, beat=0.0,
            status="waiting for clock",
        ))
        engine = SimpleNamespace(running=False, failure="owner exited", audio_output_name="USB Audio")
        host = SimpleNamespace(timeline=timeline, engine=engine)
        state = dashboard_state(cast("VcpiCore", host))
        self.assertEqual((state.clock, state.audio, state.output), ("Internal", "FAILED", "Last: USB Audio"))
        assert state.clock_health is not None and state.warning is not None
        self.assertEqual((state.clock_health.text, state.warning.text), ("WAITING", "Audio: owner exited"))

    def test_running_beat_and_phase_at_170_bpm(self):
        sample = SimpleNamespace(bpm=170.0, active_source="internal", source="internal",
                                 status="internal", running=True)
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                engine=SimpleNamespace(audio_output_name=None,
                                                                       running=False, failure=None, tracks=())))
        for beat, expected in ((-0.25, (0, 15)), (0.0, (1, 0)), (0.99, (1, 3)),
                               (1.0, (2, 4)), (3.99, (4, 15)), (4.0, (5, 0)),
                               (float("inf"), (None, None))):
            with self.subTest(beat=beat):
                sample.beat = beat
                state = dashboard_state(host)
                self.assertEqual((state.tempo, state.beat, state.bar_phase), ("170.0", *expected))

    def test_clock_health_tracks_active_authority_and_holdover(self):
        sample = SimpleNamespace(bpm=170.0, beat=0.0, running=True)
        link = SimpleNamespace(num_peers=0)
        engine = SimpleNamespace(audio_output_name=None, running=False, failure=None, tracks=())
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                link=link, engine=engine))
        for active, source, status, confirmed, peers, expected in (
            ("link", "auto", "holdover", True, 2, "2 PEERS"),
            ("link", "link", "link", True, 1, "1 PEER"),
            ("link", "link", "link", True, 0, "0 PEERS"),
            ("beatstep", "auto", "locked", True, 0, "LOCKED"),
            ("beatstep", "beatstep", "clock locked; position unconfirmed", False, 0, "UNCONFIRMED"),
            ("internal", "auto", "holdover", False, 0, "HOLDOVER"),
            ("internal", "internal", "holdover", False, 0, None),
            ("internal", "link", "internal; acquiring link at bar", True, 1, "SYNC AT BAR"),
            ("internal", "link", "internal", True, 0, "LINK OFF"),
        ):
            with self.subTest(active=active, source=source, status=status, peers=peers):
                sample.active_source, sample.source, sample.status = active, source, status
                sample.position_confirmed, link.num_peers = confirmed, peers
                health = dashboard_state(host).clock_health
                self.assertEqual(health.text if health is not None else None, expected)

    def test_warning_prioritizes_audio_stop_then_track_failure_then_underrun(self):
        sample = SimpleNamespace(bpm=170.0, beat=0.0, active_source="internal", source="internal",
                                 status="internal", running=True)
        track = SimpleNamespace(worker_failure="worker exited")
        engine = SimpleNamespace(audio_output_name="Studio USB", running=False,
                                 failure="audio callback stopped making progress; owner stopped",
                                 tracks=[None, track])
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample), engine=engine))

        def warning():
            notice = dashboard_state(host, recent_underrun=True).warning
            return notice.text if notice else None

        self.assertEqual(warning(), "Audio: audio callback stopped making progress; owner stopped")
        engine.failure = None
        engine.running = True
        self.assertEqual(warning(), "Track 02 failed: worker exited")
        track.worker_failure = None
        self.assertEqual(warning(), "Recent audio underrun")
        engine.running = False
        self.assertIsNone(warning())

    def test_old_underruns_are_ignored_and_new_warnings_expire(self):
        monitor = UnderrunMonitor()
        self.assertFalse(monitor.observe(40, 100))
        self.assertFalse(monitor.observe(40, 101))
        self.assertTrue(monitor.observe(41, 102))
        self.assertTrue(monitor.observe(41, 106))
        self.assertTrue(monitor.observe(42, 106.5))
        self.assertTrue(monitor.observe(42, 111.49))
        self.assertFalse(monitor.observe(42, 111.5))
        self.assertTrue(monitor.observe(43, 112))
        self.assertFalse(monitor.observe(0, 113))  # Counter reset, not an underrun.
        self.assertTrue(monitor.observe(1, 114))

    def test_clock_health_and_warning_can_be_painted_and_erased_independently(self):
        ui = Dashboard((480, 320))
        healthy = DashboardState("170.0", "Internal", "RUNNING", "LIVE", "Studio USB", 5, 0)
        alert = healthy._replace(clock_health=Notice("HOLDOVER", "#ffc673"),
                                 warning=Notice("Recent audio underrun", "#ffc673"))
        for before, after in ((healthy, alert), (alert, healthy)):
            (x0, y0, clock), (x1, y1, warning) = ui.updates(after, before)
            self.assertEqual((x0 % 32, x1 % 32, clock.width % 32, warning.width % 32), (0, 0, 0, 0))
            self.assertGreater(y1, y0)
            (_, _, initial), = ui.updates(before)
            initial.paste(clock, (x0, y0))
            initial.paste(warning, (x1, y1))
            (_, _, expected), = ui.updates(after)
            self.assertEqual(initial.tobytes(), expected.tobytes())

    def test_bar_phase_and_beat_updates_use_small_aligned_tiles(self):
        ui = Dashboard((480, 320))
        before = DashboardState("170.0", "Internal", "RUNNING", "STOPPED", "No device open", 4, 14)
        for after, tile_count in ((before._replace(bar_phase=15), 1),
                                  (before._replace(beat=5, bar_phase=0), 2)):
            patches = list(ui.updates(after, before))
            self.assertEqual(len(patches), tile_count)
            (_, _, initial), = ui.updates(before)
            for x, y, tile in patches:
                self.assertEqual((x % 32, tile.width % 32), (0, 0))
                initial.paste(tile, (x, y))
            self.assertLess(sum(tile.width * tile.height for _, _, tile in patches), 8000)
            (_, _, expected), = ui.updates(after)
            self.assertEqual(initial.tobytes(), expected.tobytes())

    def test_partial_updates_match_a_fresh_dashboard(self):
        dashboard = Dashboard((480, 320))
        before = DashboardState("120.0", "Internal", "STOPPED", "STOPPED", "No device open", 1, 0)
        after = DashboardState("128.5", "Internal", "STOPPED", "LIVE", "Studio interface " * 20, 1, 0)
        (_, _, image), = dashboard.updates(before)
        patches = list(dashboard.updates(after, before))
        for x, y, tile in patches:
            self.assertEqual((x % 32, tile.width % 32), (0, 0))
            image.paste(tile, (x, y))
        (_, _, expected), = dashboard.updates(after)
        self.assertEqual(image.tobytes(), expected.tobytes())
        self.assertLess(sum(tile.width * tile.height for _, _, tile in patches), 480 * 320)
        self.assertEqual(list(dashboard.updates(after, after)), [])

    def test_decks_page_follows_focus_and_lists_other_playing_tracks(self):
        def deck(title, playing=True, position=0):
            return SimpleNamespace(name="Deck", source_type="deck", deck={
                "track_title": title, "play": playing, "position": position, "duration": 120,
                "sync": True, "sync_active": playing, "loop_state": "looping" if playing else "off",
            })

        pages = ScreenPages()
        pages.select("decks")
        focus = TrackFocus()
        tracks = [deck("Late Night", position=9.8), None, deck("Sound Check", playing=False),
                  *(deck(f"Song {i}") for i in range(4, 8))]
        focus.select(2)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus,
                                               engine=SimpleNamespace(tracks=tracks)))
        focused = screen_state(host)
        assert isinstance(focused, DecksState) and focused.featured is not None
        self.assertEqual((focused.featured.number, focused.featured.title, focused.featured.playing),
                         (3, "Sound Check", False))
        self.assertEqual((focused.others, focused.hidden),
                         (((1, "Late Night"), (4, "Song 4"), (5, "Song 5")), 2))
        focus.select(1)
        playing = screen_state(host)
        assert isinstance(playing, DecksState) and playing.featured is not None
        self.assertEqual((playing.featured.number, playing.featured.sync, playing.featured.loop, playing.timing),
                         (1, "ACTIVE", "ACTIVE", (9, 120)))
        self.assertEqual(pages.page, "decks")

    def test_mixer_uses_controller_bank_or_focus_and_actual_applied_gain(self):
        pages = ScreenPages()
        pages.select("mixer")
        focus = TrackFocus()
        focus.select(9)
        tracks: list[SimpleNamespace | None] = [None] * 16
        tracks[9] = SimpleNamespace(gain=0.46, muted=True, solo=False)
        controller = SimpleNamespace(input_port_name="MIDI Mix", bank_offset=0)
        host = cast("VcpiCore", SimpleNamespace(
            screen_pages=pages, track_focus=focus, midimix=controller,
            engine=SimpleNamespace(tracks=tracks, master_gain=0.72),
        ))
        first = screen_state(host)
        assert isinstance(first, MixerState)
        self.assertEqual(first.bank, 0)
        self.assertFalse(any(strip.focused for strip in first.strips))
        controller.bank_offset = 8
        second = screen_state(host)
        assert isinstance(second, MixerState)
        self.assertEqual((second.bank, second.master, second.strips[1]),
                         (8, 72, MixerStrip(10, 46, True, False, True)))
        controller.input_port_name = None
        controller.bank_offset = 0
        self.assertEqual(screen_state(host), second)

    def test_page_switch_replaces_previous_pixels_and_gain_change_repaints_one_strip(self):
        dashboard = Dashboard((480, 320))
        overview = DashboardState("120.0", "Internal", "STOPPED", "STOPPED", "No device open", 1, 0)
        decks = DecksState(None, None, (), 0)
        mixer = MixerState(0, 80, tuple(MixerStrip(i, 50, False, False, i == 1) for i in range(1, 9)))
        for state, previous in ((decks, overview), (mixer, decks), (overview, mixer)):
            (x, y, image), = dashboard.updates(state, previous)
            self.assertEqual((x, y, image.size), (0, 0, (480, 320)))
            (_, _, initial), = dashboard.updates(state)
            self.assertEqual(image.tobytes(), initial.tobytes())
        edited = mixer._replace(strips=(mixer.strips[0]._replace(gain=72), *mixer.strips[1:]))
        (x, y, patch), = dashboard.updates(edited, mixer)
        self.assertEqual((x % 32, patch.width % 32), (0, 0))
        (_, _, image), = dashboard.updates(mixer)
        image.paste(patch, (x, y))
        (_, _, expected), = dashboard.updates(edited)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_rgb565_preserves_channel_order_and_byte_order(self):
        image = Image.new("RGB", (3, 1))
        image.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        self.assertEqual(rgb565(image).tobytes(), b"\x00\xf8\xe0\x07\x1f\x00")
