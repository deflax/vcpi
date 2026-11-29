# vcpi Usage Reference

This reference covers command-line startup flags and interactive `vcpi>`
commands.

Source of truth:

- `src/vcpi/main.py`
- `src/vcpi/commands/cli.py` and the command-domain handlers beside it
- `src/vcpi/commands/help.py` (help topics)
- `src/vcpi/commands/completion.py` (shared interactive/socket completion)

## Conventions

- Tracks are **1-16**.
- MIDI channels are **1-16**.
- `fx_index` values are **1-based** in CLI commands.
- `master` means the global master effects bus.
- MIDI Mix has eight physical strips; Bank Left controls tracks **1–8** and Bank Right controls **9–16**.
- Hardware audio/MIDI port indexes are **0-based**; use the indexes printed by discovery.
- Closing a MIDI input uses its **1-based active-input number**, not its hardware port index.
- Main targets and values are positional; optional labels and modifiers use `--flags`.
- Quote paths, session names, labels, and device names containing spaces.
- Fixed-arity commands reject unexpected arguments. Options cannot be silently ignored.

## Startup Modes

| Command | What it does |
|---|---|
| `./vcpid` | Starts headless server mode; creates `.venv` and synchronizes dependencies |
| `./vcpi` | Connects interactive client mode; creates `.venv` and synchronizes dependencies |
| `python -m vcpi serve` | Starts headless server with Unix socket control |
| `python -m vcpi cli` | Connects to a running headless server |

Server startup displays the vcpi logo regardless of `LOG_LEVEL`, before
initializing the host.

Both launchers install the application in editable mode when the environment is
new, `requirements.txt` or `pyproject.toml` changes, or imports point to another
checkout. Successful installs are recorded in `$VENV_DIR/.vcpi-requirements.txt`
and `$VENV_DIR/.vcpi-pyproject.toml` (`VENV_DIR` defaults to the repo `.venv`).
Unchanged metadata and a matching import location skip installation; failed
installs stop startup and are retried on the next launch. Direct Python startup
requires `.venv/bin/python -m pip install -e .` first; it does not install anything.

Default socket path (server and client):

```text
$XDG_RUNTIME_DIR/vcpi/vcpi.sock
# fallback: /tmp/vcpi-<uid>/vcpi.sock
# root fallback: /run/vcpi/vcpi.sock
```

### Command history

The interactive client saves commands to `~/.config/vcpi/history` as you enter
them. History survives client disconnects and `vcpid` restarts and is shared by
clients running as the same user. Use **Up/Down** to browse previous commands or
**Ctrl-R** to search them. Piped/non-interactive commands are not saved.

History is separate from saved sessions, so `--no-restore` does not clear it.
To clear it, close your clients and delete `~/.config/vcpi/history`.

## Host Startup Flags

These flags apply when starting the host server (`python -m vcpi serve`).

| Flag | Default | Description |
|---|---|---|
| `--sample-rate <hz>` | `44100` | Positive integer audio sample rate in Hz; startup-only |
| `--buffer-size <frames>` | `512` | Positive integer buffer size in frames; startup-only |
| `--bpm <value>` | restored, otherwise `120.0` | Positive finite tempo in beats per minute |
| `--link` / `--no-link` | restored, otherwise off | Explicitly enable or disable Ableton Link |
| `--clock-source <source>` | restored, otherwise `auto` | Timing authority: `auto`, `internal`, `link`, or `beatstep` |
| `--midi-input <port> [port ...]` | restored | MIDI input indexes or quoted names; repeatable, occurrences accumulate |
| `--midimix-input <port>` | restored | MIDI Mix input index or quoted name |
| `--midimix-output <port>` | restored | MIDI Mix output index or quoted name (LED feedback) |
| `--beatstep-input <port>` | restored, otherwise discovered | Dedicated BeatStep Pro input index or quoted name |
| `--output <device>` | restored, otherwise unopened | Start audio on this output index or quoted name, overriding the saved output |
| `--session <path>` | `~/.config/vcpi/session.json` | Automatic session file path |
| `--no-restore` | off | Skip restoring the automatic session at startup |

When running `serve`, vcpi automatically reopens a saved audio output after
restoring the session. An explicit `--output` starts that device instead, without
opening the saved device first, including with `--no-restore`. A fresh session
without a saved or explicit output stays stopped; use `audio start [device]`.
This restores the previous saved-output behavior: no separate running/stopped
flag is stored, so even an output stopped before saving is reopened on restart.

Precedence for tempo, timing source, Link, and device connections is **defaults → restored
session → explicit startup options**. Overridden saved connections are not
opened first. Explicit `--midi-input` replaces the saved input selection; use
multiple values or repeated occurrences to open several inputs. Sample rate and
buffer size come from startup options/defaults, not the session.

```bash
./vcpid --sample-rate 48000 --buffer-size 512 --bpm 128 --no-link
./vcpid --midi-input 0 --midi-input "Keyboard MIDI" --output "USB Audio"
```

Only one server instance per user is allowed. If a server is already running
(e.g. via systemd `payload.service`), `./vcpid` will refuse to start and
print the existing PID. Connect to the running instance with `./vcpi` instead.
The PID file is stored at `~/.config/vcpi/vcpi.pid`.

Startup logging level is controlled by environment variable `LOG_LEVEL`.
Core and `./vcpid` defaults are `INFO` if unset, showing activity messages,
warnings, and errors without DEBUG noise. The Raspberry Pi `payload.service`
explicitly sets `LOG_LEVEL=INFO`. An explicit `LOG_LEVEL=WARNING` hides INFO.

From a connected client, use `debug` to inspect the current daemon logging level,
`debug on` to enable DEBUG, and `debug off` to return to INFO without restarting.
The change applies to the daemon, live audio/track workers, and subsequently
created workers. It lasts until the daemon exits and does not edit service or
shell configuration. Logs remain in the daemon terminal or service journal,
not in the client response. Use `help debug` for command help.

Applied mixer changes (gain, EQ, mute, and solo) and source/FX parameter
changes still appear at INFO. Each control reports its latest applied value
after about 300 ms of quiet, rather than logging every MIDI event. Deck seeks,
cue recalls, and song selections report only after the deck confirms the change.
Song selection logs include the committed playlist index and song title.

### Setting lifetime

| Settings | Lifetime and source |
|---|---|
| Sample rate, buffer size, socket, automatic session path | Startup options; restart the daemon to change |
| Instruments/effects, mixer, routing, tempo, Link, sequences, device targets | Session state; explicit startup options override matching restored settings |
| `debug on` / `debug off` | Current daemon and workers only; not saved in sessions |
| `LOG_LEVEL`, `VST3_PATH`, `VST_PATH`, `VCPI_PATCHES_DIR`, `CARDINAL_VST3_PATH`, `PLUGDATA_VST3_PATH` | Environment inherited at startup; runtime commands do not edit shell/service configuration |


Raw native/plugin stdout and stderr (including ALSA/JACK probing and plugin
print statements) are discarded unless DEBUG is enabled. With `debug on`, they
stream to the daemon terminal with `[daemon]`, `[audio]`, or `[track N]` prefixes.
There are no vcpi per-process log files or replay buffers. `debug off` stops
streaming and discards subsequent raw output; structured vcpi activity messages,
warnings, and errors continue to appear. Long or unterminated lines may be split into bounded
prefixed fragments. Existing service-journal retention is managed by systemd,
not by vcpi.

To see runtime startup diagnostics, use `LOG_LEVEL=DEBUG ./vcpid` before the
daemon starts. The launcher's native CMake configure and build output always
streams with `[build]` prefixes, regardless of `LOG_LEVEL`, including on the
first launch. Failed builds report the failing command and stop startup.

VST3 effect search and name resolution:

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

Cardinal/VCV helpers:

- `track <n> vcv` looks for patch files in `patches/` by default.
- `track <n> vcv` does not auto-route channels; use `midi link <ch> <track>` explicitly.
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
- If `audio diagnose` shows MIDI consumed but a track peak of zero, inspect the
  patch import and internal MIDI/audio wiring before changing output devices.

plugdata/Pure Data helpers:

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
  track intact. MIDI routing remains explicit: `midi link <ch> <track>`.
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
midi link 1 1
audio start
note 1 60 --velocity 100 --duration-ms 500
```

Load the polyphonic pad and play it from MIDI channel 1:

```text
track 1 pd poly-pad
midi link 1 1
audio start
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

### TB-303-style acid bass

```text
track 1 pd tb-303 --name Acid
midi link 1 1
audio start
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
audio start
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
not stop the newer one. Use `midi link <ch> <track>` for external MIDI routing,
or `seq link <bank> <track>` for vcpi's internal sequencer. Reload a patch after
updating its file; previously saved sessions retain their embedded old version.

Examples:

```bash
LOG_LEVEL=INFO ./vcpid
LOG_LEVEL=WARNING python -m vcpi serve
```

Server/client specific:

| Mode | Flag | Default | Description |
|---|---|---|---|
| `serve` | `--socket <path>` | auto (see above) | Unix socket to bind |
| `cli` | `--socket <path>` | auto (see above) | Unix socket to connect to |

## Interactive Commands

Type `help` for commands grouped by purpose. System-related groups come first:
save & load sessions; status, signal & logging; and help, exit & shutdown.
A horizontal separator follows these groups. The overview command, `show`,
appears next, immediately before instruments & effects; then Mixer;
audio devices & output; MIDI ports & routing; and sequencing, tempo & Link.
The separator appears in both plain and interactive output.
Commands follow an explicit order within each group: `save`, `load`; `status`,
`ps`, `deps`, `debug`; `help`, `about`, `quit`, `shutdown`; `show`; `track`, `get`,
`set`; `gain`, `solo`, `mute`, `focus`; `audio`; `midi`, `midimix`, `beatstep`, `note`; and
`tempo`, `clock`, `transport`, `ableton`, `seq`. The `exit` alias appears in the description of `quit`, not as a
separate row; it remains available as a command and completion.
Use `help <command>` for detailed syntax, defaults, and usage. Nested topics
such as `help track deck`, `help audio start`, and `help midi input close`
focus on one operation; Tab completes valid topics. Unknown topics are errors.
The interactive overview uses one compact table, with a different colour for each
category's heading and command names; descriptions remain neutral. Descriptions
wrap to the terminal width; detailed help remains readable plain text.

The interactive client uses `prompt_toolkit` for the `vcpi>` command line
and Rich for terminal presentation. `help`, `get`, `status`, and
`show` use tables. Bare `show` prints a compact overview at the prompt.
Piped output remains plain text.
Other responses, including `help <command>`, retain their text.

- Up/Down recall commands from the current client session.
- `Ctrl-C` cancels the current input without disconnecting.
- `Ctrl-D` on an empty prompt disconnects; `quit` and `exit` also disconnect.
- Redirected input or output uses the plain-text client, without Rich formatting.
- For direct Python startup, install the package with `.venv/bin/python -m pip install -e .`.

When connected with `./vcpi` (or `python -m vcpi cli`), press `Tab` after a
command or partial argument to show matching choices. Suggestions come from the
daemon's shared command grammar and cached state, not a separate client-side
command list. Tab does not execute commands, start audio, or read live plugin
parameters.

| Context | Suggestions |
|---|---|
| Command name / `help` | Available commands and help topics |
| `focus` | Track numbers 1–16 (not master) |
| `audio` / `audio start` | Subcommands and cached output-device indexes |
| `midi` / `midimix` / `beatstep` | Subcommands, port directions, current hardware indexes, and opened-input close indexes |
| `midi link` / `midi cut` | MIDI channels and routing tracks |
| `seq` | Actions, sequence banks, and target tracks |
| `ableton` / `debug` | Link actions and debug on/off |
| `clock` / `transport` | Timing authority and transport actions |
| `gain` / `mute` / `solo` / `note` | Track targets, mixer states, and note option flags; `gain` also offers `master` |
| `track` | Track types, installed plugins, patch names, sample packs/samples, and loaded effect indexes for `fx clear` |
| `show` / `get` / `set` | View or plugin targets and actual loaded effect indexes |
| `get` parameter names | Cached musical controls and `--controls`, `--settings`, `--midi`, `--unused`, `--all` |
| `get <target> <listing flag>` | No further arguments |
| `set` parameter names | Cached controls and plugin settings; no MIDI or unused slots |
| `set` value | Boolean literals and enum choices, quoted when necessary |
| `save` / `load` | Saved session names from the daemon's sessions directory |
| `ps` | `--all`, `--cpu`, and `--mem`; conflicting/used options are not offered |

Incomplete quotes and multiword plugin/enum names are completed as a whole,
without duplicating words already typed. Session names containing spaces are
quoted on insertion. Arbitrary gain, tempo, note, velocity, and duration values are not
guessed. Commands without arguments have no additional suggestions; unavailable
hardware or empty plugin/effect lists may also yield no choices.

### Plugin Commands

| Command | Description |
|---|---|
| `track <track> deck <audio-file\|directory> [--name <label>]` | Replace the session-owned playlist and reset its song memory, initially paused |
| `track <track> vcv <patch_name> [--name <label>]` | Load Cardinal into track from `patches/<patch_name>.vcv` |
| `track <track> pd <patch_name[.pd]> [--name <label>]` | Load plugdata with a Pure Data patch from `patches/` or an absolute path |
| `track <track\|master> fx <path\|vst_name> [--name <label>]` | Load effect into track insert chain or master bus |
| `track <track> clear` | Clear instrument from track |
| `track <track\|master> fx clear <fx_index>` | Remove effect by index |
| `get <track> [name \| <listing flag>]` | Read instrument controls, a selected group, or one exact parameter |
| `get <track> fx <fx_index> [name \| <listing flag>]` | Read track-effect controls, a selected group, or one exact parameter |
| `get master [fx_index] [name \| <listing flag>]` | Read master-effect controls, a selected group, or one exact parameter; index defaults to 1 |
| `set <track> <name> <value>` | Set instrument parameter |
| `set <track> fx <fx_index> <name> <value>` | Set track-effect parameter |
| `set master <fx_index> <name> <value>` | Set master-effect parameter; explicit index required |
| `show <track> [--details]` | Show chain, routing, mixer, mapped controls and deck playlist with current entry and detected BPMs; details adds metadata, diagnostics and playlist paths |
| `show <track> fx <fx_index> [--details]` | Inspect a track effect; details adds full metadata; explicit 1-based index required |
| `show master fx <fx_index> [--details]` | Inspect a master effect; details adds full metadata; explicit 1-based index required |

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


For `get`, omit `name` to list musical controls, or supply a single exact name
to read any cached parameter, including MIDI helpers and unused slots.
Alternatively, use one listing flag: `--controls` (the default), `--settings`,
`--midi`, `--unused`, or `--all`. Flags affect listing only; they cannot be
combined with each other or with a parameter name. Use parameter names from the
listing; quote names or values containing spaces. An unknown name produces an error.
Track-effect targets require
`fx <fx_index>`; an index alone is not a track-effect target.
In `get master`, a numeric token immediately after `master` is always an
effect index, not a parameter name. With no index, `get master` and
`get master <name>` read the first master effect. All `set` forms require
both a name and a value, and `set master` requires an explicit effect index.
Do not add extra target or name arguments.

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
`--all` emits `Controls:`, `Plugin settings:`, `MIDI parameters:`, and
`Unused parameters:` sections, preserving the same parameter rows within each.
The interactive Rich table retains those section headings. Single-group
listings use the normal ungrouped format, including `No parameters` if empty.

`set` waits for the owning process to apply the change between render blocks
and prints the actual applied value, including plugin clamping. Boolean values
may use `true`/`false`; quote enum values containing spaces, for example
`set 1 transpose_semitones "24 semitones"`. `get` and `show`
read cached snapshots and never call live plugin getters. Track metadata is
captured at loading, chain edits, and explicit session-state capture, sequentially
with native rendering in that track's process. Master metadata capture requires
the output stream stopped. A parameter setter returns only its actual value,
raw/display delta, and acknowledgment—not a fresh catalog of all parameters.
Plugin-side changes between full captures can make diagnostics temporarily stale.

Parameter groups distinguish plugin controls from infrastructure:

- `controls` (default): musical controls, including legitimate zero values and
  non-automatable controls. Cardinal's 24 CV `Parameter N` controls remain here.
- `settings`: known plugdata bypass/program controls and Cardinal bypass/window
  settings, such as tooltips, cable opacity, and knob mode.
- `midi`: JUCE-generated `MIDI CC <channel>|<controller>` helpers and Cardinal's
  `MIDI Ch <channel> CC <controller>` bank.
- `unused`: plugdata slots whose raw labels begin with `(DISABLED)`.
- `all`: every cached parameter, separated into the four groups above.

Plugin-specific grouping is identity-scoped; unrelated plugin controls are not
classified as settings or unused merely because of their name or value.
The plugdata rule follows its documented
[`(DISABLED)` parameter titles](https://github.com/plugdata-team/plugdata/blob/v0.9.3/Source/Utility/PluginParameter.h);
Cardinal's settings follow its
[host parameter definitions](https://github.com/DISTRHO/Cardinal/blob/26.02/src/CardinalPlugin.cpp).
These groups do not create patch connections: a Pure Data patch must export
automation controls, and Cardinal's host parameters must be wired inside the patch.
`get` name completion suggests controls and the listing flags; use
`get <target> --settings` to discover setting names. `set` name completion
includes controls and settings, excluding MIDI and unused slots. Explicit MIDI
names remain readable and writable; setting an unused slot fails before any
engine mutation. MIDI CC input, raw cached parameters, and native plugin state
chunks are unchanged. Controller mappings select from the controls group, skipping
settings, MIDI parameters, and unused slots. Exclusions beyond those groups belong
to each controller profile, not the shared parameter inventory.
The MIDI Mix profile skips plugdata's global `volume`: its fader controls vcpi's
track gain. The separate plugdata volume remains accessible through `get`/`set`.
The focused BeatStep Pro profile also skips plugdata's global `volume` when
mapping source-plugin and insert-effect controls; rotary 1 controls track gain
and rotary 2 controls track trim.

### Track Focus

| Command | Description |
|---|---|
| `focus` | Report the current selection as `Focused track: N` |
| `focus <1-16>` | Select a track and report the resulting focus |

Focus belongs to the application and is shared by the CLI and controllers.
It starts at track 1, accepts empty tracks, and does not change MIDI routing,
playback, song selection or transport. Invalid or excess arguments leave focus
unchanged. Focus is saved and restored with sessions; older sessions default to track 1.

### Deck Commands

Decks play continuous tracks. They detect a beat grid automatically and follow
the global tempo and beat phase by default,
using the selected timing authority (internal, BeatStep Pro MIDI, or Ableton Link).
Play/pause is still controlled per deck, independently of global transport
start/stop. Create up to sixteen ordinary mixer tracks:

```text
track 1 deck "/music/Live Set" --name Deck-A
track 2 deck /music/other.mp3 --name Deck-B
tempo 120
audio start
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
`--name` is supplied. A new list starts paused at zero on its first sync-ready
entry by default, or its first entry with `--no-sync-filter`.

Use `track 1 deck "/music/Live Set"` to load a directory's supported WAV, AIFF,
MP3 and FLAC files in filename order. Subdirectories and unsupported files are
ignored; a directory with no supported audio files reports an error. Symlinks
resolving to the same file produce only one entry within the new list.

**Sync-ready filtering is enabled by default.** Loading scans from the initial
entry for a readable file with a reliable detected beat grid. Unreadable files
and rejected grids are skipped; if none qualify, loading reports an error and
retains any existing source. Entries are never removed or renumbered.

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
Pending entries become selectable as background analysis finishes. Explicit
`set <track> index <n>` may prioritize analysis of a pending entry, but an
unreliable result is rejected before switching and the current audio continues.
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

Each song independently remembers position, play/pause, cue, pitch, sync and
phase correction. Switching away captures its state; switching back resumes
that remembered state. Unvisited songs start paused at zero with default
settings. Beat detection uses the source-validated analysis cache, so returning
to a song retains its detected BPM/grid without sharing another song's phase
correction. Momentary nudge is reset, not remembered.

```text
show 1 --details
set 1 index 2
save live-set
```

`show 1` lists playlist titles, 1-based indexes and detected BPMs, marking the
current entry and any different requested selection. `show 1 --details` adds paths.
To change the songs, replace the whole playlist with `track 1 deck <path>`.
Use `track 1 clear` to remove the whole deck.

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
| `get 1` | Deck control values, units and ranges, including seek position |
| `show 1` | Cached deck transport, current entry, ordered playlist with detected BPMs, requested/active sync and errors |
| `show 1 --details` | Full cached deck diagnostics, requested versus applied selection, detected grid and playlist paths |
| `track 1 deck reanalyze` | Pause at the current position, discard this song's cached grid and run detection again |
| `set 1 index 2` | Request playlist entry 2 on mixer track 1; acknowledgement means accepted, not loaded |
| `track 1 deck <audio-file|directory> [--bpm-hint <bpm>] [--no-sync-filter] [--name <label>]` | Replace the playlist; default sync-ready selection, optional manual-audio opt-out and expected median tempo; retain mixer, routing and inserts |
| `track 1 clear` | Remove the whole deck |
| `set 1 seek 90` | Set position in source seconds, bounded to duration; retain play/pause state |
| `set 1 play true` / `set 1 play false` | Queue a phase-aligned start when synced, otherwise play immediately; pause at the current position or cancel a queued start |
| `set 1 sync true` / `set 1 sync false` | Follow global/Link tempo and beat phase / use manual pitch and nudge |
| `set 1 pitch -1.25` | Vinyl-style speed and pitch, -16 to +16 percent |
| `set 1 nudge 1` / `set 1 nudge 0` | Move the phase target while synced; temporary ±2% speed when unsynced; release to zero |
| `track 1 deck seek 90` | Seek in original-track seconds, bounded to track duration; retain play state |
| `track 1 deck cue set` | Store current source position without moving |
| `track 1 deck cue` | Recall cue and pause |
| `get 1 phase_offset` / `set 1 phase_offset 0.125` | Read / set per-song phase correction in beats, -0.5..+0.5; positive advances the deck |
| `track 1 deck phase reset` | Clear phase correction without pausing or changing shared BPM |
| `get 1 loop` | Read whether looping is requested (true while armed, looping, or resizing; false when off or exiting) |
| `set 1 loop true` / `set 1 loop false` | Arm or disarm without toggling an existing request |
| `track 1 deck loop` | Arm or exit a downbeat-aligned source loop |
| `set 1 loop_bars 4` | Set the loop length to 1, 2, 4, 8, 16 or 32 bars (default 16) |

A loop starts on the next shared downbeat, four beats per bar. The deck must
be playing and have a reliable source beat grid and a shared clock. If a controller's
loop request is rejected, the daemon logs the reason and the deck remains usable.
A loop cannot extend past the end of the song. Press the same button again before
the start to cancel, or during the loop to play straight through the current
loop end. `set <track> loop false` does the same without toggling back on if
repeated. Re-arming while an exit is queued also lets playback continue without
wrapping and takes a fresh loop start at the next shared downbeat.
`show <track>` reports the actual loop state and selected length.

Changing `loop_bars` keeps the original start. A shrink that would leave the
playhead at or past the new end takes effect on the next downbeat, when the
playhead jumps back to the start. The latest size wins; queuing an exit cancels
the pending resize. Pausing, seeking, or changing songs clears the loop.
Sessions save the selected loop size, the current loop and its source start,
and any queued resize or exit. A restored armed loop or queued resize uses the
next downbeat of the restored clock. If the saved song cannot be used or its
loop no longer fits, the loop is cleared but the selected size is kept.

On the Arturia BeatStep Pro in CONTROL mode, focus a deck with its step button
or the MIDI Mix strip's Rec Arm. Rotary **8** steps through playlist entries;
**5** seeks through the song, **6** makes fine seek adjustments, and **3** sets
phase correction (−0.5 to +0.5 beats; absolute CC 63 and 64 both set zero).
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

`nudge` remains a momentary control available via `set` and routed MIDI notes.
With active sync, it moves the phase target only while audio is advancing.
Without sync, it temporarily changes speed by up to ±2%.

`get <track>` lists the deck's exposed controls, just like other sources;
`get <track> <parameter>` reads one value. The `pitch` row keeps the manual
setting and adds effective pitch as a percentage derived from cached playback
speed, including sync and nudge; the listed range applies to the manual control.
`get 1 seek` reads position and `set 1 seek <seconds>` moves it while preserving play/pause.
`track 1 deck seek <seconds>` is equivalent. MIDI seek mappings are unchanged.
While playing, a seek keeps the old position audible until the newest target
is ready, then blends into it over 5 ms without waiting for a beat. Seeking
while paused stays silent.
Use `show <track>` for operational info: title, transport, detected BPM, manual
and effective pitch, requested versus active sync and any load, analysis or sync
errors. Decks also show the whole ordered playlist with per-entry detected BPMs.
`(current)` marks the applied entry, even while another entry is `(requested)`.
Playlist entries show `pending analysis`, `analyzing` or `unavailable` until a
reliable BPM is known; unreadable or beatless entries never display 0 BPM.
Detected BPM is the source tempo, distinct from shared/global playback tempo.
Add `--details` for full transport/grid diagnostics (including confidence and
offsets), requested versus applied selection and playlist paths. Both views
read cached state without waiting for analysis or reading files. Empty `error`
or `sync_error` fields are normal when no error is present.

Queen Mary DSP analyzes the entire selected file off the render thread, using
complex-domain spectral onset detection and tempo tracking. vcpi fits a constant
tempo and phase from supported stable beat regions; the old energy-envelope
detectors are no longer used. Analysis normalizes its private input to 22.05 kHz
with a 512-frame FFT and 256-frame hop; this never resamples or filters the
playback signal. Source audio is decoded in chunks, not retained in full.

After preparing the selected entry, the deck analyzes the remaining playlist
entries in the background, reusing source- and BPM-hint-validated cache results.
Selection, seek and reanalysis take priority; background analysis does not
change selection, position or play/pause. A failed background entry is marked
unavailable without stopping another entry's playback. BPMs update in the
published status as analysis finishes; `show` itself never starts analysis.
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

Status reports `bpm`, `beat_offset` (source seconds modulo a beat),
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
case `selected_bpm` is the full-time tempo shown by deck status. `candidate_bpm`,
region comparisons, beat counts and confidence continue to describe the fitted
base pulse before that preference.
Explicit BPM hints also select an octave after the base fit, without changing
those base-fit metrics; deck status shows the selected tempo. If a hinted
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
render thread. It retains position, cue, pitch, nudge, sync, `phase_offset`,
playlist and effects; it does not resume playback automatically. Once status is `ready`, use
`set 1 play true` to resume. Like a seek or selection, activating the prepared
result requires an audio render block; if audio output is stopped, start it to
complete activation. Cache-removal or analysis errors appear in compact `show 1`
output; use `show 1 --details` for full diagnostics.

Other decks and other songs' cache entries are not cleared. An already-loaded
deck retains its own in-memory result until reloaded or reanalyzed. No music,
file timestamps, or playlist data are changed, and no daemon restart is needed.
A fresh analysis can still return “No reliable beat grid”; that result is cached
again. Set `XDG_CACHE_HOME` before daemon startup to choose a different cache root;
relative values are ignored.

Set the target with `tempo 128`; enable Link normally to follow its shared
timeline instead. Local tempo changes preserve beat continuity. Sync matches
tempo and gradually corrects beat phase, rather than jumping the source cursor;
allow a few seconds to settle after starting, seeking or changing tempo.
Supported target/source tempo ratios are 0.5–2.0, with up to ±8% temporary phase
correction. Unsupported ratios report an error and leave playback manual.
This aligns beats, not automatically detected bar/downbeat or musical phrases.

Sync uses vinyl-style speed/pitch changes, **not key lock or time stretching**.
While sync is active it owns playback speed and ignores stored manual pitch.
Nudge instead moves that deck's phase target: positive advances it, negative
delays it. At full nudge the target moves by 0.02 beats per shared beat (about
20 ms per second at any steady tempo). Release to zero to retain the correction;
the smooth speed correction settles back to the locked target tempo. Shared
BPM and other decks are unchanged. Paused, ended or starved playback does not
accumulate phase correction.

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
song's remembered position, play state, cue, pitch, sync and phase correction;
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
Status progress is capped at 10 Hz. There is no key lock/time stretching,
scratching, reverse, loop-point editing, waveform UI or crossfader.

Routed generic MIDI input uses the following local deck mapping. Route the device
channel explicitly with `midi link <channel> <track>`, then open its input port.
Other source types retain their usual MIDI behaviour.

| MIDI message | Deck action |
|---|---|
| Note 60 press | Toggle play/pause |
| Note 61 press | Recall cue and pause |
| Note 62 press | Set cue |
| Note 63 press/release | Hold/release negative nudge |
| Note 64 press/release | Hold/release positive nudge |
| Note 65 press | Toggle the deck loop |
| CC 20, value 0..127 | Pitch linearly -16..+16 percent |
| CC 21, value 0..127 | Nearest playlist selection 1..N (7-bit resolution) |
| CC 22, value 0..127 | Select 1, 2, 4, 8, 16 or 32 loop bars in six equal knob zones |

Note-off and velocity-zero note-on both release; opposing nudge holds cancel.
Closing the input, removing its channel route or replacing the deck clears held
nudge. MIDI Mix buttons are not nudge bindings.
Use CLI integer selection to address every entry in playlists larger than MIDI's
7-bit selection resolution.

Physical listening/manual-beatmatching acceptance on Linux and macOS and
read-ahead/deadline measurements on the intended Pi hardware remain unverified;
hardware-free rendering does not establish live hardware suitability.

### Mixer Commands

| Command | Description |
|---|---|
| `gain <track\|master> [value]` | Read or set linear gain (0.0–1.0) |
| `mute <track> [on\|off\|toggle]` | Set mute explicitly; omitted state toggles |
| `solo <track> [on\|off\|toggle]` | Set solo explicitly; omitted state toggles |
| `show [all\|midi\|controls\|audio\|1-16\|master] [--details]` | Print a compact cached view at the prompt |

`gain 1` reads without changing state. `mute 1 on` and `solo 1 off` are
idempotent; bare `mute 1` and `solo 1` are convenient toggle shortcuts.

### Audio Commands

All audio operations are subcommands of `audio`:

| Command | Description |
|---|---|
| `audio start [device]` | Start audio using the preferred/restored output, or select an index or quoted full name; report opened device/backend |
| `audio stop` | Stop audio engine |
| `audio devices` | List audio devices, channel capacities, and backend; mark the active or last-opened entry |
| `audio diagnose` | Show opened output, mixer controls, realtime scheduling, MIDI delivery counters, and lifetime signal peaks |

The daemon spawns an audio-output process and a persistent native process per
loaded track. Command parsing/display work, MIDI ports, Link, sequencing, and
session-file I/O remain in Python. Each track's C++ render thread owns its
instrument and insert effects; the C++ PortAudio callback owns mixing and
master FX. Neither rendering path calls Python or acquires the GIL. The callback
never waits for track rendering, command responses, display work, or filesystem
operations. Python API entry points constructing `VcpiCore` must use the usual
`if __name__ == "__main__":` spawn guard.

`audio devices` displays the cached device catalog, refreshed at audio-owner
startup and while stopped during `audio start`/`audio stop`. After replugging
devices, stop audio before using the catalog's current indexes.
The catalog includes input-only devices; choose an entry with at least two
output channels for stereo playback. Channel capacities come from PortAudio's
device metadata, including CoreAudio devices on macOS.

`audio start` without an argument uses PortAudio's default output. After a
successful start, vcpi prints the opened entry as `[index] name` with its
backend. The same index/name appears in `status`, `audio diagnose`, and the
`show` output views; `audio devices` marks it `[active]`. Once stopped, the
cached identity is retained as the last-opened device, not an active stream.
The identity changes only after a replacement stream starts successfully.

On ALSA, a device named `default` is a system alias: PortAudio does not identify
the physical output behind it. vcpi labels that limitation explicitly rather
than guessing a sound card. To select an unambiguous hardware output, use
`audio devices`, then `audio start <index>` for the desired stereo output
entry. Full names containing spaces are also accepted without quotes:
`audio start USB Audio Device`.

Running `audio start` again stops and closes the previous output stream before
opening the new one, including when changing devices. If opening or starting
the replacement fails, audio remains stopped.

#### Diagnosing a running but silent engine

`audio diagnose` reads native engine/track transport counters and cached track
metadata through the audio owner's control channel. It does not inspect plugins,
refresh the device catalog, or stop rendering. The output includes the selected
output index/name/backend, running state, master gain, callback errors/underruns,
output and track realtime scheduling, and each loaded track's gain, mute/solo
state, worker failure, missing blocks, and:

- **MIDI sent / consumed / pending:** messages published to that track's native
  MIDI FIFO, messages dequeued by its renderer, and messages still queued.
  Consumption establishes delivery to the renderer, not that the instrument
  accepted the note or produced sound.
- **Track audio peak:** highest absolute rendered sample after track inserts,
  before mixer gain/mute/solo.
- **Output peak:** highest absolute final sample submitted to the output
  callback's device buffer, after mixing, master FX/gain, clipping, and failure
  silencing. This does not measure what the physical speakers play.

Long worker errors are shortened in status and diagnostics, preserving both
the opening context and the final cause.

Peaks are **cumulative high-water marks**, not current meters: the output peak
is retained since audio-owner creation, and each track peak since that track's
transport was created. A short test note remains visible after its note-off.
Stopping/restarting audio or changing gain does not reset them. Replacing a track
starts that track's peak anew; restarting the daemon creates a new output owner.
An already nonzero peak cannot prove that a later note produced sound, and an
unchanged peak may simply mean that the later signal was quieter.

For a concrete test, use an already loaded instrument track and take before/after
snapshots (replace `1` with its track number):

```text
vcpi> audio diagnose
vcpi> note 1 60 --velocity 100 --duration-ms 1000
# Wait at least a second for the note and note-off to reach the renderer.
vcpi> audio diagnose
```

Compare the MIDI counters and inspect the signal chain in order:

1. If output is not running or a worker failure is reported, address that
   failure first. Zero render errors alone do not establish an audible signal.
2. If that track's sent count does not advance, the test did not reach its native
   MIDI FIFO. If sent advances but consumed does not catch up and pending
   remains nonzero, delivery is stalled before the track renderer.
3. If consumed advances but the track peak is still zero, the rendered track has
   not produced a nonzero sample during its lifetime. Inspect the instrument's
   preset/note range and track insert chain; correct MIDI delivery is not enough.
4. If the track peak is nonzero but output peak is still zero, inspect track gain,
   mute, other tracks' solo flags, master gain, and master FX. A solo on another
   track can exclude this track even when its own `solo` flag is false.
5. If output peak is nonzero but playback remains inaudible, native output has
   produced signal at some point. Check the displayed selected device against
   the intended speakers/headphones, then macOS/device volume, output routing,
   and physical connections. This result does not certify the current note or
   hardware playback.

When reporting silence, include both `audio diagnose` snapshots and the exact
test-note command. If old peaks obscure a fresh test, use a newly loaded track
for its peak, or restart the daemon to reset the output owner's peak.


All track audio uses preallocated shared-memory stereo buffers with sequence
tags and nonblocking ownership checks. Each callback consumes the previous
track block and requests the next; this adds **one block** to note-to-sound
latency: **512 samples / 11.610 ms** at the defaults, in addition to backend and
plugin latency. The three handoff cells do not add three blocks of latency.
An unavailable/late block silences only that track for that block and increments
its missing-block counter; old blocks are never replayed. Muted and solo-excluded
tracks still render so MIDI note-offs and plugin tails advance. Gain/mix
and event storage are preallocated. Processes increase memory/scheduling cost;
native rendering removes interpreter contention but does not guarantee hard
real-time behavior from the OS, device backend, or third-party plugins.

Native output controls use a bounded 128-entry FIFO. Each track has a fixed
4096-message MIDI FIFO with a maximum encoded message size of 1024 bytes.
MIDI order and note-offs are preserved even when late audio jobs are skipped.
Heavy traffic can increase rendering/control latency. Global ingress saturation
explicitly stops the output owner; track MIDI overflow or oversized messages
explicitly fail only that track. Events for a retired generation cannot affect
its replacement.

Instrument/Cardinal/plugdata loads initialize and warm a new track process while
existing tracks continue playing. A ready replacement switches at a callback
boundary; only then is the old process retired. Failed loading leaves the old
source playing. Removal stops only that track. Insert edits and parameter
inspection/setters use native plugin ownership and may briefly interrupt that
track, not the output stream or other tracks. Failed chain construction/warmup
retains the previous chain. Master-chain edits and native master metadata capture
still pause the output stream. Restoration deliberately stays paused until
complete. If reopening fails, audio remains stopped; failed native teardown is
terminal when callback quiescence cannot be established.

For persistent underruns, restart the daemon with `./vcpid --buffer-size 1024` (or
`2048`), reconnect, and issue `audio start`. Larger buffers provide more
scheduling headroom at the cost of note-to-sound latency.

#### Audio benchmarking

Start the daemon, load your usual session, start audio, and run the benchmark
from a second terminal using the Python environment where vcpi is installed:

```bash
python -m vcpi.benchmark --output baseline.json
```

The defaults allow 30 seconds of warmup, then measure for 300 seconds with
one-second CPU sampling intervals. For a shorter run or a non-default socket:

```bash
python -m vcpi.benchmark --socket /tmp/my-vcpi.sock \
  --warmup 5 --duration 60 --interval 1 --output baseline.json
```

The benchmark observes an already-running workload; it does not load patches,
generate notes, or change polling/scheduling. Keep the audio device, sample rate,
buffer size, track/effect setup, musical pattern, logging level, and background
load the same between runs. Measure on the target hardware. Repeat each version
several times before drawing conclusions.

The console summary and optional JSON report include:

- **CPU:** daemon and descendant process CPU, counted once per process;
  100% means one fully occupied core. The separate benchmark client is excluded.
  The summary also lists whole-window contributions for the daemon, audio-output
  process, each track worker, and other observed descendants. JSON process rows
  retain PID and OS creation time, so reused PIDs are not merged. Each contribution
  uses the full measurement-window duration, not an average of interval percentages.
  Process churn or inaccessible CPU readings make the CPU measurement incomplete;
  partial process totals are marked incomplete and retain observed contributions.
- **Audio counters:** increases during the measurement window, not lifetime
  totals, including callbacks, underruns, render errors, deadline misses, and
  per-track missing blocks. A missing block silences that track even when output
  underruns remain zero.
- **Request-to-render delay:** time from publishing a track's audio request to
  starting its DSP. This includes notification/scheduling delay, ownership contention,
  and MIDI collection; it is not a pure OS wakeup-latency measurement.
- **Render elapsed:** wall-clock duration of processing the track instrument and
  inserts, including time the renderer is descheduled or blocked during DSP,
  excluding publication of its completed audio block.
- **Render CPU:** user plus system CPU time consumed by that same renderer
  thread around DSP, measured with `CLOCK_THREAD_CPUTIME_ID`. It excludes time
  asleep/descheduled, other threads' work, deck read-ahead, and notification or
  bookkeeping outside DSP. This is distinct from whole-process CPU percentages.
- **Elapsed-minus-CPU:** mean elapsed duration minus mean renderer CPU duration.
  A large gap suggests non-running time inside the measured interval, which can
  include plugin blocking as well as scheduling delays. It is not a direct
  measurement of scheduler latency, core placement, or CPU frequency.

Timing is disabled normally and enabled only for the benchmark connection.
Stopping the benchmark or disconnecting releases it; concurrent benchmarks are
not allowed. Timing uses fixed-size native histograms, monotonic wall timestamps,
and thread CPU timestamps without audio-thread logging or allocation. CPU timing
adds two thread-clock reads per measured render; the elapsed interval includes
those reads. Instrumentation itself adds overhead, so compare runs with the same
measurement settings. CPU-clock failures invalidate the measurement rather than
being reported as zero CPU; rendering continues normally.

Timing means are calculated from duration sums; p50/p95/p99 are approximate
**upper bounds** from power-of-two nanosecond histogram buckets, not exact
percentiles. Only requests actually rendered produce timing samples: skipped
requests are not represented by a latency sample. Read missing-block counters
alongside timing, never in isolation.

The independent wall/CPU clocks have platform-dependent resolution, so a small
negative elapsed-minus-CPU value can reflect clock quantization and is not clamped.
Both duration distributions are reported separately; subtracting their percentile
bounds does not produce a percentile of non-running time.

JSON reports use schema version `3`: whole-window process CPU rows are in
`aggregate.cpu.processes`, and each track's native `wakeup_mode` appears in
baseline/end snapshots and interval/aggregate audio rows. Renderer CPU
sums/histograms and the signed `render_wall_minus_cpu_mean_ns` diagnostic remain.
Restart the daemon through `./vcpid` after updating to rebuild the native engine;
the benchmark rejects a daemon without CPU timing or explicit wakeup-mode support.

Runs with stopped/replaced audio, changed track identities/configuration, worker
failures, or unusable timing snapshots are rejected rather than presented as
comparable results. Avoid editing the session during a run. The client keeps its
waits outside the daemon, so other CLI commands and playback can continue.

`VALID` means the measurement is usable, not that playback was dropout-free;
nonzero missing blocks or underruns remain reliability problems to investigate.

Prefer lower CPU or shorter timing tails only if audio reliability does not
regress. Synthetic/null outputs can exercise reporting but do not establish
real-device latency, dropout performance, or suitability for live playback.

##### Comparing polling and notifications

`VCPI_TRACK_WAKEUP=poll` is the default on Linux and macOS. Track workers check
for work and sleep for 100 microseconds when idle. `VCPI_TRACK_WAKEUP=notify`
instead blocks on shared futexes (Linux) or Mach semaphores (macOS). Polling
transports do not create or signal native wakeup objects, including the macOS
semaphore broker. Only `notify` and `poll` are accepted.

An exported `VCPI_TRACK_WAKEUP=notify` still overrides the default. Use
`unset VCPI_TRACK_WAKEUP` before a normal launch to clear an earlier override.

This switch changes only worker wakeups: both modes use the same optimized sinc
renderer, realtime scheduling requests, MIDI handling, and one-block buffering.
Polling reproduces the idle-wait approach on the current engine, not the entire
historical implementation. It is a diagnostic comparison, not an assumed CPU
or latency improvement.

Use `shutdown` in the vcpi CLI before changing modes, then start the first run:

```bash
VCPI_TRACK_WAKEUP=notify VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

Play the usual session and run in another terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output wakeup-notify.json
```

Use `shutdown` again, restart with polling, and replay the same workload:

```bash
VCPI_TRACK_WAKEUP=poll VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

In the other terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output wakeup-poll.json
```

Both measurements keep the default 30-second warmup. Keep power source, Low
Power Mode, device, sample rate, buffer size, musical pattern, effects, logging,
and background load fixed. Then repeat the notification run to check for
order-dependent drift; repeat both modes before concluding that a difference
is reproducible. The realtime setting is ignored on Linux, where FIFO requests
are unchanged.

Every track summary must show the intended `wakeup mode` and matching scheduling
requests. Compare total and per-process CPU, render CPU, request-to-render tails,
and missing blocks/underruns together. Wakeup modes are chosen when the output
owner creates each transport; joining renderers obey its shared mode, not their
own environment. Restart the whole daemon between runs. The switch is not saved
in sessions, and changing a track's reported mode during measurement invalidates
the run. To return to normal operation, restart without `VCPI_TRACK_WAKEUP` or
set it explicitly to `poll`.

##### Comparing macOS renderer scheduling

`VCPI_MACOS_TRACK_REALTIME` is a macOS-only startup setting: `1` (the default)
requests the existing time-constraint policy; `0` skips that request and leaves
each new renderer thread's OS scheduling unchanged. It does not change Mach
semaphore wakeups, DSP, CoreAudio scheduling, Linux FIFO requests, or session
files. Only `0` and `1` are accepted on macOS.

Shut down the current daemon with `shutdown`, then start the enabled run:

```bash
VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

Load/play your usual session and, in another terminal, measure it:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output realtime-on.json
```

Use `shutdown` again (not `quit`), restart with promotion disabled, and replay the
same session/pattern at the same buffer size and sample rate:

```bash
VCPI_MACOS_TRACK_REALTIME=0 ./vcpid
```

In the other terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output realtime-off.json
```

Both runs retain the default 30-second warmup. Keep power source, Low Power Mode,
background load, effects, and musical workload fixed. The setting is read when a
renderer is constructed; it does not change existing workers and is not saved in
the session. Restart the whole daemon between modes so all spawned workers
inherit the intended environment.

Each benchmark track now prints its scheduling state and includes its native
`realtime` diagnostics in the aggregate and interval JSON rows. Check for
`configured` in the enabled run and `disabled` in the disabled run. If enabled
reports `denied`, that run did not obtain the requested policy. `configured`
still reports only startup acceptance, not a continuously verified live policy.
Changing the requested policy during a measurement invalidates that run.
Compare CPU and render timing together with missing blocks/underruns; neither
mode is assumed faster or more reliable.

#### Selective realtime scheduling

On Linux, native rendering attempts `SCHED_FIFO` priority **20** for the output
callback thread and **10** for each track DSP thread by default. Promotion is
attempted once per render-thread lifetime: at the output's first actual callback
after stream startup, and at track-runner startup. Python and process-control
threads retain normal `SCHED_OTHER` scheduling; process isolation is unchanged.

On macOS, each native track DSP thread requests Mach
`THREAD_TIME_CONSTRAINT_POLICY` once at track-runner startup. Diagnostics call
this policy `THREAD_TIME_CONSTRAINT`, not FIFO: it has no numeric FIFO priority.
The period and constraint are one audio block (`buffer_size / sample_rate`),
with a nominal computation budget of half that period and preemption enabled.
The output callback remains **CoreAudio-managed**;
vcpi does not change its scheduling policy. Python and process-control threads
are not promoted.

For a controlled macOS comparison, set `VCPI_MACOS_TRACK_REALTIME=0` before
starting the daemon to skip track promotion. Diagnostics report `disabled`,
`policy=unchanged`, and `requested_policy=none`, not FIFO or a claimed live policy.
Omitting the setting or setting it to `1` preserves the usual startup request.

There is no whole-daemon realtime-priority flag. Other platforms report
`unsupported` and change no scheduling policy. Build the extension on each
platform as described in `README.md`.

`status` displays cached output/track scheduling health, without RPC to native
owners. `audio diagnose` requests fresh native stats through the control
channel. On Linux, live OS policy/priority queries happen on the control side,
not in the render callback. Both commands show the scheduling state, policy,
requested policy, native thread ID (TID), and any platform-specific error;
Linux also shows actual/requested FIFO priority. On macOS, track diagnostics
report the **startup request result**, not a live-policy query. `configured`
means Mach accepted the request at startup; the kernel can subsequently demote
the thread, so this state does not establish continued realtime scheduling.

| State | Meaning |
|---|---|
| `inactive` | No output stream or track runner is active; TID is 0. The requested policy is still shown. |
| `pending` | Scheduling setup has not completed; on Linux output, the first callback has not attempted promotion yet. |
| `active` | Linux: the live thread has `SCHED_FIFO` at exactly the requested priority. |
| `configured` | macOS track: Mach accepted the time-constraint request at startup; continued live policy is not monitored. |
| `disabled` | macOS track: promotion was explicitly skipped; vcpi leaves OS scheduling unchanged. |
| `backend-managed` | macOS output: the stream is started and scheduling is managed by CoreAudio, not changed or verified by vcpi. |
| `denied` | The initial scheduling request failed. Linux reports actual policy/priority and errno; macOS reports the Mach error code and message. Rendering continues. |
| `degraded` | Linux: promotion succeeded initially, but the live policy/priority no longer matches the request. |
| `unavailable` | Scheduling information for the live thread is unavailable. |
| `unsupported` | Selective scheduling is supported on Linux and macOS, not this platform. |

An output stop resets scheduling health to `inactive`; restarting attempts
Linux promotion again on the new callback thread, or reports `backend-managed`
for CoreAudio. Track scheduling health remains associated with that track's
runner lifetime even while output is stopped. `denied` is nonterminal:
rendering continues without the requested policy. On Linux this is commonly
`SCHED_OTHER priority 0`, with e.g. `errno=1 (Operation not permitted)`.
Check the reported result rather than assuming requested priority means success.

Native `Engine.stats()` and `Transport.stats()` expose a `realtime` dictionary
with `state`, `policy`, `priority`, `requested_policy`, `requested_priority`,
`error` (integer code, 0 on success), `error_domain`, `error_message`, and
`thread_id`. Linux uses `requested_policy=SCHED_FIFO`, `error_domain=errno`,
actual/requested numeric priorities, and the native Linux TID. macOS tracks use
`policy=requested_policy=THREAD_TIME_CONSTRAINT`, priority fields of 0 (not FIFO
priorities), `error_domain=mach`, a Mach `kern_return_t` error and its
`mach_error_string` message, and the 64-bit native pthread thread ID. CoreAudio
output uses `policy=requested_policy=CoreAudio`, priority fields of 0, error 0
and TID 0: those values do not describe its actual callback scheduling policy.
Before track startup, TID is 0.
When macOS track promotion is disabled, policy is `unchanged`, requested policy
and error domain are `none`, priority/error fields are 0, and the renderer's
native TID is still reported.
The control facade carries output health as `RemoteAudioEngine.output_realtime`
and track health as `InstrumentTrack.worker_realtime` in initial state and through
its existing periodic update channel.

Linux permission must be configured separately from promotion. The supplied
[Pi service](rpi-build/README.md#selective-realtime-scheduling) grants a finite
`LimitRTPRIO=20` allowance inherited by children while still running as `pi`;
it does not set a default FIFO policy or add `CAP_SYS_NICE`. An SSH/login shell
does not inherit the service's allowance, so manual startup may report `denied`;
inspect the shell's limit with `ulimit -r`. Do not run the whole daemon under
`chrt` or as root to bypass this distinction.

Realtime promotion does **not** change buffers or the one-block track handoff
latency. Track-worker wakeups use the event-driven mechanism below independently
of scheduling policy. Neither change guarantees dropout-free audio or that
overloaded plugins, device backends, or the OS meet
deadlines. Under desktop CPU contention, a track renderer can miss its handoff
even when the output callback runs on time: the callback mixes silence for that
track and increments its missing-block counter. Callback underruns instead
reflect the output backend running short of audio; zero underruns do not mean
that every track block arrived. Measure callback timing, underruns, and missing
track blocks separately before tuning. Global realtime promotion, memory locking,
affinity, governor changes, and kernel tuning are not enabled by these features.

#### Event-driven track wakeups

Native track workers wait for notifications rather than checking for requests
every 100 microseconds. Linux uses a process-shared futex; macOS uses a Mach
semaphore with its send right transferred separately into each spawned process.
Notification setup happens before rendering, not in the audio callback.

The callback publishes a request and signals the worker without waiting for it
to finish. Notifications coalesce: a busy worker renders the latest available
request rather than accumulating an unbounded queue of wakeups. A notification
published before the worker begins waiting remains pending. Barriers, native
track-control completion, and shutdown also wake the worker, including when
audio output is stopped. Control-thread waits and deck read-ahead are separate
from this worker-request mechanism.

On macOS, each transport's creator has a control-only Mach rendezvous thread;
spawned workers import their own semaphore send rights through a UUID-named
bootstrap endpoint. The processes must share an accessible bootstrap namespace
with permission to register/resolve that endpoint. Setup errors are reported;
there is no polling fallback. Rendezvous ports and semaphore rights are released
when their transports are retired. Cleanup decrements the owned receive/send
references explicitly rather than using deprecated blanket port destruction.

Restart the daemon through `./vcpid` after updating so the native engine rebuilds
and all audio processes use the new transport layout. Existing session files and
one-block audio latency are unchanged. Use the same session and
`python -m vcpi.benchmark --output event-driven.json` to compare against a saved
polling baseline; changing the wakeup mechanism alone establishes no performance
or reliability improvement.

### MIDI Commands

Generic discovery/routing uses `midi`; supported controllers have dedicated commands:

| Command | Description |
|---|---|
| `midi ports input` | List MIDI input ports |
| `midi ports output` | List MIDI output ports |
| `midi input <port>` | Open a MIDI input by 0-based hardware index or quoted name |
| `midi input close <active-input-number>` | Close an opened input by its 1-based position in the active list, not hardware index |
| `midi link <ch> <track>` | Route MIDI channel to track |
| `midi cut <ch>` | Remove MIDI channel route |
| `midimix input <port>` | Open Akai MIDI Mix input by index or quoted name |
| `midimix output <port>` | Open Akai MIDI Mix output by index or quoted name (LED feedback) |
| `beatstep` | Show the dedicated controller input |
| `beatstep input [port]` | Open a BeatStep Pro input, or discover one unambiguous device |
| `beatstep close` | Close and disable automatic reconnection |
| `note <track> <note> [--velocity <value>] [--duration-ms <value>]` | Send a test MIDI note (0–127); velocity defaults to 100, duration to 300 ms |

Index discovery:

```text
vcpi> midi ports input
  [0] Arturia BeatStep Pro MIDI 1
  [1] Novation 25 LE
  [2] MIDI Mix MIDI 1

vcpi> midi ports output
  [0] MIDI Mix MIDI 1
```

Use the numeric value in `[]` from `midi ports input` with `midi input`,
`midimix input`, or `beatstep input`. Use output indexes with `midimix output`.
Indexes may change after reboot or replug.
Quoted full port names are accepted too, for example `midi input "Keyboard MIDI"`.
`midi input close 1` closes the first active input shown by `show midi`, not
hardware port 1. Active-input numbers shift when an input is closed.
Note velocity must be 0–127 and duration must be positive and finite.

You can open multiple generic MIDI inputs simultaneously. Generic inputs share
the channel routing table (`midi link <ch> <track>`); BeatStep Pro uses fixed
per-device routing instead.

Important: `midi link <ch> <track>` only maps MIDI channels internally. It does
not open hardware ports; `midi input` and `midimix input` do.

### BeatStep Pro Controller

The dedicated controller is automatically discovered after startup when exactly
one matching input is present. `--beatstep-input` or `beatstep input <port>`
selects a specific input; `beatstep input` discovers it explicitly. Saved targets
reconnect by name after replug, not by unstable hardware index. `beatstep close`
releases held notes/nudges and disables reconnection until explicitly opened.
Do not open the same port as generic MIDI input.

The profile in `src/vcpi/controllers/beatstep_pro.py` matches a captured
BeatStep Pro CONTROL template. No MIDI learn, template upload or hardware
rewriting occurs. Other hardware templates may send different messages.

| Section | Expected MIDI channel / messages | Destination |
|---|---|---|
| SEQUENCER 1 | Channel 1 | Track 1 |
| SEQUENCER 2 | Channel 2 | Track 2 |
| DRUM | Channel 10 | Track 3 |
| CONTROL step buttons 1–16 | USER (channel 16), Gate CCs 20–31 then 52–55, in button order | Select focused track 1–16 only |
| CONTROL rotaries 1–16 | USER (channel 16), CCs `10, 74, 71, 76, 77, 93, 73, 75, 114, 18, 19, 16, 17, 91, 79, 72` in rotary order | Focused track; all absolute 0–127 |
| CONTROL performance pads | USER (channel 16), Gate notes 44–51 (see pad labels below) | Focused deck on any track |

SEQ1, SEQ2, and DRUM keep [Arturia's default channels](https://support.arturia.com/hc/en-us/article_attachments/4428077505938/QuickStart_Using-your-Beatstep-Pro-with-Ableton.pdf#page=3).
The [Arturia manual (§2.2)](https://dl.arturia.net/products/beatstep-pro/manual/beatstep-pro_Manual_2_0_EN.pdf#page=23)
defaults CONTROL's USER channel to 1, which overlaps SEQ1. For vcpi, enter
CONTROL mode, hold CHAN, and press step 16 to set USER to channel 16.

If your template differs, use MIDI Control Center to match these assignments.
Set the mapped controls to USER, step buttons to Gate CC rather than Scene
recall, and performance pads to Gate MIDI Note. Custom `BeatStepProProfile`
mappings can use notes or CCs for buttons and pads, but CONTROL must stay on
a channel unused by the sequencers.

To check what the hardware actually sends, run `beatstep` to confirm the
input is open, then run `debug on` and move one control at a time. Look in the
daemon terminal or service journal (not the client) for
`vcpi.controllers.beatstep_pro` lines such as `MIDI ch 16 CC 20 value=127`.
The log shows incoming channels and values even when they don't match the
profile. Clock ticks are omitted. Compare the messages with the table above
or `show controls beatstep`, then run `debug off`.

All rotaries follow the application's shared focused track, initially track 1.
Tracks 1–3 can still be focused to adjust gain and exposed source parameters
without changing the BeatStep sequencer routing.
The `focus [1-16]` command and CONTROL step buttons read or select the same
application-owned state; focus is saved with sessions, not owned by a controller.
Step buttons select focus only: they never change MIDI routing,
playback, song selection or global transport. Empty tracks are selectable,
but their rotaries and performance pads make no changes.

| Rotary | Focused deck | Focused non-deck source |
|---|---|---|
| 1 | Track gain | Track gain |
| 2 | Track trim, 0 to +6 dB | Track trim, 0 to +6 dB |
| 3 | Phase offset, −0.5 to +0.5 beats; absolute center is flat | Bank control 1 |
| 4 | Manual pitch, −16% to +16%; audible when sync is inactive | Bank control 2 |
| 5 | Coarse seek; absolute mode spans the song | Bank control 3 |
| 6 | Fine seek; 0.1 seconds per increment | Bank control 4 |
| 7 | Loop length: 1, 2, 4, 8, 16 or 32 bars | Bank control 5 |
| 8 | Immediate stepped `index` | Previous/next source-control bank |
| 9–16 | Insert-effect controls 1–8 | Bank controls 6–13 |

Trim defaults to 0 dB, applies after the track's inserts and EQ, and is saved
per track, not per song. Rotary 1 and the MIDI Mix fader still top out at unity;
trim adds boost separately and can clip the mix if there's not enough headroom.
In absolute mode, sweep rotary 2 across the focused track's current trim to
pick it up. In relative mode, changes start from the current trim immediately.

Deck insert controls are the first eight exposed controls in chain order.
Non-deck banks contain thirteen exposed **source-plugin** controls, assigned in
order to rotaries 3–7 and 9–16; they do not target inserts. Both mappings skip
settings, MIDI helpers, unused slots and plugdata's global `volume`. Unsupported
controls retain their ordinals rather than shifting later controls into their
slots. Numeric controls without a finite, ordered range remain inactive; vcpi
does not invent bounds or send NaN values. Bank selection is remembered per
track generation, resets for a replacement source, and clamps to available banks
when control metadata changes.

All rotaries default to `"absolute"`. Rotary 8 (CC 75) uses its first sample
to set a baseline; later value changes step through songs or banks. Absolute
fine seek also uses changes rather than a position. Focus changes clear both
baselines. Bank changes clear other baselines but retain rotary 8's sample.
At a hardware endpoint (0 or 127), the encoder cannot step farther in that
direction. Custom profiles can use relative `"twos_complement"` (1/+1, 127/−1),
`"offset"` (65/+1, 63/−1), or `"sign_magnitude"` (1/+1, 65/−1). These are MIDI
wire encodings, not Arturia mode numbers; the hardware must match the profile.

Song selection is immediate, without a confirmation button: rotary 8 requests
the selected playlist entry asynchronously. Accepted requests do not immediately
pause playback; a successful commit restores the chosen song's remembered state. A failed
load leaves the current song playing, and the newest selection wins.

| Performance pad | Default note | Focused deck action |
|---|---|---|
| C# | 44 | `play_toggle`: play/pause |
| D# | 45 | `cue`: return to cue, paused |
| Minor | 46 | `cue_set`: set cue |
| F# | 47 | `sync`: toggle sync |
| G# | 48 | `nudge_down`: slower while held |
| A# | 49 | `nudge_up`: faster while held |
| Blues | 50 | `phase_reset`: reset phase correction |
| User | 51 | `loop_toggle`: arm or exit the deck loop |

The bottom row (notes 36–43) is unassigned. Pad aftertouch does not trigger actions.
Rotary 7 (CC 73) selects one of six loop lengths in equal zones in absolute mode,
or steps through them in a relative mode. On a focused deck, `show controls beatstep`
shows the selected length and the User pad's loop state.

Performance pads do nothing on non-decks. A deck on tracks 1–3 responds to
CONTROL pads but still ignores sequencer notes. A held nudge belongs to the
original track generation: changing focus does not redirect its release to
another deck or a replacement source. Disconnect, close and lifecycle clearing
release held notes/nudges. While disconnected, mappings remain configured
expectations, not active hardware input.

`show controls` summarizes connections and expected profiles;
`show controls beatstep` displays usable mappings for the current focus.
Add `--details` for unassigned, unsupported, empty and disconnected slots, ranges,
modes and unavailable reasons. Hardware sequencers retain their fixed routing,
independently of focus and generic `midi link` routes, and do not control vcpi
sequence banks.

Use the BeatStep Pro's INT sync mode to supply its own clock. Received MIDI
Clock/Start/Continue/Stop/SPP and MMC Play/Stop/Pause feed the selected timeline
authority. Transport output depends on the existing device settings; MMC Play
alone carries no bar position. See [shared timing](#shared-clock-and-transport).


### Sequencer Commands

vcpi has a built-in step sequencer with up to 16 sequence banks. Notes in
a bank loop over one bar at the current tempo. Notes are evenly spaced:
1 note plays once per bar, 4 notes play as quarter notes, etc.
Playback follows the shared musical timeline and transport, with or without
Link. Mixed pattern lengths share the same bar grid. Late wake-ups skip expired
positions instead of retriggering notes or emitting a catch-up burst.

| Command | Description |
|---|---|
| `seq` | Show all sequence banks |
| `seq <bank>` | Show a single bank |
| `seq <bank> <note> [note ...]` | Set notes in a bank (e.g. `seq 1 d c b a`) |
| `seq clear <bank>` | Clear a bank |
| `seq link <bank> <track>` | Attach a bank; first step launches on the next shared bar while transport runs |
| `seq cut <track>` | Remove all sequence links from a track |

Note names are case-insensitive. Sharps (`C#`), flats (`Bb`), and octave
suffixes (`C5`, `F#3`) are supported. Default octave is 4 (middle C).

Examples:

```text
vcpi> seq 1 d c b a        # bank 1: D4 C4 B4 A4, plays as 4 quarter notes
vcpi> seq 2 c              # bank 2: just C4, plays once per bar
vcpi> seq 3 C#5 Bb4 G4     # bank 3: 3 notes per bar
vcpi> seq link 1 5          # play bank 1 through track 5
vcpi> seq link 2 3          # play bank 2 through track 3
vcpi> seq cut 5             # stop sequence on track 5
vcpi> seq clear 1           # remove bank 1
```

Linking a bank does not start a stopped transport. All banks obey `transport`:
Stop releases held notes, Continue resumes without replaying a played step,
and Start resets to beat one. A Start after linking launches linked banks from
their first step. Source handover does not turn pending launches into mid-bar
starts. There is no separate sequencer freewheel clock.

### Ableton Link Commands

All Ableton Link operations are subcommands of `ableton`:

| Command | Description |
|---|---|
| `ableton link [bpm]` | Enable Ableton Link (optionally set BPM) |
| `ableton cut` | Disable Ableton Link |
| `tempo [bpm]` | Get or set current BPM |

Tempo must be positive and finite for startup, `tempo`, and `ableton link`.
Omitting BPM reads the current tempo with `tempo`, or preserves it when enabling
Link with `ableton link`.

### Shared Clock and Transport

| Command | Meaning |
|---|---|
| `clock` | Show selected/active authority, BPM, sync status and position confidence |
| `clock source auto|internal|link|beatstep` | Select timing authority |
| `transport` | Show running/stopped state and musical beat position |
| `transport start` | Reset shared position to beat one and run |
| `transport stop` | Freeze built-in sequence position and release held notes |
| `transport continue` | Resume from the stopped sequence position |
| `transport align` | Declare the current instant beat one without changing running/stopped state |

The shared timeline defines a four-quarter-note bar. It runs internally on a
fresh startup. Source choice and tempo are saved; live position and transport
state are not restored. Deck play/pause remains independent, and their phase
clock continues while sequence transport is stopped.

Auto prioritizes stable BeatStep Pro MIDI clock, then enabled Link with peers,
then internal timing. Explicit Link selection also works without peers.
External acquisition waits for a bar boundary when running. Clock loss holds
over at the last tempo and position; an explicit Stop stays stopped even if the
device disconnects. Merely connecting USB never resets or starts transport.

MIDI Clock supplies 24 pulses per quarter note, not a downbeat. Connecting to
an already-playing device can acquire tempo with **position unconfirmed**.
Received MIDI Start resets to beat one; Continue resumes; Song Position Pointer
sets location in sixteenth-note units. `transport align` supplies a manual
downbeat when no position message is available. MMC Play/Deferred Play resumes
without claiming a known downbeat; MMC Stop/Pause stops the shared transport.

Once BeatStep clock is locked, vcpi smooths the tempo estimate and filters
short-term MIDI tick arrival jitter before it reaches decks and sequencers.
Sustained tempo changes still pass through; MIDI Start and Song Position
Pointer still apply immediately.

Link is a collaborative tempo/phase session, not a hardware master/slave bus.
With Link selected, vcpi follows peer phase and shared transport changes. With
BeatStep Pro selected and Link enabled, vcpi publishes received tempo, phase and
transport to Link. `tempo` changes the timeline, but an external authority may
subsequently replace that tempo; select `internal` for independent tempo control.


### Session Commands

| Command | Description |
|---|---|
| `save [name]` | Save to `sessions/<name>.json`, or to the active loaded session when name is omitted |
| `load <name>` | Load session from `sessions/<name>.json` |

Named sessions are saved in the working directory's `sessions/` directory if
present, otherwise the repository's `sessions/` directory. Tab completion lists
available session names; quote names containing spaces.
Loading a session replaces the current master-effects chain rather than
appending another copy of the saved effects.

Bare `save` requires a previously loaded named session; otherwise supply a name.
The automatic session defaults to `~/.config/vcpi/session.json` (overridden by
`--session`). Shutdown writes the automatic session. `load` also updates it so
that shutdown preserves the loaded state; named session files are written only
by explicit `save`.

Saved/restored session state includes:

- Per-track instruments, native VST3 state, effects, gain, mute/solo
- Shared track focus (1–16)
- Native master-effect state and master gain
- MIDI channel routing
- BPM, timing-source selection and Ableton Link enabled state (not live position/transport)
- Sequencer banks and links
- Audio output and MIDI connections, including BeatStep Pro target or explicit disabled state

Sessions use only format **3**: each Cardinal/VCV or plugdata/Pd instrument, track
insert, and master effect stores a base64-encoded native state chunk. This preserves plugin-owned
settings, including settings not exposed as parameters, without replaying MIDI
helpers or action controls.
Only `vcv`, `pd`, and `deck` track sources can be restored. Saved generic VST
instrument (`plugin`) entries report per-track restore errors; other tracks continue.
The former WAV sampler track type and bundled sample packs are no longer
supported. Saved sampler tracks report restore errors; other tracks continue
restoring. WAV audio files remain supported by decks.
Pure Data/plugdata tracks also use native chunks, embedding the main patch while
retaining its original location for resolving external files. Abstractions and
sample files must remain installed separately.
Decks instead store an explicit `deck` payload containing the full ordered
`tracks` list (stable ID, absolute audio path and title), playlist identity,
committed stable `track_id`, and `song_states` keyed by song ID. Every song's
state contains position and cue in source seconds, play/pause, pitch, sync and
phase correction in beats. Active-song fields are also recorded at the top level.
They do not store a VST3 chunk for the source; insert chunks are preserved normally.
Restore prepares the selected song at its saved position and restores its play
flag: saved playing decks become audible when audio output starts. Nudge resets
to zero; derived BPM/grid data uses the source-validated analysis cache.
Deck sessions require an embedded playlist; external bank manifests are not
restored. Missing audio or song IDs are reported per track; unaffected tracks
continue restoring. A pending selection is never persisted in place of the committed track.


Format 3 stores mixer instruments under `tracks` and sequencer destinations
under `sequences[].linked_track`. Older, unknown, missing, or non-integer session
versions are rejected before changing live state. Session formats have no
backward-compatibility guarantee: future format changes may require recreating
sessions rather than migrating them.

Saving waits for prior controls/MIDI and captures each track between render jobs.
Pending VST3 parameter edits require one MIDI-free processing block before
serialization; ordinary captures without pending edits do not advance DSP.
Capture can delay the inspected track.
Without master effects, saving leaves the output stream running. With master
effects, it also pauses the output stream for native master-state capture.
Read-only diagnostics never capture chunks; ordinary updates do not carry them.

Restoration stays paused until plugin/control changes are complete. Native state
is validated before loading; deferred plugin loads are prerolled without MIDI
before metadata refresh and subsequent notes. Plugin entries require native
state chunks; parameter dictionaries are not restored. Invalid or missing
chunks are reported, not silently replaced by parameter replay. State transfers retain the ordinary
metadata limits and allow at most 128 MiB per chunk and 512 MiB per transfer,
with finite control-operation deadlines.

JSON is written in the control process. A failed native owner or state capture
makes saving fail rather than overwrite the last good session.

Startup restores saved MIDI connections and reopens the saved audio output.
Explicit startup device flags override saved connections; `--no-restore` skips
saved connections, while an explicit `--output` still starts audio.
Interactive `load` also reconnects/starts the saved audio output after restoration.

An interrupted startup retires native owners without saving partially restored
state; the original session file remains unchanged. Native owners ignore
foreground Ctrl-C, leaving the control process to cancel pending work and
perform teardown. Canceled control channels cannot accept a late reply as a
subsequent operation. Track-parent supervision waits for confirmed parent death
before unlinking orphaned shared semaphore resources.

### Visualization Commands

The `show` command uses cached control-side
metadata from the native JUCE VST3 host. Parameter inspection uses `get`,
described under [Plugin Commands](#plugin-commands). Numeric parameters retain
display values and unit-qualified names (kHz displays use Hz values).
Text choices and boolean switches are inferred at load even when a plugin
omits VST3 step counts. `raw_value` remains normalized.

**`show`** prints a compact operational overview in both interactive and piped
clients. It includes all sixteen tracks, routes, source/FX summaries, master/output,
connected controllers and problems. It does not enter a full-screen interface.
Inspection is read-only; parameters belong to `get`, not another parameter dump.

| Command | View |
|---|---|
| `show` | Compact whole-system overview |
| `show midi` | Connected generic inputs, configured channel/bank routes, unused-channel count and cached clock |
| `show controls` | Controller connections, configured profiles, bound/inactive counts |
| `show controls midimix` | MIDI Mix mapped controls, targets and cached values |
| `show controls beatstep` | BeatStep Pro focus selectors, focused rotaries and performance pads |
| `show audio` | Output device/backend, stream format, master path and audio problems |
| `show 1` … `show 16` | Chain, MIDI/sequencer routes, mixer state, relevant controller bindings |
| `show <track> fx <index>` | Selected track-effect summary |
| `show master` | Master chain, gain, control and output |
| `show master fx <index>` | Selected master-effect summary |
| `show all` | Every compact view, including controller mappings and loaded effects |
| Any of the above with `--details` | Expanded metadata, paths, diagnostics, ranges, feedback and inactive slots |

Effect selectors require an explicit 1-based index; `show master` never implicitly
selects an effect. `--details` may precede or follow the target. Quoted arguments
use the same shell parsing in interactive and plain clients.

Controller views describe **configured expectations**, not mappings read from the
hardware. The physical controller template must match vcpi's map; vcpi does not
verify or upload it. MIDI Mix uses a fixed CC/note map and accepts all channels;
BeatStep uses its configured application profile.

Each binding separates Control, Message, Target, Cached value and State.
Detailed views add range, input mode, LED feedback and an unavailable reason.
`mapped`, `disconnected`, `unbound`, `unsupported` and `unavailable` describe
different conditions. A track being muted or audio being stopped does not disable
its controller bindings. Unbound, unsupported and unavailable slots are hidden
from compact binding lists and included with `--details`.

The overview keeps one row per stage; focused views retain full values through
wrapping. Colours come from explicit state: green for healthy/mapped,
yellow for warnings/unavailable conditions, red for errors and dim for neutral
entries—not words found inside plugin names or descriptions.

Generic MIDI inputs share the channel map; sequencer banks target tracks directly.
On every loaded strip (VCV, Pd or deck), the MIDI Mix knobs control high, mid
and low track EQ from top to bottom. Each band spans −24 to +6 dB, with MIDI
values 63 and 64 at 0 dB. EQ settings are saved with the session. Use
`set <track> <parameter> <value>` to adjust instrument sound controls instead.
Muting, solo exclusion, disabled tracks, zero gains, paused decks and
worker/owner failures are output blockers, not binding states.

MIDI Mix faders adjust track gains and the master gain. Adjacent queued mixer
edits are combined into one snapshot at an audio callback boundary, keeping
the latest value for each field without waiting one audio block per CC event.
Applied-state views and LED reconciliation update after that boundary.
Track replacements and explicit control barriers retain FIFO ordering;
mixer batches do not cross them.

On the MIDI Mix, **Mute** toggles the strip's mute. Hold **Solo** and press
**Mute** to toggle that strip's solo without changing its mute. The factory
template sends distinct notes: Mute uses 1, 4, …, 22; Solo + Mute uses
2, 5, …, 23. The amber buttons show mute normally and solo while Solo is held.

**Rec Arm** (notes 3, 6, …, 24) focuses the track on that strip without arming
recording or changing playback. The red LED follows focus from either controller
or `focus <track>`; all eight are off when the focused track is in the other bank.

**Bank Left** (note 25) selects tracks 1–8; **Bank Right** (note 26) selects
tracks 9–16. The mixer starts on Bank Left. Switching banks preserves focus
and mixer values, and updates the bank and strip LEDs. After switching, each
strip fader waits until it reaches or crosses the new track's current gain.
Knobs remain direct and the master fader is global. LED feedback requires
`midimix output`.

These views perform no hardware discovery, native-owner requests, or routing
changes. They show cached applied values and routing eligibility, **not live
meters or proof of audible sound**. Link tempo is the cached configured tempo,
not a fresh peer-tempo reading. There is no external audio-input path.

`show` deliberately reads cached owner health; `status` may detect a newly exited
owner before a `show` snapshot does. Missing cached values are marked as such.
`show <track> --details` adds the source path, worker diagnostics, and instrument
vendor, version, category, type, ID, latency, description and parameter counts.
Effect details expose the same full cached plugin metadata:

```text
show 1 --details
show 1 fx 1 --details
show master fx 1 --details
```

Metadata inspection is part of `show`; there is no `info` command or alias.

To inspect the corresponding parameters, use `get`:

```text
get 1             # track 1 instrument
get 1 fx 2        # track 1, second effect
get master        # first master bus effect (index defaults to 1)
```

For example, numeric parameters with range metadata print as:

```text
  cutoff_hz = 880.0 Hz  (range 20 .. 2e+04)
  resonance = 0.3  (range 0 .. 1)
  attack_ms = 50.0 ms  (range 0 .. 5000)
```

Choice parameters list available choices instead of a numeric range:

```text
  mode = Hall  (choices Room, Hall, Plate)
```

### Status and Exit

| Command | Description |
|---|---|
| `about` | Print the vcpi logo and basic project info |
| `status` | Print combined system status |
| `ps [--all] [--cpu\|--mem]` | Show daemon/child processes and threads; optionally sort by descending CPU or resident memory |
| `deps` | Check optional dependency availability |
| `debug [on\|off]` | Show current logging level; enable DEBUG or return to INFO |
| `shutdown` | Shut down the vcpi daemon process |
| `quit` / `exit` / `Ctrl-D` | Disconnect this client session |

On a clean shutdown, the daemon drains inputs already queued for the audio owner
before tearing down audio.

`shutdown` acknowledges the request before saving and closing audio and MIDI
resources. The client can exit while teardown is still running; wait for
`[Host] Shutdown complete` in the daemon log before restarting.

The interactive startup banner and `about` logo use a diagonal yellow
(`#FFE037`) → green (`#00C600`) → purple (`#8404D9`) gradient, with broad yellow
and purple regions and a narrow green centre. Truecolour terminals display the
exact colours; other colour terminals approximate them. Non-interactive output
remains plain text.

`ps` samples the daemon and its descendants (audio owner, loaded track workers,
and helper processes) over approximately **200 ms**. It excludes the separate
CLI client and unrelated system processes. PID/TID and process roles identify
each row; process rows show state, total CPU, RSS in MiB, and thread count.
Thread rows show native thread IDs, names where available, and CPU usage.
**100% CPU means one fully occupied core**; process CPU includes its threads
and can exceed 100%. Thread memory is shared with the process, so it is not
repeated or summed. RSS across processes can also include shared pages.
A dash indicates a non-applicable field or a newly observed thread without
a CPU baseline. Tasks that exit during collection are omitted; inaccessible
details are reported explicitly. Run `ps` again to refresh.

`ps --cpu` sorts processes by descending sampled CPU and sorts threads within
each process by CPU (threads without a baseline come last). `ps --mem` sorts
processes by descending RSS; thread rows stay in TID order because they share
their process's memory. Threads remain grouped under their parent process.
Without either flag, the daemon comes first, followed by children in PID order,
with threads in TID order. Use only one sort flag; either can be combined with
`--all`, for example `ps --all --cpu` or `ps --mem --all`.

Collection uses `psutil` on the control side, without audio/plugin RPCs or
render-callback changes. Other control commands wait during the short sample;
native audio rendering continues independently. Linux thread names come from
`/proc`, with Python names for daemon threads; other platforms may show generic
thread names.

By default, `ps` hides idle threads with generic names such as `python` when
their sampled CPU rounds to 0.0%. Process main threads, named threads, and
known output/track render threads remain visible. `ps --all` shows every thread.
The footer reports how many rows were hidden; process CPU, RSS, and thread
counts always include hidden threads. This is only a display filter: NumPy,
BLAS, plugin pools, and audio/control thread behavior are unchanged. Generic
names do not reliably identify BLAS workers, so other idle unnamed helpers
are filtered too.

`status` reads shared output-callback health and cached metadata; it does not
contact native owners or query PortAudio while rendering. `Audio owner`
identifies the output/mixer PID; `Audio failure` takes precedence over stale
running flags. `Render` distinguishes maximum track-process capacity from the
eligible track count in the last callback. `Track buffering` states added latency.
Each `Track N worker` row shows its PID, failure, and cumulative missing blocks;
these cached worker-health fields refresh approximately every 100 ms.

`Preferred output` shows the selected index/name that a bare `audio start` will
use, or `(system default)`. This is distinct from the actual last-opened output
device; selecting a preference does not open an audio stream.

`Output realtime` and each `Track N realtime` row report the selective scheduling
state and, for live threads, actual versus requested priority, policy, TID, and
any errno. These are cached control-side observations, not a status-time RPC.
An `active` scheduling row is not a guarantee of meeting the audio deadline.

`Callback time` shows mixer/master callback last/peak execution time and the
block deadline, **not native instrument/insert rendering time**. A fast mixer
with missing track blocks is still audible trouble. `Deadline misses` counts
output callbacks exceeding that deadline, not every OS scheduling delay.
`Underruns` counts backend-reported output underflows; zero does not imply zero
track dropouts. `Render errors` counts output processing errors. Output counters
are cumulative across stream restarts; a replacement track starts new worker
counters. The control tick copies native callback counters into shared health
fields; the audio callback does not log or call Python.

If a running output callback stops completing for two seconds (or eight block
periods, whichever is longer), supervision stops the output owner. Native output
control acknowledgments have a five-second deadline. A timeout permanently
fails/silences the owner; queued work cannot later produce an audible success.

A track render stalled for two seconds is terminated locally. Track initialization
and insert lifecycle waits are bounded at 90 seconds; setters/native snapshot
requests at five seconds. Lifecycle work is exempt from the render-stall timer.
The output callback never waits for those deadlines. Track failure leaves other
tracks playing; reload that track to recover. No automatic restart hides lost
plugin state. Children exit when their owning output process dies.

Output-owner death/channel failure produces explicit stopped/error state while
cached diagnostics and client disconnect remain usable. Restart the daemon
after a terminal output-owner failure.

`shutdown` saves before teardown, stops MIDI/sequencing and joins pending
note-off timers, disables Link, then shuts down the output owner and track children.
If the output owner has terminally failed, shutdown warns that it cannot capture
native state and preserves the existing session file instead of overwriting it
with cached state. Changes since the last successful save are not persisted.
Explicit `save` commands still fail when the owner is unavailable; unrelated
save errors and cleanup failures remain errors.
Aborted startup uses the Python API `host.shutdown(save=False)` instead, avoiding
a session capture/write while still releasing resources. Plugin references and
cyclic parameter caches are released on their native owner's main thread.
Cleanup still runs after save failure. Deliberately interrupted RPCs request
cooperative output-owner cleanup with a bounded ten-second grace period;
unresponsive children are then terminated/killed with bounded waits. Signal
handlers unwind pending RPCs instead of re-entering their locks.

## Example Workflows

Headless server + client shell:

```bash
# Terminal 1
./vcpid

# Terminal 2
./vcpi
```

Server logs now include:

- CLI command execution (`[CLI] ...`)
- MIDI input events at `DEBUG`
- MIDI Mix fader/knob events at `DEBUG`; mute/solo actions remain at `INFO`
- Final applied track/master gains at `INFO`, after that gain has been quiet for
  300 ms. Further updates replace the pending summary and restart its quiet
  interval, even across queue drains. Gain changes themselves remain immediate;
  only logging is delayed. Track replacement discards the old track's pending
  summary, and shutdown flushes pending final values without waiting.
- Final applied plugin parameters at `INFO`, whether set manually with `set`,
  changed by automatic parameter updates, or changed by MIDI controls. Summaries use a 300 ms
  quiet interval independently for each track/master, effect, and parameter,
  and report the acknowledged value rather than the requested value. Further
  changes replace the pending summary and restart its interval. Failed,
  unbound, and retired-track requests do not produce successful applied logs.
  Parameter changes are immediate; only the summary is delayed. Shutdown flushes
  pending final parameter values.
