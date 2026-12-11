# vcpi Documentation

For installation and your first session, start with the [project README](../README.md).
Use these guides for startup options, interactive commands, and development.

- [Startup and configuration](startup.md): launchers, startup flags, socket paths, history, and logging.
- [Dashboard examples](dashboard.md): all seven pages and the commands that open them.
- [Interactive CLI](cli.md): conventions, help, completion, track focus, mixer, visualization, status, and shutdown.
- [Plugins and patches](plugins.md): VST3 discovery, Cardinal and plugdata setup, and plugin commands.
- [Decks](decks.md): playback, playlists, beat analysis, sync, and MIDI bindings.
- [Audio](audio.md): device commands, diagnostics, benchmarking, and realtime scheduling.
- [MIDI and timing](midi-and-timing.md): port routing, controllers, sequencing, Ableton Link, and transport.
- [Sessions](sessions.md): save/load commands, persisted state, and restoration.
- [Raspberry Pi deployment](../rpi-build/README.md): image setup and service configuration.
- [Codemap](codemap.md): where the code lives, how it fits together, and which tests to start with.
- [Development](development.md): native build and cache.

Source of truth:

- [`src/vcpi/main.py`](../src/vcpi/main.py)
- [`src/vcpi/commands/cli.py`](../src/vcpi/commands/cli.py) and the command-domain handlers beside it
- [`src/vcpi/commands/help.py`](../src/vcpi/commands/help.py) (help topics)
- [`src/vcpi/commands/completion.py`](../src/vcpi/commands/completion.py) (shared interactive/socket completion)
