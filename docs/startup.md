# Startup and Configuration

[Documentation index](README.md)

## Startup Modes

| Command | What it does |
|---|---|
| `./vcpid` | Starts headless server mode; creates `.venv` and synchronizes dependencies |
| `./vcpi` | Connects interactive client mode; creates `.venv` and synchronizes dependencies |
| `python -m vcpi serve` | Starts headless server with Unix socket control |
| `python -m vcpi cli` | Connects to a running headless server |
| `./vcpi --cli` | Opens the same prompt without full-screen setup panels |

Server startup displays the vcpi logo, source revision (if known), license, and
project URL before initializing the host, regardless of `LOG_LEVEL`. The CLI
shows the daemon’s project information when it connects.

Both launchers install the application in editable mode when the environment is
new, `requirements.txt` or `pyproject.toml` changes, or imports point to another
checkout. They ignore the working directory and `PYTHONPATH` when resolving
Python imports. After installation, the launcher checks that `vcpi` resolves to
this checkout before recording success in `$VENV_DIR/.vcpi-requirements.txt`
and `$VENV_DIR/.vcpi-pyproject.toml` (`VENV_DIR` defaults to the repo `.venv`).
Unchanged metadata and a matching import location skip installation. Failed
installs or mismatched imports stop startup and are retried on the next launch.
If two checkouts share `VENV_DIR`, each launcher runs its own source even if the
other checkout reinstalls the package during startup. The daemon’s audio workers
also load the native extension from that checkout. Use separate environments for
checkouts that require different versions of dependencies.
Direct Python startup requires the [manual setup](#manual-setup) below.
`./vcpid` builds the native extension incrementally before starting the daemon.

Default socket path (server and client):

```text
$XDG_RUNTIME_DIR/vcpi/vcpi.sock
# fallback: /tmp/vcpi-<uid>/vcpi.sock
# root fallback: /run/vcpi/vcpi.sock
```

To connect from another machine, SSH into the host and run `./vcpi` there.

## Terminal setup panels

`./vcpi` opens the normal `vcpi>` prompt. The shortcut bar groups pages by
color, and the function keys switch directly from any panel:

| Group | Shortcuts |
|---|---|
| Yellow — Setup | **F1** Command, **F2** Audio, **F3** MIDI, **F4** Tracks |
| Green — Performance | **F5** Mixer, **F6** Track Parameters, **F7** Decks, **F8** Loop Recorder |
| Purple — Less-used panels | **F9** Clock & Transport, **F10** Sequencer, **F11** Signal Check, **F12** Sessions |

The `vcpi>` prompt and any unfinished command stay below the shortcut bar.
Inside a panel, the prompt is aligned to the right.
On Command, the bar shows **F2–F12**; use those function keys to keep native
mouse scrolling and text selection. Inside a panel the shortcuts are also
clickable, the current panel is underlined, and **F1** returns to Command.
Start typing on any panel to edit `vcpi>` in place, unless a value field has focus.
Press **Enter** to submit and see the result on Command. The prompt uses the same
history and completion as Command.
Pressing **Enter** on an empty Command prompt leaves the shortcut bar in place.
Use `./vcpi --cli` to disable panels. Redirected input or output also uses the
plain client with no panels.

### Audio Setup

Press **F2** to open Audio Setup. On the left, use **↑/↓** or click to choose
**Master**, **Cue**, or a loaded track's **Direct output**. An **Audio input**
entry appears for loop tracks and VCV or Pd sources that accept audio.

The right pane follows your selection and shows the device and both channel
lists without dropdowns. Press **Enter** or **→** from the route list to focus
the device list. Use **↑/↓** within a list and **←/→** or **Tab** to move between
controls. **Enter** advances from a list or activates a button. Channel numbers are
1-based on each device and must differ. Devices with ambiguous names or fewer
than two channels in the selected direction are listed but can't be selected.

Nothing changes until you activate **Apply**. Choose **Off** to disconnect
the route, or **Reload** to rescan devices and reload the configured route.
**Esc** goes back without applying pending edits; from the route list it
returns to the prompt.

#### Audio Diagnostics

In **F2 Audio Setup**, click **Diagnostics** or press **Ctrl+T**. The first
snapshot loads when you open the view. Choose the audio engine or a loaded
track on the left, and use **Tab** to scroll its details. Click **Refresh**
or press **Ctrl+R** for a new snapshot; the view does not poll the audio owner.

The engine page shows stream format, callback errors, underruns, and deadline
misses. Track pages show worker failures, missed blocks, and MIDI queue
counts. Peaks are lifetime high-water marks, not live meters; use **F11
Signal Check** for current mixer peaks. Press **Esc** or **Ctrl+T** to return
to routing without discarding pending edits.

### Track Parameters

Press **F6** at `vcpi>` to open Track Parameters. The focused track is selected
initially. Use **↑/↓** in the list of all 16 tracks to show a different track's
source and insert controls on the right, without changing daemon focus.
Use **Tab** to move between controls and **Ctrl+R** from the track list to reload.

Flip switches **On** or **Off** by clicking or pressing **Space** or **Enter**.
Choose an option from the horizontal strip by clicking it or pressing **←/→**.
Switches and choices apply immediately. Sliders update the exact-value field and
apply as you drag or press **←/→**. To enter a value manually, click or tab
into the field and type over the selected value, then click **Set** or press
**Enter**. Use **Ctrl+A** to select the whole value again. **Current** keeps
updating while you edit, but live updates don't move a focused slider or replace
the exact value you're working on. A submitted edit still shows the value the
engine accepts.
Deck seeks and song selections show a **Pending** value until playback
commits the change.

### Mixer

Press **F5** at `vcpi>` to open the Mixer. The left list shows Master, Cue,
and all 16 tracks. Meter bars show live peaks (post-fader on tracks), and
**M** and **S** mark muted and soloed tracks. Use **↑/↓** or click to select
a channel without changing the daemon's track focus.

On the right, adjust a loaded track's fader, mute, solo, EQ, or delay; select
Master for its level or Cue for its on/off, level, and cue/master blend. Open a
cue output in **F2 Audio Setup** before adjusting Cue.
Sliders and switches apply immediately. Type an exact value and press
**Enter** or click **Set** to write it. Press **Esc** to return to the prompt.

### Decks

Press **F7** to browse loaded deck and loop tracks without changing the daemon's
track focus. Use **↑/↓** in the deck list, then **Enter** or **Tab** to move to
the playlist. The playlist is sorted by detected BPM; slot numbers stay the same.
Press **Enter** on a song or click it to request it. **Requested** means the
switch is in progress; **Loaded** marks the song the engine has actually switched
to. If a request fails, the panel shows the error and leaves the loaded marker
on the current song.

Use **Tab** or the mouse for **Play/Pause**, **Cue** (recall and pause), and
**Set Cue** (store the current position). Transport controls target the loaded
song and are unavailable during a song switch.

#### Deck Performance

In **F7 Decks**, click **Performance** or press **Ctrl+T**. The deck list stays
on the left; the controls on the right affect the loaded song on that deck,
not the highlighted playlist entry.

The read-only **Deck Timeline** shows the loaded song’s cached waveform,
playhead, saved cue, phrase starts, and active loop range. A pending seek
has its own marker until the seek takes effect. An armed loop has no range
until it starts; a queued resize or exit still shows the current loop bounds.
While a different song is buffering, the timeline stays on the loaded song.

- **Sync** shows whether tempo and phase sync is off, requested, or active.
- **Arm Loop** waits for the next shared downbeat. Cancel before it starts,
  or exit an active loop at its end. Pick a loop length and choose **Set Size**;
  if a resize is queued, the current and requested lengths are shown separately.
- **Previous Phrase** and **Next Phrase** use the song's detected phrase starts.
  Jumps require a beat grid and are unavailable until an engaged loop is off.

Controls are unavailable during a song switch. The panel shows what is
blocking an action rather than applying it to the next song. Click **Playlist**
or press **Esc** or **Ctrl+T** to return to the playlist; press **Esc** there to
return to Command.

### MIDI Setup

Press **F3** to connect or disconnect generic MIDI inputs. Select a port on the
left, then choose **Connect**, **Disconnect**, or **Forget** for a saved input
that isn't connected. Ambiguous names and ports reserved by controller
integrations cannot be opened here. Use **Reload** or **Ctrl+R** after plugging in
hardware or changing MIDI configuration from another client.

On the right, the grid shows all 16 MIDI channels and their assigned tracks
(`—` means unassigned). All generic inputs share this grid. Use the arrow keys
and **Enter**, or click a cell, to select a channel. Choose a destination track
or **Unassigned**, then activate **Assign**, **Move**, or **Clear**. Moving an
assigned channel shows both its old and new tracks before you apply. If another
client changes the channel first, MIDI Setup shows the new assignment instead
of overwriting it. You can route to an empty track before loading a source.
Press **Esc** to return to Command.

#### Hardware Controllers

In **F3 MIDI Setup**, click **Hardware Controllers** or press **Ctrl+T**.
Choose **MIDI Mix**, **BeatStep Pro**, or **Xone:K2** with the arrow keys or
mouse. Select an **Input** or, for MIDI Mix and Xone:K2, an **LED output** port
and apply the change. Choose **Off** to disconnect that direction and forget its
saved port. For BeatStep Pro, **Off** also disables automatic reconnection.
Ambiguous ports and ports in use or reserved for another role cannot be selected.
Use **Ctrl+R** after plugging in hardware to see the current port choices.

The view shows active and saved connections. Tab to the binding list to inspect
a control's MIDI message, current target, cached value, and why it may be
inactive. The binding map reflects what vcpi expects; editing a port doesn't
change the controller's mapping. Press **Esc** or **Ctrl+T** to return to
generic MIDI routing.

#### MIDI Monitor

In **F3 MIDI Setup**, click **MIDI Monitor** or press **Ctrl+G**. The monitor
shows recent notes, CCs, pitch bend, and channel pressure from generic MIDI
inputs. Each row shows the input port, channel, value, and the track assigned
when the message arrived. **Unmapped** means the channel had no assignment.
This confirms receipt, not that a plugin produced sound.

Use the filter to narrow the history by port, message, channel, or track.
**Pause** freezes the view without recording events from the pause; **Clear**
clears only your history. The daemon keeps a short, in-memory history while
monitoring is active. Leaving the view, switching panels, or disconnecting
stops capture for that client. Press **Esc** or **Ctrl+G** to return to routing.

### Track Setup

Press **F4** to see a track's source and insert chain, or choose **Master** to
see its inserts. Press **Enter** on a track to open its actions. Browse Pd or
VCV patches, create a loop track, or append a VST3 effect. You can also enter an
asset name or path on the daemon. For a deck, choose an audio file or load a whole directory as a
playlist. Turn off the sync-ready filter for audio that doesn't need a beat grid.

Select an insert to preview its removal. Loading, clearing, and removing inserts
all show a preview before making changes.
Read what will change, then choose **Confirm** to apply or **Cancel** to keep
playing the current setup. Use **F6** to edit track parameters, **F7** for deck
transport, and **F2** or **F3** to configure audio or MIDI routing.

### Sessions

Press **F12** to browse named [sessions](sessions.md). The preview shows what the
file would restore without changing the live set. Use **Save As** for a new
name, **Overwrite** to replace the selected file, or **Load** to replace the
live set. Review the change before confirming. **Ctrl+R** reloads the file list
and preview; **Esc** cancels a preview or returns to Command.

### Clock & Transport

Press **F9** to see live BPM, bar and beat position, shared transport state,
and both the selected and active clock sources. The clock status shows when
the daemon is acquiring an external clock, holding over after loss, or
following a clock without a confirmed downbeat.

Choose a clock source with **↑/↓** and **Enter**, or click it. Use **Tab**
to enter a BPM and enable or disable Ableton Link. An external clock can
override a manually set tempo. **Start** resets to beat one, **Stop** pauses
the shared transport, **Continue** resumes from the stopped position, and
**Align** resets to beat one without changing whether transport is running.
Deck play/pause remains independent in **F7 Decks**.

### Sequencer

Press **F10** to browse the 16 sequence banks. The selected bank shows its
one-bar pattern, the current step, and whether it is queued for the next bar,
playing, or waiting for transport or audio.

Enter space-separated note names such as `C4 Eb4 G4` and apply the pattern.
Choose a destination track and **Link** to route the bank. **Unlink** detaches
only that bank; other banks on the same track keep playing. **Clear Bank**
asks before removing the pattern and link. **Ctrl+R** reloads the bank and
discards its draft. Use **F9 Clock & Transport** to start or stop the shared
transport.

### Signal Check

Press **F11** to trace a track from its configured MIDI and audio inputs
through its source, inserts, mixer, and output routes. Use **↑/↓** or click a
track to inspect it without changing the daemon's track focus. The panel shows
the first known blocker and points to the relevant setup or performance panel.

Routing status describes what could pass signal, not whether anything is
playing. The separate peak readout measures the selected track's post-fader
send to the master mix and the whole master mix. It does not measure inputs,
direct outputs, or headphones. A muted master send can coexist with a working
direct output.

### Loop Recorder

Press **F8** to see the focused track and its capture input. Create a loop
track in **F4 Tracks**, assign an audio input and open an audio output in
**F2 Audio**, then use `focus <track>` to make that track the record target.
The panel follows shared focus; it never changes it.

Click **Record**, or press **Tab** to focus it and **Enter** to start a take.
The recorder arms for the next bar and captures four bars. The panel shows
the active track, bars left, and when the take is being saved. **Queue Next
Take** schedules one more recording for the focused track without interrupting
the current take. Changing focus does not retarget an armed or queued take.
The previous loop keeps playing until the new take is ready.

## Web display

Open `http://<vcpi-host-ip>:8420` from a phone, tablet, or computer on the same
network. The daemon starts this read-only display automatically, even without
a USB screen. It shows the same dashboard page and follows the same `screen`
commands and controller activity. The vector display switches automatically to
a 16:9 layout in wide windows and keeps the compact layout in narrow or portrait
windows. Tap **Fullscreen** to hide the browser controls. If your browser can't
enter fullscreen from a tab, the button shows a workaround. On iPhone or iPad,
open the dashboard in Safari, choose **Share → Add to Home Screen**, leave
**Open as Web App** on if shown, and launch the new icon. If the daemon
disconnects, the display reconnects automatically.

See [Dashboard Examples](dashboard.md) for all seven pages, including the wide
and compact layouts.

The display listens on all IPv4 interfaces. It has no login or encryption and
anyone who can reach the port can see the dashboard. Use it on a trusted network
and don't forward port 8420 to the Internet. This does not expose the Unix
command socket or allow remote playback control. If port 8420 is already in
use, the daemon logs a warning and continues without the web display.
When running a modified build, see the [source-offer requirements](../README.md#license).

## Manual setup

Direct Python startup does not install dependencies or build the extension.
Install the [platform prerequisites](../README.md#setup), then run these
commands from the repo root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python build_native.py

# Terminal 1
.venv/bin/python -m vcpi serve

# Terminal 2
.venv/bin/python -m vcpi cli
```

Build on each target machine using its own virtual environment. Linux uses
PortAudio's ALSA backend; macOS uses CoreAudio. VST3 bundles must match the target
OS and CPU architecture. Do not copy `.venv`, `build/`, or compiled extensions
between platforms. Set `CMAKE_BUILD_PARALLEL_LEVEL=1` on memory-constrained systems.

### macOS SDK troubleshooting

The native build resolves the macOS SDK before initializing the compilers. A
CMake `CMAKE_OSX_SYSROOT` with the required headers takes precedence, followed by
`SDKROOT`, then SDK discovery through `xcrun`. SDK names supplied via
`CMAKE_OSX_SYSROOT` are also resolved through `xcrun`.

If headers such as `TargetConditionals.h` or `assert.h` are missing, run
`xcrun --sdk macosx --show-sdk-path` and check that the reported SDK exists.
After an Xcode or command-line tools update, repair the active developer
directory with `xcode-select` if needed and unset any obsolete `SDKROOT`.
Rerun `./vcpid`; stale cached SDK paths refresh automatically, and you do not
need to delete downloaded dependencies.

## Command history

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
| `--midi-input <port> [port ...]` | restored | Named MIDI inputs; repeatable, occurrences accumulate |
| `--midimix-input <port>` | restored | Named MIDI Mix input |
| `--midimix-output <port>` | restored | Named MIDI Mix output for LED feedback |
| `--beatstep-input <port>` | restored, otherwise discovered | Named BeatStep Pro input |
| `--output <endpoint>` | restored, otherwise unopened | Start master on channels 1 and 2 of this named endpoint, overriding the saved master route |
| `--session <path>` | `~/.config/vcpi/session.json` | Automatic session file path |
| `--autosave-interval <seconds>` | `60` | Periodic session save interval; `0` disables periodic saves |
| `--no-restore` | off | Skip restoring the automatic session at startup |

When running `serve`, vcpi reopens saved master, cue and direct outputs by endpoint and
channel pair. An explicit `--output` overrides only the master, without opening
the saved master first. Without a saved or explicit route, audio stays stopped;
use `audio output` and `set master .out <endpoint> <left> <right>`.
If an output isn't ready at startup, the daemon checks again about every two
seconds and opens the requested route when it becomes available. It doesn't
substitute another device.

A saved headphone route can reopen on its own and keeps its saved on/off state.
If the headphone endpoint is missing or its channels overlap the master on the
same endpoint, only cue stays closed. `--no-restore` skips all saved routes.

Precedence for tempo, timing source, Link, and device connections is **defaults → restored
session → explicit startup options**. Overridden saved connections are not
opened first. Explicit `--midi-input` replaces the saved input selection; use
multiple values or repeated occurrences to open several inputs. Sample rate and
buffer size come from startup options/defaults, not the session.

```bash
./vcpid --sample-rate 48000 --buffer-size 512 --bpm 128 --no-link
./vcpid --midi-input "Pad Controller" --midi-input "Keyboard MIDI" --output "USB Audio"
```

Only one server instance per user is allowed, even if you pass a different
socket path. If a server is already running (e.g. via systemd `payload.service`),
`./vcpid` will refuse to start. Connect to the running instance with `./vcpi`
instead. The server lock is released when the process exits, even after a crash.

## USB startup screen

On macOS and Linux, the daemon automatically draws the vcpi logo when it finds
a Turing/TURZX 3.5-inch Rev A screen (`1a86:5722`, `USB35INCHIPSV2`). The logo
and dashboard are rotated 180° from standard landscape. If the
screen is absent or disconnects, the daemon looks for it once a second and
redraws the dashboard when it returns. No flag or separate driver setup is needed.
Unplugging is detected even when the dashboard is idle. On Linux, the daemon
user needs read/write access to the panel's `/dev/ttyACM*` device (usually through
the `dialout` group or a udev rule). Only one program should drive the screen at
a time.

The logo gives way to **Overview**: tempo, clock, transport, running beat count,
four-beat bar phase, and master and cue outputs. Every dashboard page shows
system-wide **CPU** and **MEM** usage. The percentages refresh about once a
second, and each readout turns red when its usage exceeds 80%. CPU usage is
averaged across all cores. The bar phase lights one marker at a time and
jumps to the next on each beat. The beat count and marker follow the shared
transport and freeze when it stops.
**MASTER OUT** and **CUE OUT** each show the device name and its status.
**ON** means the output is enabled, not that sound is necessarily playing.
Below **CUE OUT**, **VOL** and **MIX** show the headphone settings as percentages,
even when cue is off. A mix of 100% is master-only.
Each dashboard page shows the daemon's seven-character commit ID beside the vcpi
wordmark when the revision is known.
Clock health shows Link peer count, BeatStep Pro lock, or waiting/holdover
status. The warning line stays blank when healthy. An audio output or owner
failure takes priority over a failed track, then a recent underrun. An
underrun warning clears five seconds after the last increase in the counter.

Use `screen decks` for the focused deck and its track waveform, or `screen mixer`
for eight track strips and a dedicated master strip. `screen playlist` pins the
focused deck's playlist, and `screen overview` returns to the first page.
**Follow** is the startup default: it switches to Overview on clock, transport,
audio, or Xone:K2 headphone rotary changes; Mixer on mixer adjustments or MIDI Mix
bank changes; Playlist on song selection; Session on Xone:K2 or BeatStep loop
controls; Decks on other deck controls; and Track Focus on instrument source
controls. Selecting a track, even if it's already focused, brings up
Decks for a deck or Track Focus otherwise. Routine beat and playback progress
do not switch pages.
`screen auto` rotates through the performance pages every 10 seconds, starting
from the current page (or Overview if Signal Check was open).
`screen follow` returns to Follow mode.
`screen` reports the current page and mode. Selecting a named page or pressing
a page pad pins the result and leaves Follow or slideshow mode.

Decks, Playlist, Session, and Signal Check show the song’s embedded artist and
title when available. If the title is missing, they use the playlist title
(normally the filename).
On Decks, long labels scroll so you can read the full text. For the featured
deck, it shows the phase offset in beats and on a centered
meter: left means delayed, right means advanced. It also shows the momentary
nudge value while a nudge is active.
The vertical pitch fader shows slower playback above zero and faster playback
below it. The BPM readouts compare the song's grid tempo (Auto, ×2 or ×½),
current playback tempo, and shared clock. The color waveform under the seek bar highlights
changes in energy. See the [Decks example](dashboard.md#decks--screen-decks).

Playlist shows up to seven songs per page in the controller's tempo order, with
their original slot numbers, artist and title (falling back to the playlist
title), and grid BPM. The visible songs stay in place until you move past
the first or last song on the page. A requested song is marked as loading
until the deck confirms it. Turning the index control
still requests a load immediately; displaying the playlist does not change
playback or add a confirmation step.

`screen track` pins **Track Focus**. It shows the focused track's source and
assigned generic MIDI channels. For a deck, it shows the current song instead
of the deck name; for an instrument, it shows the last source control you
touched and its applied value. Mixer, deck transport, and playlist controls
retain their own pages.

`screen session` pins **Session**, a live map of deck loops. Each column shows
the track number, current song, loop length in bars, and state. Decks with the
loop off still show the chosen length. When a held loop differs from the chosen
length, the `SET` line shows the chosen length separately. If there are more than
six decks, track focus chooses the group of columns; in Follow mode, touching
a loop control shows that deck's group instead. Viewing the page doesn't change
playback or loop settings.

`screen signal` pins **Signal Check** for the focused track. It shows the
first known issue, if any, plus the cached path from MIDI input through the
source, track FX, master, and output. A missing MIDI route doesn't prove a track
is silent, and “No known blocker” doesn't mean a signal was measured. Follow and
the slideshow never open Signal Check on their own.

On the factory BeatStep Pro CONTROL map, G#/Mixolydian and A# cycle backward
and forward through the pages. Changing track focus or MIDI Mix banks does
not change the pinned page. The mixer follows the connected MIDI Mix's bank, or
the focused track's bank when no MIDI Mix input is open. The eight strips sit
side by side, with a tall peak meter and dBFS readout above each strip's controls.
Track meters read after EQ, fader, mute and solo, but before the master bus.
The master strip stays on the right in either bank. It shows master fader gain
and peaks after master effects and gain, before output clipping.
The bars rise from −30 to 0 dBFS; the numeric readouts still show quieter
peaks. `OVER` means the signal reached 0 dBFS. On a track it warns about
headroom, not necessarily clipping at the output. `-inf` means silence, and
`--` means audio is off. L, M and H are the track EQ bands; EQ and fader gain
are shown in dB.

The daemon turns off the display on clean shutdown. A missing screen is skipped
quietly, and an inaccessible screen does not block startup. If a previous
program left the screen garbled, unplug it and plug it back in before starting
vcpi.

## Server and client socket flags

| Mode | Flag | Default | Description |
|---|---|---|---|
| `serve` | `--socket <path>` | auto (see above) | Unix socket to bind |
| `cli` | `--socket <path>` | auto (see above) | Unix socket to connect to |

For a custom socket, pass the same path to both launchers:

```bash
./vcpid --socket /tmp/my-vcpi.sock
./vcpi --socket /tmp/my-vcpi.sock
```

The daemon replaces a stale socket only. It refuses to overwrite a regular
file, symlink, or a socket that is already accepting connections.

## Setting lifetime

| Settings | Lifetime and source |
|---|---|
| Sample rate, buffer size, socket, automatic session path, autosave interval | Startup options; restart the daemon to change |
| Instruments/effects, mixer, routing, tempo, Link, sequences, device targets | Session state; explicit startup options override matching restored settings |
| `debug on` / `debug off` | Current daemon and workers only; not saved in sessions |
| `LOG_LEVEL`, `VST3_PATH`, `VST_PATH`, `VCPI_PATCHES_DIR`, `CARDINAL_VST3_PATH`, `PLUGDATA_VST3_PATH` | Environment inherited at startup; runtime commands do not edit shell/service configuration |

## Logging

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

The daemon and its workers omit timestamps from log messages; `journalctl`
shows the journal's own timestamps.

Applied mixer changes (gain, EQ, mute, and solo) and source/FX parameter
changes still appear at INFO. Each control reports its latest applied value
after about 300 ms of quiet, rather than logging every MIDI event. Deck seeks,
cue recalls, and song selections report only after the deck confirms the change.
Song selection logs include the committed playlist index and song title.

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

Examples:

```bash
LOG_LEVEL=INFO ./vcpid
LOG_LEVEL=WARNING python -m vcpi serve
```

### Logged events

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
