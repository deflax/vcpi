# vcpi Agent Guide

Read this file first in new sessions. It is a durable map of the repo, not a full spec.

## Overview

`vcpi` has a Python control plane and C++ audio engine with Ableton Link tempo sync for hardware-centric live setups. Start the daemon with `./vcpid` (or `python -m vcpi serve`) and connect with `./vcpi` (or `python -m vcpi cli`). Direct Python startup requires an editable package installation.

## Source of truth

- `README.md` — top-level repo map, quick start, and typical workflows
- `docs/README.md` — documentation index for startup, commands, and runtime conventions
- `requirements.txt` — Python dependency set
- `pyproject.toml` — Python package metadata and `src` package discovery
- `rpi-build/README.md` — Raspberry Pi image build and first-boot provisioning

## Top-level structure

```text
.
├── src/vcpi/      Python application package
├── src/engine/    C++ audio engine and Python bindings
├── patches/       Bundled Cardinal/Pure Data patches
├── rpi-build/     Raspberry Pi image build/provisioning tools
├── main.py        Top-level Python entry point
├── pyproject.toml Python package installation metadata
├── build_native.py Native engine build entry point
├── vcpid          Server launcher
├── vcpi           Client launcher
├── README.md      Project overview
└── docs/          Startup, commands, and operational reference
```

Hidden directories present in the workspace:

- `.git/` — git metadata
- `.venv/` — local Python environment
- `.opencode/` — workspace-local OpenCode tooling

## Where to look

For architecture or cross-subsystem work, start with the [project codemap](docs/codemap.md) for runtime boundaries, source entry points, and focused tests.

| Need | Start here |
|---|---|
| Startup flow and repo overview | `README.md` |
| CLI flags and command syntax | `docs/startup.md`, `docs/cli.md` |
| Main orchestration | `src/vcpi/host.py` |
| Real-time audio engine | `src/engine/runtime.cpp`, `src/engine/track_runner.cpp` |
| Python audio control | `src/vcpi/audio/control.py` |
| Audio process ownership and IPC | `src/vcpi/audio/` |
| CLI implementation | `src/vcpi/commands/` |
| Server/client split | `src/vcpi/server.py`, `src/vcpi/client.py` |
| Ableton Link integration | `src/vcpi/link.py` |
| Session save/restore | `src/vcpi/sessions/` |
| Generic MIDI input | `src/vcpi/controllers/midi_input.py` |
| Akai MIDI Mix mapping | `src/vcpi/controllers/akai_midimix.py` |
| Signal/status/terminal rendering | `src/vcpi/presentation/` |
| Plugin installation and discovery | `docs/plugins.md`, `src/vcpi/commands/assets.py`, `src/vcpi/audio/plugin_host.py` |
| Raspberry Pi deployment | `rpi-build/README.md`, `rpi-build/services/` |

## Runtime model

- `serve` starts the headless host and exposes a Unix socket control interface.
- `cli` connects to an already-running server.
- Server mode reopens saved master and cue routes; `--output` overrides only the master. Without a saved or explicit route, use `audio output` and `audio master <endpoint> <left> <right>`. `--no-restore` skips saved connections.
- Only one server instance per user is allowed.
- Default socket path is `$XDG_RUNTIME_DIR/vcpi/vcpi.sock` with fallbacks documented in `docs/startup.md`.

## Core repo conventions

- Tracks are `1-16`.
- MIDI channels are `1-16`.
- `fx_index` values in CLI commands are `1-based`.
- `master` refers to the global master effects bus.
- `set <track> .midi_in <channels|off>` assigns generic MIDI channels without opening hardware ports.
- Use `audio input` / `audio output` and `midi input` / `midi output` to discover current endpoint names. Audio channel pairs are 1-based on each endpoint. Audio input is discovery only.
- Sessions support only the current format (currently `4`). Reject other versions; do not add backward-compatibility readers or migrations when changing the format.

## Plugin and asset behavior

- Track sources are `vcv`, `pd`, and `deck`; direct VST instrument tracks are not supported. `track <n|master> fx` still accepts an effect plugin name or full path.
- VST3 name search checks `VST3_PATH` and `VST_PATH` directories, then the working directory, repository root, `~/.vst3`, `/usr/lib/vst3`, `/usr/local/lib/vst3`, and documented macOS paths. The former `vst3/` subdirectory is not searched automatically.
- `track <n> vcv` and `track <n> pd` load from `patches/` by default; `VCPI_PATCHES_DIR` overrides that directory. Loading does not auto-route MIDI channels.

## Dependency stack

From `requirements.txt`:

- `aalink`
- `python-rtmidi`
- `mido`
- `numpy`
- `prompt_toolkit`
- `rich`
- `psutil`

## Common commands

```bash
# First-time local setup
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python build_native.py

# Run server / client
./vcpid
./vcpi

# Direct Python equivalents
python -m vcpi serve
python -m vcpi cli
```

## Local verification

This project does not use continuous integration. Do not add CI workflows, hooks, or jobs on any platform, including for releases. Run checks locally; see [focused regression tests](docs/codemap.md#where-to-test-a-change).

## Raspberry Pi notes

- `rpi-build/` is a deployment subtree, not part of the normal desktop runtime loop.
- The Pi image flow is documented in `rpi-build/README.md`.
- `payload.service` starts `python -m vcpi serve` on boot.
- Local Pi credential and Wi-Fi files are meant to stay inside `rpi-build/` and are gitignored.

## Good first reads for a fresh session

1. This file
2. `README.md`
3. `docs/README.md`
4. The specific module you plan to change under `src/vcpi/`, `src/engine/`, or `rpi-build/`

## Recent findings / current priorities

This section is intentionally short and may go stale. Prefer the sections above for durable repo facts.

- The application uses an installed `vcpi` namespace; no root-level Python package or `sys.path` adjustment is needed.
- Existing regressions run with `.venv/bin/python -m unittest discover -s tests`.
- The native extension builds into `src/vcpi`; per-platform build caches live under `build/engine/`.
- Separate transient session state lives in `HANDOFF.md` if that file exists.
- No active implementation task was in progress when this note was written.
