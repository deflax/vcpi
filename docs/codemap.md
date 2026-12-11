# vcpi codemap

This map follows a source checkout. For setup and command syntax, start at the
[documentation index](README.md); for build-cache details, see [Development](development.md).

## Runtime at a glance

```mermaid
flowchart TD
    CLI[Interactive CLI] -->|Unix socket| Host[Daemon control process]
    MIDI[MIDI controllers and Ableton Link] --> Host
    Host -->|Control requests| Output[Audio-output process]
    Host -->|Cached state| Views[Dashboard and status views]
    Output -->|Track control requests| Track[One process per loaded track]
    Output -->|Request next block| Shared[Native shared-memory transport]
    Shared -->|Request and MIDI| Track
    Track -->|Rendered stereo block| Shared
    Shared -->|Previous block| Output
    Output -->|PortAudio| Devices[Master and cue outputs]
```

Control requests and state snapshots use IPC pipes between the audio processes;
PCM blocks do not. The native track render threads and PortAudio callback run
without calling into Python or acquiring the GIL. The callback requests the next
track block while consuming the previous one, adding one block of buffering.

## Startup, commands, and host state

| If you're changing… | Start here |
|---|---|
| Launch or startup flags | [`vcpid`](../vcpid) and [`vcpi`](../vcpi) share [`_bootstrap_venv.py`](../src/vcpi/_bootstrap_venv.py); only the daemon launcher builds native audio. [`main.py`](../src/vcpi/main.py) parses `serve`/`cli`, locks the daemon per user, and boots the host with explicit options overriding saved settings. Root [`main.py`](../main.py) and package [`__main__.py`](../src/vcpi/__main__.py) both delegate there. |
| Client, socket, or dispatch | [`client.py`](../src/vcpi/client.py) runs the prompt and receives line-oriented responses. [`server.py`](../src/vcpi/server.py) owns request framing, completion/inspection/benchmark requests, autosave, and queueing: per-client threads do I/O; commands execute on the daemon main thread. [`paths.py`](../src/vcpi/paths.py) defines socket and configuration locations. |
| A CLI command or completion | [`commands/cli.py`](../src/vcpi/commands/cli.py) dispatches `HostCLI` methods to the [domain handlers](../src/vcpi/commands/): `tracks`, `parameters`/`mixer`, `devices`, `sequencing`, `sessions`, and `inspection`. Check [`help.py`](../src/vcpi/commands/help.py) and [`completion.py`](../src/vcpi/commands/completion.py); execution and completion share [`assets.py`](../src/vcpi/commands/assets.py) for discovery. |
| Cross-subsystem behavior or shutdown | [`host.py`](../src/vcpi/host.py) wires `VcpiCore` to audio, routes, timing, MIDI, sequencing, and sessions, and orders teardown. [`models.py`](../src/vcpi/models.py) holds track data, shared `TrackFocus`, and dashboard page selection. [`audio_state.py`](../src/vcpi/audio_state.py) is the published track/plugin/parameter snapshot layer. |
| Hardware MIDI or controller gestures | [`midi.py`](../src/vcpi/midi.py) wraps hardware ports; [`midi_ports.py`](../src/vcpi/midi_ports.py) owns connections, discovery, and route changes. [`controllers/`](../src/vcpi/controllers/) handles generic input, Akai MIDI Mix, BeatStep Pro, Xone:K2, and held notes/nudges. Opening a port and assigning a MIDI channel to a track are separate operations. |
| Tempo, transport, or a sequencer bank | [`timeline.py`](../src/vcpi/timeline.py) is the shared musical clock for internal time, Link, and BeatStep; [`link.py`](../src/vcpi/link.py) adapts Ableton Link. [`sequencer.py`](../src/vcpi/sequencer.py) schedules banks on that timeline. `VcpiCore._run_deck_clock` sends tempo and phase samples to deck tracks. |
| Patch/plugin discovery or deck playlists | [`commands/assets.py`](../src/vcpi/commands/assets.py) resolves assets for the CLI, [`resources.py`](../src/vcpi/resources.py) locates bundled [`patches/`](../patches/), and [`deck_bank.py`](../src/vcpi/deck_bank.py) builds playlists and handles track IDs, song state, and selection. Tracks load `vcv`, `pd`, or `deck`; VST3 effects can go on a track or master. |

CLI tracks, MIDI channels, and effect slots are one-based; check where a
handler converts to internal indexes before moving or reusing its logic.

## Audio ownership and signal processing

| Boundary | Code to follow |
|---|---|
| Daemon to output process | [`audio/client.py`](../src/vcpi/audio/client.py): `RemoteAudioEngine` spawns the owner, sends requests and asynchronous inputs, and maintains cached state for readers. [`audio/owner.py`](../src/vcpi/audio/owner.py) dispatches work into [`audio/control.py`](../src/vcpi/audio/control.py)'s `AudioEngine`; [`audio/protocol.py`](../src/vcpi/audio/protocol.py) defines the process messages. |
| Output process to track process | [`audio/track_client.py`](../src/vcpi/audio/track_client.py): `TrackWorker` creates a transport and starts the child in [`audio/track_owner.py`](../src/vcpi/audio/track_owner.py). The child owns the native source, inserts, and runner. The owner stages a replacement before publishing it; replacing a track does not stop unrelated tracks. See [`track_protocol.py`](../src/vcpi/audio/track_protocol.py) for requests and [`state_transport.py`](../src/vcpi/state_transport.py) for native state framing. |
| Python to native plugins | [`audio/backend.py`](../src/vcpi/audio/backend.py) loads the native extension inside the audio owners; [`audio/plugin_host.py`](../src/vcpi/audio/plugin_host.py) wraps plugin loading, parameters, and state. [`bindings.cpp`](../src/engine/bindings.cpp) exports `_vcpi_native`; [`plugin.cpp`](../src/engine/plugin.cpp) hosts VST3s and [`pd_state.cpp`](../src/engine/pd_state.cpp) converts plugdata state off the render path. [`plugin_ownership.hpp`](../src/engine/plugin_ownership.hpp) guards native plugin access across control and render threads. |
| Per-track render | [`transport.hpp`](../src/engine/transport.hpp) and [`transport.cpp`](../src/engine/transport.cpp) define the shared block, MIDI, and telemetry handoff. [`track_runner.cpp`](../src/engine/track_runner.cpp): `TrackRunner` collects MIDI, renders the source then inserts, and publishes stereo audio. |
| Deck playback and preparation | [`deck.cpp`](../src/engine/deck.cpp) manages playback, looping, and sync. [`deck_worker.cpp`](../src/engine/deck_worker.cpp) runs decoding/read-ahead and analysis separately from the render thread, using [`beat_analysis.cpp`](../src/engine/beat_analysis.cpp) and [`analysis_cache.cpp`](../src/engine/analysis_cache.cpp). |
| Mix, device routes, and headphone cue | [`runtime.cpp`](../src/engine/runtime.cpp): `Engine::render` applies per-track EQ and fader/mute/solo, runs master FX, and writes the configured channels. Cue blends a focused post-EQ, pre-fader track tap with finished master audio; [`cue.cpp`](../src/engine/cue.cpp) handles buffering for a separate endpoint. [`audio/outputs.py`](../src/vcpi/audio/outputs.py) owns control-side routing and device recovery with [`routes.py`](../src/vcpi/audio/routes.py) and [`cue.py`](../src/vcpi/audio/cue.py). |

## Sessions and read-only views

- **Save:** [`sessions/persistence.py`](../src/vcpi/sessions/persistence.py) synchronizes engine state, calls [`snapshot.py`](../src/vcpi/sessions/snapshot.py), then durably replaces the JSON file. [`plugin_state.py`](../src/vcpi/sessions/plugin_state.py) handles opaque native state alongside ordinary controls.
- **Load:** [`sessions/plan.py`](../src/vcpi/sessions/plan.py) checks the schema before touching the live set. [`restore.py`](../src/vcpi/sessions/restore.py) applies tracks, FX, routing, sequencer banks, focus, and device connections in order. Only the current format is accepted; `snapshot.SESSION_VERSION` defines it. `VcpiCore` blocks automatic checkpoints after an unsuccessful restore so the saved set is not overwritten.
- **Terminal and diagnostics:** [`commands/inspection.py`](../src/vcpi/commands/inspection.py) dispatches inspection commands. [`signal_flow.py`](../src/vcpi/presentation/signal_flow.py), [`health.py`](../src/vcpi/presentation/health.py), and [`status.py`](../src/vcpi/presentation/status.py) project published state; [`flow_display.py`](../src/vcpi/presentation/flow_display.py) and [`client_display.py`](../src/vcpi/presentation/client_display.py) format it for the client. [`benchmark.py`](../src/vcpi/benchmark.py) samples CPU and native timing from a separate client.
- **Dashboard:** [`screen_state.py`](../src/vcpi/presentation/screen_state.py)'s `ScreenSampler` projects cached host state, including the [session](../src/vcpi/presentation/screen_session.py) and [signal-check](../src/vcpi/presentation/screen_signal_check.py) pages. [`screen_dashboard.py`](../src/vcpi/presentation/screen_dashboard.py) shares layout across Pillow and [SVG](../src/vcpi/presentation/screen_svg.py). [`screen_web.py`](../src/vcpi/presentation/screen_web.py) serves read-only rendered frames; [`turing_smart_screen.py`](../src/vcpi/presentation/turing_smart_screen.py) drives the USB display and boot splash. See [Dashboard examples](dashboard.md) for the surfaces themselves.

## Build and deployment

| Area | Entry points |
|---|---|
| Python packaging | [`pyproject.toml`](../pyproject.toml) discovers the installed package under `src/`; [`requirements.txt`](../requirements.txt) supplies dependencies. |
| Native build | [`build_native.py`](../build_native.py) configures and builds for the current Python and platform. [`src/engine/CMakeLists.txt`](../src/engine/CMakeLists.txt) pins pybind11, JUCE, PortAudio, and Queen Mary DSP and emits `_vcpi_native` into `src/vcpi/`. Neither `build/` nor `.venv/` is source. |
| Raspberry Pi image | [`prepare-image.sh`](../rpi-build/prepare-image.sh) prepares the ARM64 Raspberry Pi OS image and calls [`provision-target.sh`](../rpi-build/internal/provision-target.sh) in the target root to install dependencies/plugins and build the engine. [`payload.service`](../rpi-build/services/payload.service) starts the prebuilt daemon at boot, without compiling or requiring Internet access. |
| Installed Pi updates | [`vcpiadm`](../vcpiadm) deploys a revision or rolls back, restarts the service, and probes the daemon for readiness. See the [Pi guide](../rpi-build/README.md) for the operational sequence. |
| CI | [Smoke workflow](../.github/workflows/smoke.yml) builds and exercises Linux/macOS desktop paths; release and manual runs also build and smoke-check an ARM64 Pi image. |

## Where to test a change

[`tests/`](../tests/) uses `unittest`. After the [local setup](startup.md#manual-setup), run a focused file by module name, for example:

```bash
PYTHONPATH=tests .venv/bin/python -m unittest test_server_socket test_completion_protocol
```

| If you touch… | Focused regression entry points |
|---|---|
| Startup, socket, CLI | [`test_startup.py`](../tests/test_startup.py), [`test_launcher_bootstrap.py`](../tests/test_launcher_bootstrap.py), [`test_server_socket.py`](../tests/test_server_socket.py), [`test_cli_commands.py`](../tests/test_cli_commands.py), [`test_completion_protocol.py`](../tests/test_completion_protocol.py) |
| Processes, mixer, cue | [`test_audio_process.py`](../tests/test_audio_process.py), [`test_track_process.py`](../tests/test_track_process.py), [`test_audio_ipc.py`](../tests/test_audio_ipc.py), [`test_native_output_routing.py`](../tests/test_native_output_routing.py), [`test_headphone_cue.py`](../tests/test_headphone_cue.py), [`test_shutdown.py`](../tests/test_shutdown.py) |
| Plugins, decks, session state | [`test_plugin_discovery.py`](../tests/test_plugin_discovery.py), [`test_native_parameters.py`](../tests/test_native_parameters.py), [`test_deck_native.py`](../tests/test_deck_native.py), [`test_deck_sync.py`](../tests/test_deck_sync.py), [`test_deck_cache.py`](../tests/test_deck_cache.py), [`test_session_tracks.py`](../tests/test_session_tracks.py), [`test_deck_session.py`](../tests/test_deck_session.py) |
| Clock, sequencing, controllers | [`test_timeline.py`](../tests/test_timeline.py), [`test_sequencer.py`](../tests/test_sequencer.py), [`test_midi_identity.py`](../tests/test_midi_identity.py), [`test_beatstep_pro.py`](../tests/test_beatstep_pro.py), [`test_xone_k2.py`](../tests/test_xone_k2.py) |
| Diagnostics and dashboard | [`test_flow.py`](../tests/test_flow.py), [`test_benchmark.py`](../tests/test_benchmark.py), [`test_screen_dashboard.py`](../tests/test_screen_dashboard.py), [`test_screen_svg.py`](../tests/test_screen_svg.py), [`test_screen_web.py`](../tests/test_screen_web.py) |
| Build and deployment | [`test_build_cache.py`](../tests/test_build_cache.py), [`test_pi_image_cache.py`](../tests/test_pi_image_cache.py), [`test_pi_updater.py`](../tests/test_pi_updater.py) |
