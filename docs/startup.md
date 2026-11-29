# Startup and Configuration

[Documentation index](README.md)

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

## Server and client socket flags

| Mode | Flag | Default | Description |
|---|---|---|---|
| `serve` | `--socket <path>` | auto (see above) | Unix socket to bind |
| `cli` | `--socket <path>` | auto (see above) | Unix socket to connect to |

## Setting lifetime

| Settings | Lifetime and source |
|---|---|
| Sample rate, buffer size, socket, automatic session path | Startup options; restart the daemon to change |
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
