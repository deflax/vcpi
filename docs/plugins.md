# Plugins and Patches

[Documentation index](README.md)

## VST3 effect search and name resolution

- `track <n|master> fx` accepts a plugin **name** (e.g. `DragonflyRoomReverb`) or a
  full path (e.g. `/usr/lib/vst3/DragonflyRoomReverb.vst3`). Names are resolved by scanning
  known search directories.
- Search order: directories from `VST3_PATH`, then `VST_PATH`, followed by
  the working directory, the repository root, `~/.vst3`, `/usr/lib/vst3`, `/usr/local/lib/vst3`,
  `~/Library/Audio/Plug-Ins/VST3`, and `/Library/Audio/Plug-Ins/VST3`.
  The former repository/working-directory `vst3/` subdirectories are not searched automatically.
- Name matching: exact stem match first, then case-insensitive, then unique
  prefix match. Ambiguous names produce an error listing the candidates.
- Tab completion for `track <n|master> fx` lists detected plugin names.
- Install plugins compatible with your OS and CPU architecture in a standard
  user/system directory above, or set `VST3_PATH` or `VST_PATH` to a
  colon-separated list of additional plugin directories before starting the daemon.

## Cardinal/VCV helpers

- `track <n> vcv` looks for patch files in `patches/` by default.
- `track <n> vcv` does not auto-route channels; use `set <n> .midi_in <channel>` explicitly.
- Override the patch directory with `VCPI_PATCHES_DIR`. Without an override, use
  the working directory's `patches` if present, otherwise the checkout's.
- Override Cardinal plugin path with `CARDINAL_VST3_PATH`.
- Author patches in Cardinal with Host MIDI and Host Audio modules wired to the
  instrument. Both JSON and compressed `.vcv` projects are imported through
  Cardinal's VST3 `patch` state; a raw `.vcv` file is not a VST3 preset/state chunk.
  Unsupported plugin state interfaces report an error rather than falling back
  to an empty instance.
- Session saves capture the loaded plugin state, so restoring a current-format
  session does not require re-importing the original `.vcv` file.
- If `show audio` shows MIDI consumed but a track peak of zero, inspect the
  patch import and internal MIDI/audio wiring before changing output devices.

## plugdata/Pure Data helpers

- Install the **instrument** `plugdata.vst3` bundle from
  [plugdata v0.9.3-2](https://github.com/plugdata-team/plugdata/releases/tag/v0.9.3-2)
  for your OS and CPU architecture. The standalone app and `plugdata-fx.vst3`
  are not substitutes for this track source.
- Pi images built with `rpi-build/prepare-image.sh` install this pinned ARM64
  instrument bundle automatically at `/usr/local/lib/vst3/plugdata.vst3`.
  No manual plugin install, path override, or first-boot download is needed.
- Install the bundle in `~/.vst3`, `/usr/lib/vst3`, or `/usr/local/lib/vst3`
  on Linux, or `~/Library/Audio/Plug-Ins/VST3` or
  `/Library/Audio/Plug-Ins/VST3` on macOS. For another location, set
  `PLUGDATA_VST3_PATH` to the bundle's full path before starting the daemon.
  Repository-local and working-directory plugin folders are not searched
  automatically.
- `track <n> pd <patch_name[.pd]> [--name <label>]` loads from `patches/`,
  sharing `VCPI_PATCHES_DIR` with Cardinal. Absolute paths and nested patch names
  are accepted. Quote names containing spaces, or use unquoted multiword patch
  names; labels require `--name`.
- Import runs headlessly in a staged track process. Failure leaves the previous
  track intact. MIDI routing remains explicit: `set <track> .midi_in <channel>`.
- Patches must be UTF-8 Pure Data files, at most 16 MiB. Use MIDI objects such as
  `notein` and audio output such as `dac~`; there is no external audio-input path
  into an instrument track. The included `sine` patch is a velocity-sensitive
  monophonic sine instrument with 5 ms fades and a full-velocity peak of 0.6.
  `classic-subtractive-synth` keeps the tutorial's oversampled oscillator and
  `bob~` filter, with MIDI input and a self-contained amplitude/filter envelope
  (5 ms attack, 150 ms decay, 65% sustain, 180 ms release). Neither requires
  GUI interaction or the tutorial's `output~` / `adsr` abstractions.
  `poly-pad` is a self-contained eight-voice stereo
  pad with oldest-note stealing, velocity sensitivity, detuned saw oscillators,
  a sine body, and a 1.8 kHz low-pass filter. Its squared amplitude envelope has
  an 800 ms attack and 2200 ms release; hold notes for at least a second to hear
  the full swell. It uses only vanilla Pd objects, with no external assets.
- The importer recognizes plugdata's **0.9.3** state layout (the version reported
  by release v0.9.3-2). Other versions/layouts fail explicitly rather than
  silently loading an empty instance.
- Sessions capture the main patch in native plugin state, so restoration does
  not require its original `.pd` file. Relative abstractions, samples, and other
  dependencies are **not bundled**; keep them at their original locations.
  Custom externals must be supported by the installed plugdata build.

```text
track 1 pd sine
set 1 .midi_in 1
set master .out "Your output device" 1 2
note 1 60 --velocity 100 --duration-ms 500
```

Load the polyphonic pad and play it from MIDI channel 1:

```text
track 1 pd poly-pad
set 1 .midi_in 1
set master .out "Your output device" 1 2
note 1 60 --velocity 100 --duration-ms 3000
```

`poly-pad` exposes three plugdata automation controls, shared by all eight voices:

| MIDI Mix knob | Parameter | Default | Range |
|---|---|---|---|
| 1 | `cutoff` | 1800 Hz | 20–12000 Hz |
| 2 | `attack` | 800 ms | 1–5000 ms |
| 3 | `release` | 2200 ms | 1–10000 ms |

For example, `set 1 cutoff 950` changes the pad's filter and
`set 1 attack 350` shortens its fade-in. Attack applies to subsequent note-ons;
release applies to subsequent note-offs. Long envelopes still need time to play.
The MIDI Mix fader remains the track gain, not one of these patch controls.
Automation values are preserved in native plugin session state.
To edit oscillator detuning or output gain, open `patches/poly-pad.pd` in
Pure Data or plugdata and keep those settings matched across the eight voices.
The pad's output is 6 dB louder than the original example while retaining
headroom for chords. Reload it with `track 1 pd poly-pad` after updating
the file; a running instance or saved session can still contain the older patch.
In standalone Pure Data, enable DSP and configure a MIDI input; vcpi handles
audio processing when hosted in plugdata. The patch itself accepts all MIDI
channels, so use vcpi's routing to select which channel reaches the track.

### Colundi

`colundi` is a four-voice additive instrument with the 128 absolute pitches
from `Colundi-full-everyOne.scl` embedded in the patch. MIDI note 0 is 10.8 Hz
and MIDI note 78 is 440 Hz. The steps are uneven and do not repeat by octave.

| Preset | MIDI CC | Value | Sound |
|---|---:|---:|---|
| Sine (default) | 20 | 0–31 | One sine per note, sustained until release |
| Bell | 20 | 32–63 | Bright partials fade into a lingering low hum |
| Wood | 20 | 64–95 | A short, dry mallet strike with no long tail |
| Glass | 20 | 96–127 | A bright clink with a shimmering tail from closely spaced pitches |
| Pad | 21 | 0–31 | A slow, airy swell with a long release |
| Organ | 21 | 32–63 | A steady drawbar-like tone with a short release |
| Skin | 21 | 64–95 | A pitched drum strike with a low body and a short snap |
| Bass | 21 | 96–127 | A deep, gated bass with octave body and a short pluck |

Select a preset with the radio control in Pure Data or plugdata, or send
MIDI CC 20 or 21 from a controller on the routed channel when using vcpi.
A preset change affects only new notes. Bell, Wood, Glass, and Skin ring
out after note-off. All presets pick their partials from the same absolute
Colundi pitches.

```text
track 1 pd colundi
set 1 .midi_in 1
set master .out "Your output device" 1 2
note 1 78 --velocity 100 --duration-ms 800
```

For Bass, select the preset and try MIDI note 16, which layers a 45 Hz
fundamental with its 90 Hz octave. For Pad, hold notes for about a second
to hear the full swell.

In standalone Pure Data, open `patches/colundi.pd`, enable DSP, and select a
MIDI input. The `.scl` file is not needed at playback or session restore.

### TB-303-style acid bass

```text
track 1 pd tb-303 --name Acid
set 1 .midi_in 1
set master .out "Your output device" 1 2
note 1 36 --velocity 85 --duration-ms 150
note 1 36 --velocity 115 --duration-ms 150
```

Use a keyboard or MIDI sequencer for patterns. Separate notes retrigger the
filter envelope; a fresh note at velocity **100 or above** adds a short
cutoff and volume accent. For a slide, send the next note-on before the
previous note-off. The pitch glides over 60 ms without retriggering the
envelopes. Releasing the current note returns to the most recently held
note, if any.

| Parameter | Default | Range |
|---|---:|---|
| `cutoff` | 290 Hz | 60–4000 Hz |
| `resonance` | 3.2 | 0–3.9 |
| `envelope_amount` | 37 semitones | 0–72 semitones |
| `decay` | 260 ms | 50–1500 ms |
| `accent` | 0.65 | 0–1 |
| `waveform` | Saw | `0` saw, `1` pulse |
| `tune` | 0 semitones | −1 to +1 semitones |

Try `set 1 waveform 1` for pulse or `set 1 cutoff 180` for a darker bass.
The patch approximates the 303's response with a resonant nonlinear ladder;
it is not a circuit model and does not include the hardware pattern sequencer.

### Short notes

For short sequencer notes, use `sine` or `classic-subtractive-synth` rather
than the pad's slow swell. For example:

```text
track 1 pd classic-subtractive-synth
set master .out "Your output device" 1 2
note 1 60 --velocity 127 --duration-ms 100
```

`classic-subtractive-synth` exposes these plugdata automation controls through
the patch-native [`param` object](https://github.com/plugdata-team/plugdata/blob/v0.9.3/Resources/Patches/param-help.pd):

| MIDI Mix knob | Parameter | Default | Range |
|---|---|---|---|
| 1 | `cutoff` | 300 Hz | 20–12000 Hz |
| 2 | `resonance` | 2.5 | 0–4 |
| 3 | `envelope_amount` | 2000 Hz | 0–8000 Hz |

The envelope amount is added to the base cutoff according to the existing
filter envelope. Defaults preserve the original patch sound. For example,
`set 1 cutoff 1800` changes the base cutoff while the MIDI Mix fader still
controls the track's gain. plugdata's separate `volume` remains available to
`get`/`set`, but is excluded from automatic knob mapping.

Reload with `track 1 pd classic-subtractive-synth` to use the updated file.
Restoring an older session can bring back its embedded, pre-automation patch.

Both monophonic patches accept note-on/note-off on all MIDI channels and replace
the current note when a newer note arrives. Releasing a stolen older note does
not stop the newer one. Use `set <track> .midi_in <channel>` for external MIDI routing,
or `seq link <bank> <track>` for vcpi's internal sequencer. Reload a patch after
updating its file; previously saved sessions retain their embedded old version.

## Plugin Commands

| Command | Description |
|---|---|
| `track <track> deck <audio-file\|directory> [--name <label>]` | Replace the session-owned playlist and reset its song memory, initially paused |
| `track <track> vcv <patch_name> [--name <label>]` | Load Cardinal into track from `patches/<patch_name>.vcv` |
| `track <track> pd <patch_name[.pd]> [--name <label>]` | Load plugdata with a Pure Data patch from `patches/` or an absolute path |
| `track <track\|master> fx <path\|vst_name> [--name <label>]` | Load effect into track insert chain or master bus |
| `track <track> clear` | Clear instrument from track |
| `track <track\|master> fx clear <fx_index>` | Remove effect by index |
| `get <track> [name \| <listing flag>]` | List source and mixer controls, select a group, or read one exact parameter |
| `get <track> fx <fx_index> [name \| <listing flag>]` | Read track-effect controls, a selected group, or one exact parameter |
| `get master [fx_index] [name \| <listing flag>]` | With no arguments after `master`, list mixer gain, output and first effect controls if loaded; an explicit index selects just that effect |
| `get master .gain` / `set master .gain <value>` | Read or set mixer gain even without a master effect |
| `get <track> .focus` / `set <track> .focus on` | Read or select the shared focus from a numbered track, even when empty |
| `focus [<track>]` | Read the shared selection or focus a numbered track |
| `set <track> <name> <value>` | Set a source parameter or a built-in mixer parameter |
| `set <track> fx <fx_index> <name> <value>` | Set track-effect parameter |
| `set master <fx_index> <name> <value>` | Set master-effect parameter; explicit index required |
| `show <track>` | Show chain, routing, mixer, mapped controls, source metadata, diagnostics and the deck playlist with source folders and grid BPMs |
| `show <track> playlist` | Inspect full deck song titles, IDs and source paths |
| `show <track> fx <fx_index>` | Inspect a track effect's metadata; explicit 1-based index required |
| `show master fx <fx_index>` | Inspect a master effect's metadata; explicit 1-based index required |

VST effect names and paths may contain spaces: `track 1 fx My Reverb` loads the
effect named `My Reverb`. Quotes are also supported. Use
`track 1 fx My Reverb --name Reverb` to override the display label; trailing words
without `--name` are part of the plugin name, not a custom label.
Direct `track <n> vst` instrument loading is not supported. Track sources are
Cardinal/VCV (`vcv`), plugdata/Pure Data (`pd`), and audio decks (`deck`).
All source types use `--name <label>` for optional display labels. Quote VCV
patch names and deck paths containing spaces; positional
labels are not accepted. For example:

```text
track 1 pd sine --name "Sine Lead"
track 2 deck "/music/opening song.flac" --name "Deck B"
track 3 vcv "Warm Pad" --name Atmosphere
```


`get <track>` lists `Source controls:` followed by `Mixer:`. On any loaded track,
the leading-dot names `.gain`, `.low`, `.mid`, `.high`, `.mute`, and `.solo` select
[mixer parameters](cli.md#mixer-parameters), not plugin parameters. The Mixer row
`.focus` indicates whether this track is selected; move the selection with
`set <track> .focus on`. `.out` shows the [direct output](cli.md#hardware-outputs).
Bare effect reads list only the effect's musical controls.

Use one exact name to read a parameter, including MIDI helpers and unused slots.
Alternatively, use one listing flag: `--controls` (musical controls only),
`--settings`, `--midi`, `--unused`, or `--all`. Flags cannot be combined with
each other or with a name. Quote names or values containing spaces. Unknown names
produce an error.

Track effects require `fx <fx_index>`; an index alone does not select a track
effect. A numeric token immediately after `master` selects a 1-based effect.
`get master` shows mixer gain and output even without effects and includes the
first effect's controls when loaded. `get master <name>` reads the first effect
unless the name is `.gain` or `.out`. Use `set master <fx_index> <name> <value>`
to change an effect, or `set master .gain <value>` to change the mixer gain.

Examples (parameter names and choices depend on the loaded plugin):

```text
get 1
get 1 --settings
get 1 --all
get 1 cutoff_hz
get 1 fx 2
get 1 fx 2 wet
get 1 fx 2 --midi
get master
get master 2
get master 2 threshold_db
get master threshold_db
get master --unused
set 1 cutoff_hz 880
set 1 fx 2 wet 0.5
set master 2 threshold_db -6
help get
help set
```

Each parameter prints a line `  name = value`, with units when available.
When metadata is available, the same line ends with either
`  (range low .. high)` or `  (choices choice1, choice2)`. There are no
slider bars. An empty parameter list prints `  No parameters`.
`--all` emits `Plugin settings:`, `MIDI parameters:`, `Unused parameters:`,
and `Controls:` in that order. Track sources keep `Mixer:` at the end.
The interactive Rich table retains the section headings. Single-group flags
use the ungrouped format, including `No parameters` if empty.

`set` waits for the owning process to apply the change between render blocks
and prints the actual applied value, including plugin clamping. Plugin booleans
may use `true`/`false`; quote enum values containing spaces, for example
`set 1 transpose_semitones "24 semitones"`. `get` and `show`
read cached snapshots and never call live plugin getters. Track metadata is
captured at loading, chain edits, and explicit session-state capture, sequentially
with native rendering in that track's process. Master metadata capture requires
the output stream stopped. A parameter setter returns only its actual value,
raw/display delta, and acknowledgment—not a fresh catalog of all parameters.
Plugin-side changes between full captures can make diagnostics temporarily stale.

Parameter groups distinguish plugin controls from infrastructure:

- `controls`: musical controls, including legitimate zero values and
  non-automatable controls. Cardinal's 24 CV `Parameter N` controls remain here.
- `settings`: known plugdata bypass/program controls and Cardinal bypass/window
  settings, such as tooltips, cable opacity, and knob mode.
- `midi`: JUCE-generated `MIDI CC <channel>|<controller>` helpers and Cardinal's
  `MIDI Ch <channel> CC <controller>` bank.
- `unused`: plugdata slots whose raw labels begin with `(DISABLED)`.
- `all`: all four cached parameter groups, plus the mixer for track sources.

Plugin-specific grouping is identity-scoped; unrelated plugin controls are not
classified as settings or unused merely because of their name or value.
The plugdata rule follows its documented
[`(DISABLED)` parameter titles](https://github.com/plugdata-team/plugdata/blob/v0.9.3/Source/Utility/PluginParameter.h);
Cardinal's settings follow its
[host parameter definitions](https://github.com/DISTRHO/Cardinal/blob/26.02/src/CardinalPlugin.cpp).
These groups do not create patch connections: a Pure Data patch must export
automation controls, and Cardinal's host parameters must be wired inside the patch.
`get` and `set` offer the applicable mixer names. For plugins, `get` name
completion suggests controls and listing flags; use `get <target> --settings`
to discover settings. `set` offers controls and settings, excluding MIDI and
unused slots. Explicit MIDI names remain readable and writable; setting an unused
slot fails before any engine mutation. MIDI CC input, raw cached parameters, and native plugin state
chunks are unchanged. Controller mappings select from the controls group, skipping
settings, MIDI parameters, and unused slots. Exclusions beyond those groups belong
to each controller profile, not the shared parameter inventory.
The MIDI Mix profile skips plugdata's global `volume`: its fader controls vcpi's
track gain. The separate plugdata volume remains accessible through `get`/`set`.
The focused BeatStep Pro profile also skips plugdata's global `volume` when
mapping source-plugin and insert-effect controls; rotary 1 controls track gain
and rotary 2 controls track trim.
