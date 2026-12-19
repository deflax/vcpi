# Deck Commands

[Documentation index](README.md)

Decks play continuous tracks. They detect a beat grid automatically and follow
the global tempo and beat phase by default,
using the selected timing authority (internal, BeatStep Pro MIDI, or Ableton Link).
Play/pause is still controlled per deck, independently of global transport
start/stop. Create up to sixteen ordinary mixer tracks:

```text
track 1 deck "/music/Live Set" --name Deck-A
track 2 deck /music/other.mp3 --name Deck-B
tempo 120
set master .out "Your output device" 1 2
set 1 play true
set 2 play true
```

When you press Play on a synced deck with a usable clock and beat grid, it
waits up to one beat once the audio is ready, then starts at the matched tempo
without speeding up or slowing down to catch the beat. An on-beat cue starts on
the shared beat (adjusted by any saved phase offset); an off-beat cue or resume
point waits for its matching phase without moving the playhead. Pause cancels
a queued launch. With sync off or unavailable, Play does not wait for a beat.
Tempo matching still changes pitch when the song and shared BPM differ.

Each deck owns an ordered playlist saved inside the session; no separate JSON
bank file is required. `track <n> deck <path>` replaces the entire playlist and
resets its remembered song state, even when loading the same path again. It
retains the track's mixer settings, routing, inserts and existing name unless
`--name` is supplied. New decks without a name are labeled `Deck <n>`.
A new list starts paused at zero on its first sync-ready entry by default,
or its first entry with `--no-sync-filter`.

If the deck worker has failed, loading a playlist starts a new worker. The
track keeps its name, mixer settings and MIDI routes, but the failed worker's
inserts are not carried over. Load a saved session to restore their saved state.

Use `track 1 deck "/music/Live Set"` to scan a directory and its subdirectories
for WAV, AIFF, MP3 and FLAC files. Entries are ordered by relative path.
The CLI shows the file count and playlist metadata size before asking for
confirmation. Enter `y` or `yes` to load; Enter alone cancels without changing
the track. A single audio file loads without confirmation.

Unsupported files are ignored, symlinked subdirectories are not followed,
and file symlinks resolving to the same file produce only one entry. A
directory with no supported audio files reports an error. A deck path can
contain spaces without quotes; use straight quotes to preserve repeated spaces
or shell characters.

**Sync-ready filtering is enabled by default.** Loading scans from the initial
entry for a readable file with a reliable detected beat grid. Unreadable files
and rejected grids are skipped; if none qualify, loading reports an error and
retains any existing source. Filtering never removes or renumbers entries.

```text
track 1 deck "/music/DnB" --bpm-hint 174
track 2 deck "/music/Loops" --no-sync-filter
```

Use `--no-sync-filter` for short loops, ambient audio, or manual beatmatching.
It disables selection filtering, not the separate playback `sync` control.
The filter choice is saved with the deck and restored with the session;
omitting the setting means filtering is on.

With filtering enabled, BeatStep Pro, generic MIDI selection and index
completion offer only entries whose analysis has completed successfully.
Pending entries become selectable as the playlist's load-time scan finishes.
While that scan is still running, explicit `set <track> index <n>` may
prioritize a pending entry. An unavailable grid is rejected before switching,
and the current audio continues.
`show <track>` displays the filter mode and marks unavailable entries excluded.
Filtering does not change play/pause, seek, cue, or reanalysis behavior for the
already-loaded entry. In particular, reanalysis still pauses immediately and
can publish an unavailable grid without automatically changing selection.

If you know the collection's approximate median tempo, supply an optional hint:

```text
track 1 deck "/music/DnB" --bpm-hint 174 --name Deck-A
track 2 deck "/music/downtempo.flac" --bpm-hint 83
```

`--bpm-hint` accepts a finite number from 60 to 200 and applies to every song
loaded from that path. It is an expected tempo, not a median calculated from
the directory and not a fixed BPM override. It guides the tempo tracker and
prefers the half/double-time interpretation proportionally closest to the hint,
within the supported 60–200 BPM range. A song near 166 can therefore remain
166 with a hint of 174, rather than being forced to 174 or reported as 83.
The hint does not change the shared playback tempo. Omit it for automatic
analysis. `--name`, `--bpm-hint` and `--no-sync-filter` may appear in any order.

Hints are retained per song in session playlists and reused for reanalysis.
Hinted and unhinted cache entries are separate, so loading the same audio with
a different hint does not reuse another interpretation. Loading the path again
without the option removes the hint from the replacement playlist and resets
song memory as usual; it does not erase other cached interpretations.

If detection counts half as many beats as you hear, pause the focused deck
and hold **N** on the [Xone:K2](midi-and-timing.md#allen--heath-xonek2) to
choose **×2**. For a double-time detection, choose **×½**. Each hold cycles
**Auto → ×2 → ×½ → Auto**; it requires a usable grid and no pending load.
For example, ×2 turns an 83 BPM source grid into 166 BPM. Sync, beat jumps,
paused beat seeks, loops and playlist tempo order all use the corrected grid.
This doesn't reanalyze the audio, change the shared clock or alter the cached
detection. A short tap of **N** changes phase instead.

Each song independently remembers position, play/pause, cue, manual speed,
sync, phase correction and grid choice. Switching back or restoring a session
recalls those settings. Unvisited songs start paused at zero with Auto grid
and original manual speed. Momentary nudge is reset, not remembered.

```text
show 1
set 1 index 2
save live-set
```

`show 1` lists playlist titles, folders, 1-based slots and source grid BPMs in
a separate table, marking the current entry and any different requested
selection. Use `show 1 playlist` for full source paths.
To change the songs, replace the whole playlist with `track 1 deck <path>`.
Use `track 1 clear` to remove the whole deck.

To renumber the slots themselves, wait for playlist analysis and any selection
or seek to finish, then run `track 1 deck sort bpm`. Slot 1 becomes the slowest
entry with a usable grid BPM. Equal BPMs keep their existing order; entries with
unavailable BPMs go last, also in their existing order. The command reports
the current song's new slot. It does not switch songs, interrupt playback or
change the playhead, cue or other remembered song settings. Save the session
as usual to keep the new order. Reanalysis or changing a song's grid choice can change the BPM ranking in
`show` and controller browsing, but slots do not change unless you sort again
or replace the playlist.

Audio paths are expanded and saved as absolute paths. Stable song IDs preserve
the selected identity independently of playlist indexes. Session files contain
the playlist metadata, not copies of audio files; the audio must remain available.
Catalogs have a 512 KiB transfer budget with 1024-byte text fields and no
128-song limit. Large catalogs use bounded multipart IPC, not larger frames.

Supported audio is mono (duplicated to stereo) or stereo AIFF (`.aif`, `.aiff`,
`.aifc`, supported encodings), WAV (`.wav`, `.wave`, supported PCM/float encodings),
MP3 and FLAC, at source rates from 8 kHz to 768 kHz. Other formats and multichannel
layouts are rejected. Decoding uses native JUCE readers; FFmpeg is not a runtime
dependency. Audio is streamed through bounded read-ahead storage and retained
sinc interpolation, not loaded in full for playback.

The stereo renderer shares coefficients derived from JUCE's existing 200-sample
sinc kernel, prepared once per process off the render thread. Contiguous retained
histories allow SIMD-friendly convolution without reducing the filter length or
changing sample-by-sample pitch, nudge and sync updates. Floating-point summation
differs slightly from the former independent-channel renderer; output is not
bit-identical. Playback performs no coefficient-table allocation or initialization.

Decks do not apply an
additional fixed low-pass prefilter: playback prioritizes preserving source
bandwidth rather than cutting treble for the maximum possible speed. Speeding
up audio or converting to a lower output sample rate can therefore introduce
aliasing; the sinc interpolator is not a ratio-adaptive anti-alias filter.
For original-speed playback, use `set <track> sync false`, `set <track> pitch 0`
and `set <track> nudge 0`. Sync and manual speed changes still change pitch.

| Command | Behaviour |
|---|---|
| `get 1` | Deck controls (including seek position), followed by mixer controls including `.focus` |
| `show 1` | Cached deck transport and grid diagnostics, requested versus applied selection, and a BPM-sorted playlist table |
| `track 1 deck reanalyze` | Pause at the current position, discard this song's cached grid and run detection again |
| `track 1 deck sort bpm` | Renumber playlist slots by source grid BPM, slowest first, without changing the current song |
| `set 1 index 2` | Request playlist entry 2 on mixer track 1; acknowledgement means accepted, not loaded |
| `track 1 deck <audio-file|directory> [--bpm-hint <bpm>] [--no-sync-filter] [--name <label>]` | Replace the playlist; default sync-ready selection, optional manual-audio opt-out and expected median tempo; retain mixer, routing and inserts |
| `track 1 clear` | Remove the whole deck |
| `set 1 seek 90` | Set position in source seconds, bounded to duration; retain play/pause state |
| `set 1 play true` / `set 1 play false` | Queue a phase-aligned start when synced, otherwise play immediately; pause at the current position or cancel a queued start |
| `set 1 sync true` / `set 1 sync false` | Follow global/Link tempo and beat phase / use manual pitch and nudge |
| `set 1 pitch -1.25` | Vinyl-style speed and pitch, -16 to +16 percent |
| `set 1 nudge 1` / `set 1 nudge 0` | Move the phase target while synced; temporary ±2% speed when unsynced; release to zero |
| `track 1 deck seek 90` | Seek in original-track seconds, bounded to track duration; retain play state |
| `track 1 deck rewind` | Jump to the start of the current song, preserving play/pause and cue; cancel any loop as the rewind takes effect |
| `track 1 deck phrase next` / `track 1 deck phrase previous` | Jump to the next or previous estimated phrase start without changing play/pause or cue |
| `track 1 deck cue set` | Store current source position without moving |
| `track 1 deck cue` | Recall cue and pause |
| `get 1 phase_offset` / `set 1 phase_offset 0.125` | Read / set per-song phase correction in beats, -0.5..+0.5; positive advances the deck |
| `track 1 deck phase reset` | Clear phase correction without pausing or changing shared BPM |
| `get 1 loop` | Read whether looping is requested (true while armed, looping, or resizing; false when off or exiting) |
| `set 1 loop true` / `set 1 loop false` | Arm or disarm without toggling an existing request |
| `track 1 deck loop` | Arm or exit a downbeat-aligned source loop |
| `set 1 loop_bars 1/32` | Set the loop length to 1/32, 1/16, 1/8, 1/4, 1/2, 1, 2, 4, 8, 16 or 32 bars (default 16) |

A loop starts on the next shared downbeat while the deck is playing. A bar is
four beats: 1/32 bar repeats every eighth of a beat and 1/16 every quarter beat.
You can arm a loop while paused. If playback launches on a downbeat, the loop
starts at the launch position. Downbeats while Play is still waiting for the
cue's phase don't count. The deck needs a reliable source beat grid and shared
clock; rejected requests are logged.
A loop cannot extend past the end of the song. Press the same button again before
the start to cancel, or during the loop to play straight through the current
loop end. `set <track> loop false` does the same without toggling back on if
repeated. Re-arming while an exit is queued also lets playback continue without
wrapping and takes a fresh loop start at the next shared downbeat.
`show <track>` reports the actual loop state and selected length.
The daemon logs at INFO when a deck wraps to the start of the song or back to
the start of an armed loop. Fast repeats between updates are counted together.
For a pitch wobble at the seam, run `debug on` in the client and look for
`[track N] deck-loop-wrap` in the **vcpid terminal**. The trace shows the
shared and source beats, phase error, and speed at the seam. `wait_frames`
counts output frames spent waiting for the loop-start buffer. The `after_*`
fields summarize the first 350 ms after the wrap: buffer waits, peak signed
phase error and its timing, speed range, and the largest unexpected shared
clock step (in beats). Use `debug off` when done.

Changing `loop_bars` keeps the original start. A shrink that would leave the
playhead at or past the new end takes effect on the next downbeat. On a
synced deck, the jump lands at the matching phase inside the resized loop;
otherwise it lands at the start. The latest size wins; queuing an exit
cancels the pending resize. Pausing a deck or pressing Stop on the BeatStep Pro
keeps its loop and playhead. Seeking outside an active loop returns to its
start; disarm first to seek elsewhere.

Normal wraps happen at the loop end without waiting for the shared clock.
Loops shorter than one beat sync to their own subdivision and return to
whole-beat alignment when disarmed. If the continuation isn't buffered at the
seam, the deck can repeat the loop rather than bend pitch.

A live cue jump with sync active keeps playing until the cue is buffered and
the shared clock reaches its matching beat phase. Paused or unsynced cue jumps
don't wait for the clock. Neither cue jumps nor loop wraps change `phase_offset`.

#### Phrase jumps

After rewinding a song with a beatless intro, `track 1 deck phrase next`
jumps to the first detected rhythmic entry. On the Xone:K2, press **F** or
**G** for previous or next. On the BeatStep Pro, hold the deck's CONTROL step
button and tap **G#/Mixolydian** or **A#**. With generic MIDI, bind notes **66**
and **67** to buttons on the routed deck.

The deck uses sustained rhythm to choose candidate phrase starts. It counts
eight 4/4 bars while the beat continues and starts counting again when the
beat returns after a break. Quieter opening hits can anchor a phrase once
the following beats confirm the rhythm. The deck checks the waveform for
the leading edge of each candidate and omits markers without a clear attack.
These are navigation cues, not automatic verse or chorus labels.
When several strong low-end entrances agree on the same eight-bar count,
the deck uses that count from the first of those entrances. A downbeat on
that count can still be a cue when the section opens with a swell or a rest.

The deck parks on the measured attack when paused. Starting from that cue or
jumping live fades in just before it so the attack isn't faded out. Synced
playback still follows the original beat grid. The dashboard ticks mark the
measured cue points, not the beginning of the fade.

**Previous** normally restarts the current phrase. While playing, if you're
within its first second of source audio, it goes to the preceding phrase
instead (if there is one). A second press before the first jump lands also
steps back another phrase. While paused, Previous only skips the current
marker if you're already on it.

Jumps don't wrap at either end and are disabled while a loop is engaged.
They require phrase analysis and a reliable beat grid. Run `track <n> deck
reanalyze` to refresh cues for a song with older cached analysis or missed starts.

#### Live break slicing

On the BeatStep Pro, CONTROL notes **37–42** play up to six chops from the
focused deck's active loop. The first pad starts at the loop anchor; the
others follow detected attacks in phrase order. The deck favors spaced,
distinct attacks and may leave some pads empty. The layout is prepared off
the audio thread and stays fixed until the loop bounds or song change.

Press a ready pad to play its chop immediately, without waiting for sync.
Each chop plays at the matched tempo when synced and ends at the next cut
or after one source beat, whichever comes first. Release early to return
to the still-running loop; pressing another pad cuts to that chop.

Use `show midi beatstep` to see which pads are ready. With `debug on`,
the daemon logs `deck-slice` with the pad slot, cut offset from the loop start,
absolute source time, and length in seconds.

Each song remembers its own loop state, length, and source start. Switching
songs applies the incoming song's loop to the deck. Sessions save these
settings even for paused and inactive songs. A restored armed loop or queued
resize waits for playback and the next shared downbeat. If a saved active
loop no longer fits the song, it stays armed rather than turning off.

A clean daemon shutdown saves the current loop to the startup session; a
named session only changes when explicitly saved. If startup drops a saved
loop, start with `LOG_LEVEL=DEBUG ./vcpid` and check `deck-loop-restore` for
the saved and restored states and any loop error.

On the Arturia BeatStep Pro in CONTROL mode, focus a deck with its step button
or the MIDI Mix strip's Rec Arm. Rotary **8** steps through selectable songs in
BPM order. If the current song isn't selectable, turning up starts at the
slowest song and turning down starts at the fastest. **5** seeks through the
song, **6** makes fine seek adjustments, and **3** sets phase correction
(−0.5 to +0.5 beats; absolute CC 63 and 64 both set zero).
With sync active, the deck settles at the selected phase instead of drifting.

The MIDI Mix deck strip's rotaries are for mixing: **high** (top), **mid**
(middle), and **low** (bottom). Each band cuts to −24 dB or boosts to +6 dB,
with both center MIDI values (63 and 64) flat. The EQ runs after track inserts
and before track gain and the master bus. EQ belongs to the deck strip, not
the song, and is saved with the session.

While a synced deck is playing, direct phase changes, phase reset, and large
shared-clock phase jumps (such as a BeatStep restart) realign on the next beat
with a 5 ms crossfade. A snap can skip or repeat up to half a source beat, but
doesn't bend pitch to close the phase gap. If the target crosses a song loop
boundary or isn't buffered yet, the deck retries on the following beat.
Set `VCPI_DECK_PHASE_SNAP=0` in the daemon environment before startup to use
continuous speed correction instead of snaps.

Ordinary drift and synced nudge still use gradual speed correction. The host
sends material tempo changes on its next timing tick rather than waiting for
the regular clock refresh. A real tempo change still changes pitch.
Routine clock refreshes keep the deck's sample timing continuous so worker
wake-up jitter doesn't trigger a new pitch correction on every refresh.
While a synced deck is paused, its displayed BPM and effective pitch reflect
the shared tempo without phase correction.

`nudge` remains a momentary control available via `set` and routed MIDI notes.
With active sync, it moves the phase target only while audio is advancing.
Without sync, it temporarily changes speed by up to ±2%.

`get <track>` lists the deck's exposed controls, then its track mixer; use
`get <track> --controls` for deck controls alone. `get <track> <parameter>`
reads one value. The `pitch` row keeps the manual
setting and adds effective pitch as a percentage derived from cached playback
speed, including sync and nudge; the listed range applies to the manual control.
`get 1 seek` reads position and `set 1 seek <seconds>` moves it while preserving play/pause.
`track 1 deck seek <seconds>` is equivalent. MIDI seek mappings are unchanged.
While playing, a seek keeps the old position audible until the newest target
is ready, then blends into it over 5 ms without waiting for a beat. Seeking
while paused stays silent.
Use `show <track>` for operational info: title, transport, grid choice and BPM, manual
and effective pitch, requested versus active sync, grid confidence and offsets,
and any load, analysis or sync errors. `status` and both `show` views use
embedded artist and title tags when available, falling back to the playlist
title (normally the filename).

Both playlist views sort by source grid BPM,
slowest first. Songs with the same BPM keep their playlist order, and songs
without a usable BPM appear last. Each row shows its playlist slot for
`set <track> index <n>`; displaying the list does not renumber it.
The compact table shows one song per entry, with its source folder in the
Folder column. If an `Artist - Album` folder name repeats at the start of a
title, the row shows `Artist - Song`.
`(current)` marks the applied entry, even while another entry is `(requested)`.
Playlist entries show `pending analysis`, `analyzing` or `unavailable` until a
reliable BPM is known; unreadable or beatless entries never display 0 BPM.
Grid BPM is the source tempo, including any ×2 or ×½ correction. It's distinct from playback and shared clock BPM.
Use `show <track> playlist` for full titles, song IDs and paths. Both views
read cached state without waiting for analysis or reading files. Empty `error`
or `sync_error` fields are normal when no error is present.

Queen Mary DSP analyzes the entire selected file off the render thread, using
complex-domain spectral onset detection and tempo tracking. vcpi fits a constant
tempo and phase from supported stable beat regions; the old energy-envelope
detectors are no longer used. Analysis normalizes its private input to 22.05 kHz
with a 512-frame FFT and 256-frame hop; this never resamples or filters the
playback signal. Source audio is decoded in chunks, not retained in full.

Loading a playlist with `track <n> deck <path>` starts one beat-grid pass.
It reuses valid cached results and analyzes the remaining entries once,
continuing in the background after the initial song is ready. Selection and
seek take priority without restarting the completed portion of the pass.
This keeps BPM browsing and sync-ready controller selection available for
unvisited songs as their results arrive. The scan does not change selection,
position or play/pause, and a failed entry does not stop another song.

Session restore reads cached grids only. Entries without a valid cached grid
are unavailable for sync-ready browsing; if none are ready on a filtered deck,
restore reports an error for that deck. Load the playlist explicitly to fill
missing grids. Playback, seeking, selecting songs after the pass, adding
inserts, and `show` don't start fresh beat-grid analysis. Use `reanalyze` to
force analysis for the current song only.
Analysis remains derived cache data, not saved session song state.

An uncached load waits for analysis and read-ahead preparation before becoming
ready. During selection, existing audio remains usable while the new file is
analyzed. The fitted range is 60–200 BPM and requires at least 16 supported
stable beats. A beatless intro can be followed by a usable region later in the
file. Variable tempo, short clips or ambiguous rhythms may still lack a reliable
constant grid; half/double-tempo ambiguity is not universally resolvable.

Without an explicit BPM hint, stable 70–100 BPM candidates receive a separate
two-step rhythm check that can select 140–200 BPM instead (for example, 83 → 166).
It looks for recurring alternating straight/displaced accents between backbeats,
not just busy hi-hats. At least
eight four-beat patterns and 60% of the inspected patterns in tempo-compatible
stable regions must support that interpretation. Ordinary uniform eighth- or
sixteenth-note subdivisions do not trigger it. This is an onset-accent heuristic,
not instrument or genre recognition: atypical breaks may remain half-time, and
an identically accented slower groove can still be ambiguous. The selected grid
keeps its original phase anchor, reduced modulo the new beat duration.

Same-tempo stable regions may follow opposite rhythmic phases (for example,
kicks versus offbeat accents). The fitter allows either the anchor phase or a
half-beat alternative, choosing one interpretation per region and applying the
same 25 ms residual and tempo-compatibility checks. Half-beat alternatives
contribute half-integer beat coordinates; they do not double BPM or average
the output into an unsupported quarter-beat phase. Other phase disagreements
still reduce coverage. The longest stable region anchors the output phase;
this does not guarantee that it represents the kick. Use `phase_offset` or
synced nudge to correct musical phase if needed. The analyzer version change
invalidates older cached results automatically.

Status reports `bpm` (source grid BPM after correction), `grid_octave` (0 Auto,
1 ×2, −1 ×½), `beat_offset` (source seconds modulo a beat),
`phase_offset` (per-song correction in beats), `beat_confidence` (0–1), `sync`,
`sync_active`, `sync_error`, `playback_speed` and `beat_phase_error` (signed beats,
wrapped to ±0.5, measured against the corrected phase target).
Confidence measures coverage and timing regularity among accepted stable-region
beats, allowing the selected half-beat interpretation. It is not a probability,
the fraction of the entire song with beats, or certainty that the chosen phase
or tempo octave is the musical beat. Two-step selection retains the base pulse's
confidence; it does not claim that every full-time beat has an onset.
Unreliable analysis reports `No reliable beat grid` and
leaves playback manual.

To diagnose a rejected grid, enable `debug on`, then run
`track 1 deck reanalyze` (replace `1` with the mixer track). Reanalysis bypasses
the selected song's cache and pauses it at its current position. Each fresh
analysis emits a `beat-analysis` summary to the **vcpid terminal**, prefixed
with its worker (for example `[track 1]`); it is not printed in the client.
Use `LOG_LEVEL=DEBUG ./vcpid` to include initial-load analysis. Cached loads
do not rerun analysis or emit a summary. Output follows the existing native
debug routing, so `debug off` discards it; vcpi does not create a log file.
When running under systemd, inspect the service's journal.

The summary includes the source path, `reason`, tracker-window counts,
`predicted_beats`, beats discarded at window boundaries (`boundary_beats`),
beats rejected by transient support (`weak_beats`), `supported_beats`, and
`stable_regions`. `gap_candidates` and `unstable_candidates` count rejected
16-beat candidate starts, not individual beats. Windows overlap, so aggregate
beat counts are not unique song beats. When fitting reaches the relevant stage,
it also includes `candidate_bpm`, `matched_beats`, `region_beats`, `coverage`,
`rms_error_ms`, and `confidence`; unavailable fit metrics are omitted rather
than reported as a measured zero. Coverage refers to accepted-region beats,
not the whole song.
`matched_beats` includes both `aligned_beats` and `half_beat_matches`; coverage
and RMS residual use each region's selected interpretation. Half-beat matches
support the shared tempo/subdivision without claiming direct output-phase
alignment.
`two_step_double_time=true` identifies the two-step octave preference; in that
case `selected_bpm` is the full-time tempo used for Auto. `candidate_bpm`,
region comparisons, beat counts and confidence continue to describe the fitted
base pulse before that preference.
Explicit BPM hints also select an octave after the base fit, without changing
those base-fit metrics; the selected tempo is the starting point for the song's
grid choice. If a hinted
tracker pass cannot produce a reliable grid, analysis makes one ordinary-prior
pass over the same decoded onset data, then applies the same hint preference.
That recovery emits a second summary, not a second audio decode. A hint cannot
turn beatless or unstable audio into a reliable grid.

When analysis completes grid refinement, a `beat-analysis-region` line precedes
the summary for each stable region, even if the final grid is rejected. These
use the same worker prefix and source path. Regions are numbered from 1;
`start_seconds` and `end_seconds` locate their first/last supported beats in the
source file. `bpm` and `beats` describe the local region; `candidate_bpm`
identifies the final candidate grid used for comparison.

`period_delta_ms` is local minus candidate beat duration;
`allowed_period_delta_ms` is the existing tempo-compatibility limit for that
region. `tempo_compatible` reports whether it passes. `phase_start_ms` and
`phase_end_ms` compare the fitted local grid at its first/last beat with the
candidate grid, signed and wrapped to half a candidate beat. Positive means the
local beat is later than the nearest candidate beat; values can wrap between
positive and negative near the half-beat boundary.

`phase_rejected_beats` counts supported region beats more than 25 ms from the
unshifted candidate grid, independently of tempo compatibility. `phase_group`
is `aligned` or `half-beat`, indicating the interpretation selected for the
whole region. `matched_beats` counts tempo-compatible beats within 25 ms after
that interpretation and sums to the summary's count; it is split into
`aligned_beats` and `half_beat_matches`.

`disagreement` still compares against the unshifted grid: `none`, `phase`,
`tempo`, or `both`. Thus `disagreement=phase` can coexist with accepted
`half_beat_matches`; it identifies an alternative phase, not necessarily
unsupported evidence. Tempo disagreement means the entire region fails tempo
compatibility. `both` does not establish two independent causes: a tempo
mismatch can itself produce phase drift. Early exits before refinement finishes
emit only the summary.

`reason=accepted` indicates success. Rejections distinguish `no-stable-regions`,
`insufficient-fit-beats`, `insufficient-matched-beats`, `coverage-below-0.60`,
`invalid-period`, `tempo-outside-60-200`, and `confidence-below-0.65`.
`cancelled` identifies interrupted analysis and `read-error` a decoding failure.
For `no-stable-regions`, use the window, weak-beat, gap and unstable-candidate
counts to identify where evidence was lost. Detection thresholds are unchanged:
confidence must be at least 0.65, with 25 ms region tolerance and at least
16 supported stable beats.

Shared clock refreshes carry tempo, beat and the original monotonic sample time
as one snapshot through the audio and track workers. Each deck extrapolates from
that sample time, rather than treating a delayed beat value as current on receipt.
Different queue/IPC delays therefore do not become different beat-phase targets.
This applies on Linux and macOS; it does not prevent late audio blocks or
read-ahead starvation when the system cannot keep up.

Analysis is cached persistently as small per-file JSON records:

| Platform / setting | Cache directory |
|---|---|
| Absolute `XDG_CACHE_HOME` set | `$XDG_CACHE_HOME/vcpi/analysis/` |
| Linux default | `~/.cache/vcpi/analysis/` |
| macOS default | `~/Library/Caches/vcpi/analysis/` |

The same audio file with the same BPM hint (or no hint) shares its result across
decks, playlists, session restores and daemon restarts. Identity includes the
canonical path, file size, device and inode, high-resolution modification/change
times, analyzer/grid version and BPM hint. Different hints have separate cache
records. Changed files or analyzer versions invalidate the entry; moving a file
to a new canonical path requires fresh analysis. No-grid results are cached too.

The cache is separate from sessions and music folders. Missing, malformed or
stale records are recomputed; unavailable/unwritable storage does not prevent
loading. Writes are atomic across concurrent deck processes.

To force fresh detection for the selected song:

```text
track 1 deck reanalyze
show 1
```

`reanalyze` pauses the selected deck, removes that song's persisted cache entry,
invalidates this deck's in-memory grid, and runs analysis asynchronously off the
render thread. It retains position, cue, manual speed, sync, `phase_offset`,
grid choice, playlist and effects; a held K2 nudge ends on pause.
It does not resume playback automatically. Once status is `ready`, use
`set 1 play true` to resume. Like a seek or selection, activating the prepared
result requires an audio render block; if audio output is stopped, start it to
complete activation. Cache-removal or analysis errors appear in `show 1`
along with the other deck diagnostics.

Other decks and other songs' cache entries are not cleared. An already-loaded
deck retains its own in-memory result until reloaded or reanalyzed. No music,
file timestamps, or playlist data are changed, and no daemon restart is needed.
A fresh analysis can still return “No reliable beat grid”; that result is cached
again. Set `XDG_CACHE_HOME` before daemon startup to choose a different cache root;
relative values are ignored.

Set the target with `clock 128`; enable Link normally to follow its shared
timeline instead. Local tempo changes preserve beat continuity. Sync matches
tempo and gradually corrects beat phase, rather than jumping the source cursor;
allow a few seconds to settle after starting, seeking or changing tempo.
Supported target/source tempo ratios are 0.5–2.0, with up to ±8% temporary phase
correction. Unsupported ratios report an error and leave playback manual.
Sync aligns beats, not bars or musical phrases.

Sync uses vinyl-style speed/pitch changes, **not key lock or time stretching**.
While sync is active it owns playback speed and ignores stored manual pitch.
Turning the Xone:K2's lower-left encoder with **L** active takes over from the
current speed and disables sync in one gesture. Further turns trim that speed;
**L + left press** restores original speed when unsynced and does nothing
while sync is on. An absolute `set <track> pitch` is relative to original
speed, not to the takeover speed.
While synced, nudge instead moves that deck's phase target: positive advances it, negative
delays it. At full nudge the target moves by 0.02 beats per shared beat (about
20 ms per second at any steady tempo). Release to zero to retain the correction;
the smooth speed correction settles back to the locked target tempo. Shared
BPM and other decks are unchanged. Paused, ended or starved playback does not
accumulate phase correction.
The daemon logs the retained `phase_offset` in beats at INFO when nudge
returns from a nonzero value to zero.

```text
set 1 nudge 1
set 1 nudge 0
get 1 phase_offset
set 1 phase_offset 0.125
track 1 deck phase reset
```

`phase_offset` is separate from the analyzer's `beat_offset`; it never edits the
shared analysis cache. Its range is -0.5..+0.5 beats, and continued nudging wraps
at half a beat. This adjusts beat phase, not bar/downbeat position. Direct
setting or resetting snaps on the next beat while a synced deck is playing,
unless phase snaps are disabled.
The correction survives pause, seek, cue recall, reanalysis, sync/tempo changes,
song switching and session save/restore. Each song has its own correction;
replacing the whole playlist resets it.

When sync is off or unavailable, pitch and temporary ±2% speed nudge work as
before; the stored phase correction is retained but ignored. For manual beatmatching:

```text
set 1 sync false
set 1 pitch -1.25
set 1 nudge 1
set 1 nudge 0
```

Manual pitch and nudge are smoothed; pitch changes pitch as well as speed.
Selections/seek prepare outside rendering; the old track remains usable until an
audio-side commit. Successful selection fades out and restores the selected
song's remembered position, play state, cue, manual speed, sync, grid and phase correction;
momentary nudge is cleared. Mixer, routing and inserts are retained. Newest
selection wins; selecting the active entry cancels a pending
selection. A failed load keeps current playback and reports the requested identity and error.

Mute continues transport. Stopping output freezes position without changing the
deck play flag; pending prepared changes commit when rendering resumes. While
playing, reaching the end loops the current song back to its beginning without
changing the cue or selecting another song. Seeking to the exact end (including
turning the position knob fully clockwise) also wraps while playing. While
paused, an end seek parks at the end; Play from there restarts at cue. Temporary
shortages fade to silence and hold position until matching data arrives.
Status progress is capped at 10 Hz. The [Deck Timeline](startup.md#deck-timeline)
above the F7 playlist shows a read-only waveform. There is no key lock/time
stretching, scratching, reverse, loop-point editing, or crossfader.

Routed generic MIDI input uses the following local deck mapping. Route the device
channel explicitly with `set <track> .midi_in <channel>`, then open its port
with `midi generic <port>`.
Other source types retain their usual MIDI behaviour.

| MIDI message | Deck action |
|---|---|
| Note 60 press | Toggle play/pause |
| Note 61 press | Recall cue and pause |
| Note 62 press | Set cue |
| Note 63 press/release | Hold/release negative nudge |
| Note 64 press/release | Hold/release positive nudge |
| Note 65 press | Toggle the deck loop |
| Note 66 press | Jump to the previous estimated phrase start |
| Note 67 press | Jump to the next estimated phrase start |
| CC 20, value 0..127 | Pitch linearly -16..+16 percent |
| CC 21, value 0..127 | Select across playable songs in BPM order (7-bit resolution) |
| CC 22, value 0..127 | Select from 1/32 to 32 bars in eleven knob zones, doubling the length at each step |

Note-off and velocity-zero note-on both release; opposing nudge holds cancel.
Closing the input, removing its channel route or replacing the deck clears held
nudge. MIDI Mix buttons are not nudge bindings.
With the sync-ready filter off, MIDI includes songs without a usable BPM at
the end. As analysis finishes, songs can move into BPM order; for CC 21 this
can change which song corresponds to a knob position.
Use CLI integer selection to address every entry in playlists larger than MIDI's
7-bit selection resolution.

Physical listening/manual-beatmatching acceptance on Linux and macOS and
read-ahead/deadline measurements on the intended Pi hardware remain unverified;
hardware-free rendering does not establish live hardware suitability.
