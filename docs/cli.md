# Interactive CLI

[Documentation index](README.md)

## Conventions

- Tracks are **1-16**.
- MIDI channels are **1-16**.
- `fx_index` values are **1-based** in CLI commands.
- `master` targets the global effects bus; `cue` targets the headphone mix.
- MIDI Mix has eight physical strips; Bank Left controls tracks **1–8** and Bank Right controls **9–16**.
- Interactive device commands use endpoint selectors from `audio input`, `audio output`, `midi input`, or `midi output`, not hardware indexes.
- Audio route channels are **1-based on each endpoint**, in left/right order.
- Main targets and values are positional; optional labels and modifiers use `--flags`.
- Quote paths, session names, labels, and device names containing spaces.
- Fixed-arity commands reject unexpected arguments. Options cannot be silently ignored.

## Interactive Commands

Type `help` for commands grouped by purpose. System-related groups come first:
save & load sessions; status, signal & logging; and help, exit & shutdown.
A horizontal separator follows these groups. The overview command, `show`,
appears next, immediately before instruments & effects; then audio devices &
output; MIDI ports & routing; and sequencing, tempo & Link.
The separator appears in both plain and interactive output.
Commands follow an explicit order within each group: `save`, `load`; `status`,
`ps`, `debug`; `help`, `quit`, `shutdown`; `show`; `track`, `get`,
`set`, `focus`, `rec`; `audio`; `midi`, `note`; and
`clock`, `ableton`, `seq`. The `exit` alias appears in the description of `quit`,
not as a separate row; it remains available as a command and completion.
Use `help <command>` for detailed syntax, defaults, and usage. Nested topics
such as `help track deck`, `help set .in`, `help set .out`, and `help midi generic`
focus on one operation; Tab completes valid topics. Unknown topics are errors.
The interactive overview uses one compact table, with a different colour for each
category's heading and command names; descriptions remain neutral. Descriptions
wrap to the terminal width; detailed help remains readable plain text.

The interactive client uses `prompt_toolkit` for the `vcpi>` command line
and Rich for terminal presentation. `help`, `get`, `status`, and the cached
`show` views use tables. Bare `show` prints a compact overview at the prompt.
Piped output remains plain text. Detailed responses such as `help <command>`
and `show audio` use the daemon's text.
Switch values use green for `true`/`on` and red for `false`/`off`.
Bare `1` and `0` in parameter values or binary choices follow the same colours;
track numbers, ranges and other measurements aren't switches.
Numeric `get` values with a usable range have ASCII bars; choices and switches
keep their existing display.

- Up/Down recall commands from the current client session.
- `Ctrl-C` cancels the current input without disconnecting.
- `Ctrl-D` on an empty prompt disconnects; `quit` and `exit` also disconnect.
- Redirected input or output uses the plain-text client, without Rich formatting.
- As you type, a hint below the input describes the argument at the cursor
  for common commands, including values Tab can't fill in. The hint hides
  while the completion menu is open. It doesn't select a target or change
  what a command acts on.
- For direct Python startup, install the package with `.venv/bin/python -m pip install -e .`.

The daemon accepts up to 16 simultaneous clients, including benchmark sessions.
Disconnect an unused client before retrying if the limit is reached. Each request
is limited to 64 KiB of UTF-8 including the newline. An incomplete or oversized
request closes that session without executing the command.

The default per-user socket must be in a directory you own, not a symlink or
writable by other users. If the daemon rejects the directory, use `--socket`
on both sides to select a trusted location. Custom sockets and the Raspberry Pi
service socket support group access.

When connected with `./vcpi` (or `python -m vcpi cli`), press `Tab` after a
command or partial argument to show matching choices. Suggestions come from the
daemon's shared command grammar and cached state, not a separate client-side
command list. Tab does not execute commands, start audio, or read live plugin
parameters.

| Context | Suggestions |
|---|---|
| Command name / `help` | Available commands and help topics |
| `focus` | Track numbers 1–16, including empty tracks |
| `audio` | `input` and `output` for device discovery |
| `set <track> .in` | `off`, cached input selectors, then distinct device-local left and right channels |
| `set <target> .out` | `off`, cached output selectors, then distinct device-local left and right channels |
| `midi` | Directions, controllers, `input` and `leds` branches, directional port names, and open generic inputs for `stop` |
| `seq` | Actions, sequence banks, and target tracks |
| `ableton` / `debug` | Link actions and debug on/off |
| `clock` / `clock source` | Transport actions and timing sources |
| `note` | Track targets and note option flags |
| `track` | Track types, installed plugins, patch names, sample packs/samples, and loaded effect indexes for `fx clear` |
| `show` / `get` / `set` | View or parameter targets and loaded effect indexes |
| `get` parameter names | Track and bus mixer controls, cached musical controls, and applicable listing flags |
| `get <target> <listing flag>` | No further arguments |
| `set` parameter names | `.in` on numbered tracks, `.out` on every target, track mixer controls, master `.gain`, cue `.enabled`, `.level` and `.mix`, cached controls and plugin settings; no plugin MIDI helper or unused slots |
| `set` value | `on` for `.focus`; free or already owned channels and `off` for `.midi_in`; `on` and `off` for `.mute`, `.solo` and `.enabled`; plugin boolean literals and enum choices |
| `save` / `load` | Saved session names from the daemon user's `~/.config/vcpi/sessions/` |
| `ps` | `--all`, `--cpu`, and `--mem`; conflicting/used options are not offered |

Incomplete quotes and multiword plugin/enum names are completed as a whole,
without duplicating words already typed. Session names containing spaces are
quoted on insertion. Arbitrary gain, EQ, tempo, note, velocity, and duration values are not
guessed. Commands without arguments have no additional suggestions; unavailable
hardware or empty plugin/effect lists may also yield no choices.

## Track Focus

| Command | Description |
|---|---|
| `focus` | Read the current selection as `Focused track: N` |
| `focus <1-16>` | Select a track and report the resulting focus |
| `get <1-16> .focus` | Read whether that track is selected (`on` or `off`) |
| `set <1-16> .focus on` | Select that track |

Focus belongs to the application and is shared by the CLI and controllers.
It starts at track 1, accepts empty tracks, and does not change MIDI routing,
playback, song selection or transport. Invalid or excess arguments leave focus
unchanged. Focus is saved and restored with sessions; omitted focus defaults to track 1.
The `Mixer:` group in `get <track>` shows `.focus` with the other track controls.
Exactly one track is focused: there is no `.focus off` setter. The direct
`.focus` forms work even if the track has no source.

## Mixer Parameters

Use `get <track> <name>` to read a mixer parameter, or
`set <track> <name> <value>` to change it. The leading dot distinguishes the
mixer from the source: `set 1 .gain 0.5` sets track gain, not a plugin control.

| Name | Values | Targets |
|---|---|---|
| `.gain` | Linear gain, 0 to 1 | Loaded track or `master` |
| `.low`, `.mid`, `.high` | EQ cut/boost, −24 to +6 dB; 0 is flat | Loaded track |
| `.delay` | Relative track delay in milliseconds, −1000 to +1000; 0 is neutral | Loaded track |
| `.mute`, `.solo` | `on` or `off`; an explicit state is required | Loaded track |
| `.focus` | `on` selects the track; reads report `on` or `off` | Any numbered track, even empty |
| `.in` | `<endpoint> <left> <right>` or `off` | Any numbered track, even empty |
| `.out` | `<endpoint> <left> <right>` or `off` | Any numbered track, even empty, `master` or `cue` |
| `.out_delay` | Added delay in milliseconds, 0 to 1000 | Any assigned numbered, `master` or `cue` output |
| `.enabled` | `on` or `off` | `cue` |
| `.level` | Linear headphone gain, 0 to 1 | `cue` |
| `.mix` | 0 for focused track, 0.5 for equal blend, 1 for master only | `cue` |

Reads show the range or choices; writes report the applied value. There is no
CLI toggle. `get master .gain` and `set master .gain 0.8` work without effects.
`get <track>` lists `Source controls:` followed by `Mixer:`; use `--controls`
for source controls alone, or `--all` for all four source groups plus mixer.
On empty tracks, `get <track>` and `get <track> --all` list only `.focus`,
`.midi_in`, `.in` and `.out` in the mixer group.
`get master` lists gain, output and, if loaded, the first master effect's controls.
`get cue` lists the headphone output and its controls.

Track delay changes when the track's audio is heard on all of its routes,
without changing MIDI timestamps or the deck's beat grid. For example,
`set 3 .delay 8` delays track 3 by 8 ms. A negative value makes that track
earlier *relative to the other loaded tracks* by adding delay to them, not by
triggering live notes before they arrive.

Output delay is separate: `set cue .out_delay 6` adds 6 ms to the selected
headphone output only. To align two sound cards, measure the same click on
both and delay the faster output. Use `0` to remove the correction.

### Hardware inputs

Run `audio input` to find the exact selector and channel range. Choose two
distinct channels on that device, left first. For example:

```text
set 1 .in "XONE 96 USB 1" 3 4
get 1 .in
show audio
set 1 .in off
```

A compatible **VCV or Pd source plugin** receives live input. Route the input
through the patch to hear it. Loop tracks use this input only for recording.
There is no dry feed to inserts, EQ, the fader, master, cue or direct outputs.

`get` shows the saved preference even for an empty track, a deck, an
incompatible plugin or a disconnected device. `off` clears just that input.
When using an external mixer, keep the plugin return out of the mix sent
back to its input to avoid feedback.

### Loop tracks

```text
track 2 loop --name "Synth loop"
set 2 .in "Your input device" 3 4
focus 2
rec
rec status
```

Open an audio output before recording. `rec` is the master record action;
you can also press the BeatStep Pro's **Rec** button with its transport
configured to send MIDI Machine Control (MMC Record Strobe). Only the focused
loop track records, and it needs an active `.in`. The take starts on the next
bar of the shared clock and captures four bars in 4/4 at the tempo when armed
(20–400 BPM).
`rec status`, the dashboard, and [F12 Loop Recorder](startup.md#loop-recorder)
show when the take is armed, how many bars are left during recording, and when
it is being saved.
The recorder finds the first beat and rotates the stereo WAV to start there;
without a clear beat it keeps the original start.

The deck plays the resulting take continuously. While the next take records,
the previous loop keeps playing. Press Rec again to start another take; if
one is still in progress, that press queues one more without cutting it short.
The queued take uses the track that was focused at that press; moving focus
doesn't retarget either take.
Every take gets its own file in `loops/`, and you can load those WAVs into
ordinary decks later. Re-recording keeps the loop track's mixer and effects.

### Hardware outputs

Run `audio output` for exact selectors and channel ranges.
Use the same `.out` syntax for a track, master or cue:

```text
set <1-16|master|cue> .out <endpoint> <left> <right>
get <1-16|master|cue> .out
set <1-16|master|cue> .out off
```

For example, to send two tracks to separate strips on an external mixer and
monitor on a second device, substitute the selectors from `audio output`:

```text
set master .out off
set 1 .out "XONE 96 USB 1" 1 2
set 2 .out "XONE 96 USB 1" 3 4
set cue .out "XONE:K2" 1 2
set cue .level 0.1
set cue .mix 0
set cue .enabled on
get 1 .out
get cue
show audio
```

Channels start at 1 on each device. The first number is left, the second
right. Routes on the same device share a stream and cannot share channels.
`get` shows the preferred assignment even when the device is unplugged;
`show audio` shows which outputs are active.
`show <track>` lists a configured direct route separately from the master
hardware output, including when either route is unavailable.

A track's direct output is taken **after inserts, before EQ and fader**.
Track mute and solo do not silence it. The track still feeds the internal
master through the normal mixer controls. `set master .out off` clears only
the master hardware route; direct outputs and cue can run without it.

Cue follows focus and takes the track signal after EQ, before the fader.
Open its output before adjusting the controls. `set cue .enabled off`
silences headphones without closing the route; `set cue .out off` closes
and forgets it. To remove just one direct assignment, use `set 1 .out off`.

## Visualization Commands

The `show` command uses cached control-side
metadata from the native JUCE VST3 host. Parameter inspection uses `get`,
described under [Plugin Commands](plugins.md#plugin-commands). Numeric parameters retain
display values and unit-qualified names (kHz displays use Hz values).
Text choices and boolean switches are inferred at load even when a plugin
omits VST3 step counts. `raw_value` remains normalized.

**`show`** prints a compact operational overview in both interactive and piped
clients. The overview includes all sixteen tracks, routes, source/FX summaries,
master/output, connected controllers, and clock, with Problems last. It does not enter a
full-screen interface.
In the interactive view, ASCII gain gauges appear in the existing route/value
column. They show cached gain settings for loaded tracks and the master bus,
not live audio levels.
Inspection is read-only; parameters belong to `get`, not another parameter dump.

| Command | View |
|---|---|
| `show` | Compact whole-system overview |
| `show midi` | Separate controller groups, then general MIDI inputs, channel and sequencer-bank routes, clock, and deck MIDI bindings |
| `show midi midimix` | MIDI Mix input, LED output, and mappings, including ranges, feedback and inactive slots |
| `show midi beatstep` | BeatStep Pro input, fixed note routes, focus selectors, focused rotaries, performance pads and inactive slots |
| `show midi xonek2` | Xone:K2 red-layer controls, focused deck and staged song, and LED output |
| `show audio` | Audio diagnostics first, followed by routing and stream status, ending with master output, headphone cue, and problems |
| `show 1` … `show 16` | MIDI routes and controller bindings, source details, a separate BPM-sorted playlist table for decks, then General track details (chain, mixer, worker, output) |
| `show <track> playlist` | Full titles, song IDs and source paths for a deck playlist |
| `show <track> fx <index>` | Selected track effect and its plugin metadata |
| `show master` | Master chain, gain, control, output and stream format |
| `show master fx <index>` | Selected master effect and its plugin metadata |
| `show all` | Overview and standard views, including controller mappings and loaded effects |
| `screen [overview\|decks\|mixer\|playlist\|track\|session\|signal\|auto\|follow]` | Report the dashboard page shared by the USB and web displays, pin a page, start a slideshow, or follow control activity |

Effect selectors require an explicit 1-based index; `show master` never implicitly
selects an effect. Quoted arguments use the same shell parsing in interactive
and plain clients.

The MIDI group in `show <track>` is the track-specific view of the same routes,
sequencer banks and controller mappings. Use `show midi` to compare across tracks
and inspect controller connections, clock and global bindings.
The same controller maps are available in [F6 → Hardware Controllers](startup.md#hardware-controllers).

Controller views describe **configured expectations**, not mappings read from the
hardware. The physical controller template must match vcpi's map; vcpi does not
verify or upload it. MIDI Mix uses a fixed CC/note map and accepts all channels;
BeatStep uses its configured application profile.

Each binding separates Control, Message, Target, Cached value and State.
Bindings include range, input mode, LED feedback and unavailable reasons where
applicable. `mapped`, `disconnected`, `unbound`, `unsupported` and `unavailable`
describe different conditions. A track being muted or audio being stopped does
not disable its controller bindings.

The overview keeps one row per stage; focused views retain full values through
wrapping. Health colours come from explicit state: green for healthy/mapped,
yellow for warnings/unavailable conditions, red for errors and dim for neutral
entries.

Generic MIDI inputs share the channel map; sequencer banks target tracks directly.
On every loaded strip (VCV, Pd or deck), the MIDI Mix knobs control high, mid
and low track EQ from top to bottom. Each band spans −24 to +6 dB, with MIDI
values 63 and 64 at 0 dB. EQ settings are saved with the session. Use
`set <track> <parameter> <value>` to adjust instrument sound controls instead.
Track mute, solo exclusion and zero mixer gains can block a track from the
master mix without silencing its direct output or focused headphone tap.
Disabled tracks, paused decks and worker/owner failures can block all three.
The overview lists a track's eligible paths; `show <track>` shows their
individual states. This is cached routing eligibility, not a signal meter.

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
or the CLI; all eight are off when the focused track is in the other bank.

**Bank Left** (note 25) selects tracks 1–8; **Bank Right** (note 26) selects
tracks 9–16. The mixer starts on Bank Left. Switching banks preserves focus
and mixer values, and updates the bank and strip LEDs. After switching, each
strip fader waits until it reaches or crosses the new track's current gain.
Knobs remain direct and the master fader is global. LED feedback requires
`midi midimix leds <port>`.

Except for `show audio`, these views read cached applied values and routing
eligibility without native-owner requests. `show audio` also reads render
counters and lifetime peaks, **not live meters or proof of audible sound**.
No view scans hardware or changes routing. Link tempo is the cached configured
tempo, not a fresh peer-tempo reading. Audio input discovery does not open capture.

Cached views can lag behind a newly exited owner; `status` may detect it before
the next `show` snapshot. Missing cached values are marked as such.
`show <track>` includes worker diagnostics and cached instrument metadata:
vendor, version, category, type, ID, latency, description and parameter counts.
**Path** is the plugin location on instrument and effect views; **VCV patch**
and **PD patch** show the patch file separately. Deck views show the
**Playlist locator** (which may be a `session:…` label) and the file path of
each playlist entry.

```text
show 1
show 1 fx 1
show master fx 1
```

Metadata inspection is part of `show`; there is no `info` command or alias.

To inspect the corresponding parameters, use `get`:

```text
get 1             # track 1 source controls and mixer
get 1 fx 2        # track 1, second effect
get master        # master mixer gain, output and first effect controls, if loaded
get cue           # headphone output, enabled state, level and blend
```

For example, the plain-text output for numeric parameters with range metadata is:

```text
  cutoff_hz = 880.0 Hz  (range 20 .. 2e+04)
  resonance = 0.3  (range 0 .. 1)
  attack_ms = 50.0 ms  (range 0 .. 5000)
```

Choice parameters list available choices instead of a numeric range:

```text
  mode = Hall  (choices Room, Hall, Plate)
```

## Status and Exit

| Command | Description |
|---|---|
| `status` | Show system status, including master output, headphone cue, MIDI connections (including Xone:K2 input and output), and dependency availability |
| `ps [--all] [--cpu\|--mem]` | Show daemon/child processes and threads; optionally sort by descending CPU or resident memory |
| `debug [on\|off]` | Show current logging level; enable DEBUG or return to INFO |
| `shutdown` | Shut down the vcpi daemon process |
| `quit` / `exit` / `Ctrl-D` | Disconnect this client session |

On a clean shutdown, the daemon drains inputs already queued for the audio owner
before tearing down audio.

`shutdown` acknowledges the request before saving and closing audio and MIDI
resources. The client can exit while teardown is still running; wait for
`[Host] Shutdown complete` in the daemon log before restarting.

On connection, the startup banner shows the daemon’s source revision (if known),
license, and project URL. Its logo uses a diagonal yellow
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
The last rows summarize the audio stream, master and cue outputs, clock,
transport, and failures.

Preferred inputs and outputs are stored by endpoint and channels, not by position
in a hardware list. Inspect active routes with `show audio`.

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
