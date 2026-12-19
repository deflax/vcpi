# buhl

buhl hosts Cardinal/VCV and plugdata/Pure Data patches alongside audio decks
and [live loop tracks](docs/cli.md#loop-tracks), with VST3 effects, a native C++
audio engine, Python control plane, and Ableton
Link tempo sync for hardware-centric live setups (for example Arturia BeatStep
Pro + Akai MIDI Mix).

The repository, Python package, and native engine keep the `vcpi` name.
Start buhl with `./vcpid` and connect with `./vcpi`.

## Setup

Linux and macOS are supported. Install the native build prerequisites before
starting the daemon. The first build requires network access to download pinned
JUCE, pybind11, PortAudio and Queen Mary DSP sources, plus Git, `patch`,
CMake 3.22+, a C++17 compiler, and Python development headers.

On Debian/Ubuntu:

```bash
sudo apt install build-essential cmake pkg-config git patch python3-dev python3-venv \
  libasound2-dev
```

On macOS, install Python 3, Git, Apple's command-line tools, and CMake
(for example with Homebrew):

```bash
xcode-select --install
brew install python cmake git
```

For build issues, see [macOS SDK troubleshooting](docs/startup.md#macos-sdk-troubleshooting).

## Quick start

```bash
# Terminal 1: prepare the environment, build native audio, and start the daemon
./vcpid

# Terminal 2: connect the interactive client
./vcpi
```

Run both commands from the repo root. The launchers set up `.venv`, and
`./vcpid` builds the native engine before starting the daemon.

After [installing plugdata](docs/plugins.md#plugdatapure-data-helpers), run
these commands at the `buhl>` prompt to hear a bundled patch:

```text
track 1 pd sine
audio output
set master .out "Your output device" 1 2
note 1 60 --velocity 100 --duration-ms 500
```

Replace `Your output device` with the selector shown by `audio output`. Later
launches reopen the saved route. At the prompt, `help <command>` shows usage,
`quit` disconnects the client, and `shutdown` saves the session and stops the
daemon.

Press **F2** at `buhl>` for [full-screen Audio Setup](docs/startup.md#audio-setup).
Use `./vcpi --cli` if you want the prompt without setup panels.

## Documentation

- [Usage reference](docs/README.md): startup flags, CLI, plugins and patches,
  decks, audio diagnostics, MIDI controllers, timing, and sessions.
- [Dashboard examples](docs/dashboard.md): the performance screens for a web
  browser or USB display.
- [Codemap](docs/codemap.md): runtime boundaries, source entry points, deployment,
  and focused regression tests.
- [Development](docs/development.md): native build and cache.

## Raspberry Pi Builds

The [Raspberry Pi image guide](rpi-build/README.md) covers building a preconfigured
64-bit image that starts buhl at boot and runs without Internet access on the Pi.
Use [`vcpiadm`](rpi-build/README.md#updating) to update or roll back an installed Pi.

## License

buhl is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0),
including the native audio engine. See [LICENSE](LICENSE) for the full text.

The native engine uses JUCE 9.0.7 under AGPL-3.0, pybind11 under BSD-3-Clause,
PortAudio under its permissive license, and [Queen Mary DSP](https://github.com/c4dm/qm-dsp)
under GPL-2.0-or-later (pinned to `e34a3cc188332ed7c33cd9257ef164de5b587191`).
Queen Mary DSP's original notices and its bundled KissFFT license are retained in
the fetched sources; `aalink` retains its GPL-3.0 license. Separately installed
VST3 plugins retain their respective licenses. Both the AGPLv3 project license
and the GPLv3 text for dependencies are retained in [LICENSE](LICENSE).

If you modify vcpi and let users interact with it remotely over a network,
AGPLv3 requires offering those users the corresponding source for the version
you run, including your modifications. An upstream source link alone does not
cover unpublished local changes.
