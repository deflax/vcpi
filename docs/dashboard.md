# Dashboard Examples

[Documentation index](README.md)

These examples show the seven dashboard pages with sample data. Open
`http://<vcpi-host-ip>:8420` to see the read-only dashboard in a browser, use
a supported USB screen, or open the [terminal dashboard](startup.md#terminal-dashboard).
Enter the `screen` commands below at a `vcpi>` prompt. A named page stays pinned
across all displays until you choose another page or run `screen follow`.
While a loop take is active, every page shows the track and recording state in
the header: armed for the next bar, recording with a bars-left countdown, or saving.

## Overview — `screen overview`

Tempo, clock, and transport at a glance. In this example, Ableton Link has two
peers, the master is live, and headphone cue is armed. The wide browser layout
puts the clock and outputs to the right of the timing readouts.

![Wide Overview showing 126 BPM, a running transport, and live master and armed cue outputs](images/dashboard/overview.png)

The USB screen and narrow browser windows use the compact layout, with outputs
below the timing readouts.

![The same Overview in the compact layout, with master and cue outputs stacked below the beat display](images/dashboard/overview-compact.png)

## Decks — `screen decks`

The featured deck puts playback BPM up front. On the left, **GRID AUTO**,
**GRID x2**, or **GRID x1/2** shows the song’s grid choice above its resulting
BPM. On the right is the shared clock. Loop, Sync, and Nudge stack to the left of the
centered phase meter. At the far right, the slim vertical pitch fader puts
−16% at the top and +16% at the bottom, with original speed at its center.
The actual pitch change is shown beside the center, even when it exceeds
the fader’s displayed range.
`BPM vs CLOCK` shows how much faster or slower the deck is than the shared
clock. If there’s no detected beat grid, playback BPM and the clock difference
are shown as `--`.
For example, if an 83 BPM detection should be 166, pause the focused deck
and hold **N** on the Xone:K2 until **GRID x2** appears. This changes the
song's grid, not the shared clock. **L** is Encoder Shift (tap to latch or
hold temporarily): turn the lower-left encoder to take over pitch at the
current speed, or press it to restore original speed when Sync is off.
The lower-right encoder adjusts the shared tempo. Phones Shift (**P**) takes priority.

If the loop is off or waiting to start, it shows the selected length. A queued
resize shows both the current and selected lengths
(`LOOP RESIZE / 32 BARS TO 1/32 BAR`). A queued exit shows the length still in effect.
Below the seek bar, taller strokes show louder passages. Purple marks bass,
green marks mids, and yellow marks treble. The colors blend when bands overlap.
Cyan ticks mark the estimated [phrase starts](decks.md#phrase-jumps), both
across the whole song and inside the paused cue zoom.
During playback, the waveform shows the whole song and the white playhead
lines up with the seek bar. Pause the deck to show **CUE ZOOM**, an eight-second
window around the playhead for finding a cue.
Cue zoom uses brighter, solid strokes so quiet passages stand out, and tabs
above and below the white playhead make the cue position easier to spot.
The window follows seeks and stays inside the song at either end; the seek bar
still shows your position in the whole song. The waveform appears once scanned.
While Cue Zoom is visible, the USB screen checks for changes up to ten times
per second instead of four. The browser refresh rate is unchanged.

![Decks showing Night Drive on track 2, its corrected ×2 grid at 166 BPM, a vertical pitch fader, and the track waveform](images/dashboard/decks.png)

## Mixer — `screen mixer`

Eight track strips show peaks, EQ, fader gain, mute, and solo. The master meter
is on the right, and the focused track number is highlighted.

![Mixer showing tracks 1–8, track 2 highlighted, track 6 muted, and a master meter on the right](images/dashboard/mixer.png)

## Playlist — `screen playlist`

Focus a deck to see its songs in tempo order. The original slot numbers stay
visible, so the loaded and selected songs can be identified even when the list
isn't in slot order.

![Track 2 playlist sorted by BPM, with slot 4 loaded and slot 2 selected](images/dashboard/playlist.png)

## Track Focus — `screen track`

The focused instrument's source and MIDI channels are shown above the last
source control you touched and its applied value.

![Track Focus showing a Pure Data bass on MIDI channel 2, with filter cutoff at 880 Hz](images/dashboard/track.png)

## Session — `screen session`

A live view of deck loops across tracks, including the selected length when the
loop is off. If a held loop has a different length, `SET` shows the chosen
length below it. Here, one loop is running, one is set to start on the next bar,
and another is queued to exit.

![Session showing a four-bar loop running, a two-bar loop waiting for the next bar, and an eight-bar loop queued to exit](images/dashboard/session.png)

## Signal Check — `screen signal`

Shows the first known issue on the focused track and the cached path from MIDI
input to output. This example flags a muted track; it does not measure live
signal.

![Signal Check flagging track 6 as muted and listing its MIDI input, source, track FX, master, and output](images/dashboard/signal.png)

See [startup and configuration](startup.md#web-display) for display setup and
[dashboard behavior](startup.md#usb-startup-screen) for page switching and
controller shortcuts.
