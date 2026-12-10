# Development

[Documentation index](README.md)

## Runtime model

The daemon uses a Python control process, a spawned audio-output process, and a
persistent process for each loaded track. The CLI is a separate Unix-socket client.
Command parsing, sessions, MIDI ports, sequencing, and Ableton Link stay in the
control process. Each track owns its Cardinal/plugdata or deck source and insert
effects on a native render thread; the PortAudio output callback mixes tracks
and runs master effects. Neither the callback nor track DSP calls into Python
or acquires the GIL. Shared-memory track transport adds one block of buffering.

Loading or replacing one track does not stop unrelated tracks. Read-only plugin
commands use cached snapshots; native imports are deferred to the processes
that own the audio resources. The native `PluginOwnership` guard is shared by
track rendering and master effects. Pd-state conversion stays on the control
thread; deck streaming and callback resources stay with their native owners.

## Source layout

| Path | What's there |
|---|---|
| `src/vcpi/` | Python package: `host.py` orchestrates runtime state; `server.py` and `client.py` handle the Unix socket. |
| `src/vcpi/commands/` | CLI handlers and completion (`cli.py`, `completion.py`); both use `assets.py` for discovery. |
| `src/vcpi/audio/` | Audio subprocesses, clients, and protocols. `client.py` and `track_client.py` expose the control interfaces; `backend.py` and `plugin_host.py` stay inside the native audio subprocesses. |
| `src/vcpi/sessions/` | Session snapshots and restore; file operations live in `persistence.py`. |
| `src/vcpi/controllers/`, `src/vcpi/presentation/` | MIDI integrations and terminal views, respectively. `timeline.py`, `link.py`, and `sequencer.py` in the Python package handle timing and sequencing. |
| Dashboard | In `src/vcpi/presentation/`, `screen_state.py` samples cached host state and `screen_dashboard.py` renders the shared Pillow and SVG layout. |
| `src/engine/` | C++ engine: `runtime.cpp` owns output/mixing, `track_runner.cpp` handles track rendering and MIDI, `deck_worker.cpp` handles deck media preparation and analysis, and `pd_state.cpp` converts plugdata state. |
| `patches/`, `tests/` | Bundled patches and Python regression tests, respectively. |
| `pyproject.toml`, `requirements.txt`, `build_native.py` | Package metadata, Python dependencies, and the native build entry point. |

## Native build cache

See [startup and configuration](startup.md#manual-setup) for the manual build
and [macOS SDK troubleshooting](startup.md#macos-sdk-troubleshooting).

CMake places the `_vcpi_native` extension in `src/vcpi`. The build cache lives at
`build/engine/<platform-architecture-python-abi>/<checkout-id>/`, where the
checkout ID is derived from the resolved checkout path. Moving or copying a
checkout selects a fresh cache rather than reusing incompatible absolute
CMake paths. Existing caches are left untouched, and the first build at the new
location may download the pinned build dependencies again.
