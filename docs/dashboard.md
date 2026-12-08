# Dashboard Examples

[Documentation index](README.md)

These examples show the seven dashboard pages with sample data. Open
`http://<vcpi-host-ip>:8420` to see the read-only dashboard in a browser, or use
a supported USB screen. Enter the `screen` commands below at the `vcpi>` prompt,
not in the browser. A named page stays pinned until you choose another
page or run `screen follow` to resume automatic switching.

## Overview — `screen overview`

Tempo, clock, and transport at a glance. In this example, Ableton Link has two
peers, the master is live, and headphone cue is armed. The wide browser layout
puts the clock and outputs to the right of the timing readouts.

![Wide Overview showing 126 BPM, a running transport, and live master and armed cue outputs](images/dashboard/overview.png)

The USB screen and narrow browser windows use the compact layout, with outputs
below the timing readouts.

![The same Overview in the compact layout, with master and cue outputs stacked below the beat display](images/dashboard/overview-compact.png)

## Decks — `screen decks`

The featured deck shows playback progress, sync, loop length, and phase offset.
It also compares the song’s detected BPM, the deck’s playback BPM, and the
shared clock BPM. The centered pitch meter shows how far playback is from
original speed, including any sync or nudge adjustment. It spans ±16%;
the signed percentage still shows the full change outside that range.
`BPM vs CLOCK` shows how much faster or slower the deck is than the shared
clock. If there’s no detected beat grid, playback BPM and the clock difference
are shown as `--`.
On the Xone:K2, turn Sync and Phones Shift off, then hold **E** and turn the
lower-left encoder to adjust manual pitch. Press the encoder while holding
**E** to reset to original speed.

If the loop is off or waiting to start, it shows the selected length. A queued
resize shows both the current and selected lengths
(`LOOP RESIZE / 32 BARS TO 1/32 BAR`). A queued exit shows the length still in effect.
Other playing decks are listed below it.

![Decks showing Night Drive on track 2 at 126 BPM, pitched up 5% from the detected 120 BPM and 0.5 BPM faster than the clock](images/dashboard/decks.png)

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
