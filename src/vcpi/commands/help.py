"""Command help metadata, introspection, and rendering."""

from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL
from vcpi.models import SCREEN_MODES


# Purpose, usage lines, arguments/options, and behavior. The same topic keys
# drive help completion, so nested help cannot drift into an unrelated topic.
HELP_TOPICS = {
    "help": ("Browse command help", "help\nhelp <command> [subcommand...]",
             "command/subcommand: a topic name; Tab lists valid topics.",
             "No arguments lists commands. Examples: help audio start; help track deck; help midi input generic."),
    "track": ("Manage instruments and effects",
              "track <1-16> <deck|vcv|pd|clear> ...\ntrack <1-16|master> fx ...",
              "track: 1-based track number. --name <label>: optional display label for every source and effect.",
              "Quote paths and labels containing spaces. Use help track <type> for source-specific usage."),
    "track deck": ("Edit or control a deck playlist",
                   "track <1-16> deck <audio-file|directory> [--bpm-hint <bpm>] [--no-sync-filter] [--name <label>]\ntrack <1-16> deck reanalyze\ntrack <1-16> deck sort bpm\ntrack <1-16> deck seek <seconds>\ntrack <1-16> deck cue [set]\ntrack <1-16> deck phase reset\ntrack <1-16> deck loop",
                   "audio-file|directory: WAV, AIFF, MP3 or FLAC file, or directory. Paths can contain spaces; use straight quotes to preserve repeated spaces or shell characters. Replaces the whole playlist and resets song memory; directories use filename order without scanning subdirectories. Sync-ready filtering is on by default: initial load skips entries without reliable beat grids, and controls skip pending/unavailable entries without renumbering. --no-sync-filter: allow manual/unreliable audio; saved with the deck. --bpm-hint: expected median tempo, finite 60–200 BPM, applied to every loaded song; guides analysis without forcing an exact BPM. --name: optional display label. Options may appear in any order. seconds: absolute source time.",
                   "Replacement retains the mixer, routing and inserts. Use track <1-16> clear to remove the whole deck. Each song remembers position, play/pause, cue, pitch, sync and phase_offset across selection and session restore. Unvisited songs start paused at zero. Detected beats follow global tempo and phase by default; momentary nudge is not saved."),
    "track deck reanalyze": ("Discard cached beats and analyze the current song again",
                            "track <1-16> deck reanalyze",
                            "track: 1-based loaded deck track. No additional arguments.",
                            "Pauses at the current position, removes this song's disk cache and bypasses its in-memory result. Analysis runs asynchronously; inspect show <track> until ready. Remains paused and retains cue, pitch, nudge, sync, phase_offset, playlist and effects. A fresh analysis can still reject the song."),
    "track deck sort": ("Renumber playlist slots", "track <1-16> deck sort bpm",
                        "bpm: sort from slowest to fastest detected source tempo.",
                        "Wait for playlist analysis and any selection or seek to finish first."),
    "track deck sort bpm": ("Renumber playlist slots by detected BPM", "track <1-16> deck sort bpm",
                            "Wait for playlist analysis and any selection or seek to finish. Entries with equal BPM keep their order; unavailable entries stay in order at the end.",
                            "The current song, transport and song memory are unchanged. Save the session to keep the new order. Later analysis never renumbers slots automatically."),
    "track deck seek": ("Seek a deck", "track <1-16> deck seek <seconds>",
                        "seconds: absolute source position in seconds.",
                        "Retains play state. While playing, blends to the new position as soon as it is ready. Seeking to the end wraps to the beginning while playing. Use show <track> to inspect applied transport."),
    "track deck cue": ("Recall or store a deck cue", "track <1-16> deck cue\ntrack <1-16> deck cue set",
                       "set: store current source position; omitted: recall cue.",
                       "Recalling a cue pauses playback. Transport requests are asynchronous."),
    "track deck cue set": ("Store a deck cue", "track <1-16> deck cue set",
                           "track: 1-based loaded deck track.",
                           "Stores the current position. Related: help track deck cue."),
    "track deck phase": ("Correct a synced deck's phase",
                         "track <1-16> deck phase reset",
                         "phase_offset: -0.5..+0.5 beats; positive advances the deck, negative delays it.",
                         "Use get 1 phase_offset or set with set 1 phase_offset <beats>. Direct changes snap on the next beat with a short crossfade while synced and playing. Synced nudge still moves the offset gradually."),
    "track deck phase reset": ("Reset a deck's phase correction",
                               "track <1-16> deck phase reset",
                               "track: 1-based loaded deck track. No additional arguments.",
                               "Sets phase_offset to zero without pausing or changing BPM. A playing, synced deck normally snaps back to its detected grid on the next beat with a short crossfade."),
    "track deck loop": ("Control a downbeat-aligned deck loop",
                        "get <1-16> loop\nset <1-16> loop <true|false>\ntrack <1-16> deck loop\n"
                        f"set <1-16> loop_bars <{'|'.join(DECK_LOOP_BARS_BY_LABEL)}>",
                        "Requires a playing deck, a reliable source beat grid, and a shared clock. The default is 16 bars.",
                        "True arms a fresh loop for the next shared downbeat. False cancels arming or queues an exit at the current loop end. Re-arming before that end plays straight through until the new loop starts. Changing loop_bars during an active loop keeps its start. The deck command toggles the loop request. See show <track> for the actual loop state."),
    "track vcv": ("Load a VCV patch", "track <1-16> vcv <patch[.vcv]> [--name <label>]",
                  "patch: patch name/path under the patches directory; quote spaces.\n--name: optional display label, otherwise the patch name.",
                  "Loads the patch using Cardinal. Related: set .midi_in; get; set."),
    "track pd": ("Load a Pure Data patch", "track <1-16> pd <patch[.pd]> [--name <label>]",
                 "patch: patch name/path. --name: optional display label, otherwise the patch name.",
                 "Uses plugdata. Unquoted multiword patch names are supported; quote display labels. Related: set .midi_in; get; set."),
    "track fx": ("Load or remove effects",
                 "track <1-16|master> fx <path|plugin name> [--name <label>]\ntrack <1-16|master> fx clear <fx_index>",
                 "target: track 1-16 or master. fx_index: 1-based chain position.\n--name: optional display label, otherwise plugin name.",
                 "Unquoted multiword VST names are supported. Effects run in chain order. Related: get; set; show."),
    "track fx clear": ("Remove an effect", "track <1-16|master> fx clear <fx_index>",
                       "fx_index: 1-based position in the target effect chain.",
                       "Removes only the selected effect. Related: show <target> fx <index>."),
    "track clear": ("Clear a track", "track <1-16> clear",
                    "track: 1-based track number.",
                    "Removes the instrument and its track state. Master supports only fx."),
    "get": ("Read source, effect and mixer parameters",
            "get <1-16> [name|listing_flag]\nget <1-16> fx <fx_index> [name|listing_flag]\n"
            "get master [fx_index] [name|listing_flag]\nget master .gain",
            "name: exact parameter name. Numbered tracks expose .focus and .midi_in, including empty tracks. "
            "Loaded tracks also expose .gain, .low, .mid, .high, .mute and .solo. "
            "Use one name or one listing flag: --controls, --settings, --midi, --unused, --all.",
            "Track listings show Source controls and Mixer (including .focus and .midi_in). With --all, Mixer follows the four source groups; "
            "--controls lists only musical controls. Effect targets list plugin parameters only; "
            "master defaults to effect 1, but master .gain reads mixer gain even without effects. "
            "Reads show units, ranges or choices where available. For decks, get reads seek position; "
            "use show <track> for playback and diagnostics or show <track> playlist for full paths."),
    "set": ("Set a source, effect or mixer parameter",
            "set <1-16> <name> <value>\nset <1-16> fx <fx_index> <name> <value>\n"
            "set master <fx_index> <name> <value>\nset master .gain <value>",
            "Loaded tracks: .gain is linear 0–1; .low, .mid and .high are EQ in dB (−24 to +6); "
            ".mute and .solo require on or off. Master has only .gain. For effects, fx_index is 1-based and required. "
            "Plugin values use native units; booleans accept true/false. Quote enum values containing spaces.",
            "Reports applied value. Mute and solo update controller LEDs. Use set <track> .focus on to select a track, "
            "or focus to read or change the global selection. There is no .focus off. "
            "Use set <track> .midi_in to assign generic MIDI channels. Unused slots cannot be set. "
            "Deck seek sets position in source seconds while preserving play/pause; track <track> deck seek <seconds> "
            "is equivalent. Deck index reports request acceptance, not completed loading. Example: set 1 index 2."),
    "set .midi_in": ("Assign generic MIDI input channels to a track",
                     "set <track> .midi_in <channels|off>\nget <track> .midi_in",
                     "channels: one channel or comma-separated channels 1-16; off clears the assignment.",
                     "Replaces the track's assignment even if it is empty. All generic ports share the map. "
                     "A channel already assigned to another track must be cleared there first. "
                     "Does not open ports or change controller mappings. Example: set 4 .midi_in 1,10."),
    "focus": ("Read or select the shared focused track", "focus [1-16]",
              "Omit the track number to read the current selection. Empty tracks are selectable.",
              "Focus is shared with MIDI controllers and saved with sessions. Changing focus does not change routing, "
              "playback or transport. Use get <track> .focus to check a particular track."),
    "screen": ("Show or select the dashboard page or mode", f"screen [{'|'.join(SCREEN_MODES)}]",
               "Omit the argument to show the current page and mode. Auto rotates every 10 seconds.",
               "Follow is the startup default and switches pages as you use clock, audio, mixer, and deck controls. "
               "Select a page or use the BeatStep Pro page pads to pin a page again. "
               "The USB screen and the web display on port 8420 share the selection."),
    "show": ("Inspect cached routing and controls",
             "show [all|midi|audio|1-16|master]\nshow midi [midimix|beatstep|xonek2]\n"
             "show <1-16> playlist\nshow <1-16|master> fx <fx_index>",
             "Bare show prints the system overview. Targeted views include cached metadata, diagnostics and inactive mappings where applicable.\n"
             "show midi groups general routing and timing, MIDI Mix, BeatStep Pro, and Xone:K2. Add a controller name to see just its group. "
             "The MIDI group in show <track> lists only routes and controls for that track.\n"
             "show <track> includes deck transport, detected BPM, requested/active sync, errors, grid confidence and offsets, and the playlist sorted by BPM with source folders and playlist slot numbers. "
             "Use show <track> playlist for full song titles, IDs and paths. "
             "The applied entry is marked current; a different requested entry is marked separately. "
             "Playlist analysis displays pending analysis, analyzing or unavailable until a reliable BPM is known. "
             "BPMs describe source audio, not shared/global tempo.\nfx_index: explicit 1-based effect position.",
             "Uses cached state without waiting for the worker; never queries live plugins or verifies hardware templates. Unreliable deck beat grids remain unsynced. Related: get (deck control values); status."),
    "audio": ("Manage audio output",
              "audio start [device]\naudio stop\naudio devices\naudio diagnose\naudio cue [devices | start <device> | stop | on | off | level <0..1> | mix <0..1>]",
              "device: zero-based hardware index or quoted full output name; omitted uses preferred/default device.",
              "Loading a source does not start audio. Use help audio <subcommand> for details."),
    "audio start": ("Start audio output", "audio start [device]",
                    "device: zero-based hardware index or full name (quote spaces).\nDefault: preferred device, otherwise system default.",
                    'Opens output and reports the actual device/backend. Example: audio start "USB Audio". Related: audio devices; audio stop.'),
    "audio stop": ("Stop audio output", "audio stop", "No arguments or options.",
                   "Stops rendering without clearing loaded tracks. Related: audio start."),
    "audio devices": ("List audio devices", "audio devices", "No arguments or options.",
                      "Shows zero-based indexes, full names, channels, backend and selected device. Related: audio start."),
    "audio diagnose": ("Inspect audio and MIDI diagnostics", "audio diagnose", "No arguments or options.",
                       "Reports headphone cue state, delivery counters and lifetime peak high-water marks, not current levels. Related: status; audio cue."),
    "audio cue": ("Monitor the focused track on headphones",
                  "audio cue\naudio cue devices\naudio cue start <device>\naudio cue on|off\naudio cue level <0..1>\naudio cue mix <0..1>\naudio cue stop",
                  "Start master audio first. Select a different stereo device by index or quoted full name.",
                  "Preview is post-inserts/EQ, pre-fader. The saved headphone device and arm state are restored after master audio starts. "
                  "Bare audio cue shows status."),
    "audio cue devices": ("Refresh the headphone device list", "audio cue devices", "No arguments or options.",
                          "Probes current outputs without interrupting the master. Use after connecting or replugging the K2."),
    "audio cue start": ("Open a separate headphone output", "audio cue start <device>",
                        "device: explicit zero-based index or quoted full name, not the master output.",
                        "Starts preview with the current cue level and mix (initially 0.1 and focused cue only). Use the K2's USB audio device for headphones on channels 1–2."),
    "audio cue stop": ("Close headphone output", "audio cue stop", "No arguments or options.",
                       "Closes and forgets the headphone device without stopping the master. Keeps the cue level and mix."),
    "audio cue on": ("Arm headphone preview", "audio cue on", "No arguments or options.",
                     "Follows shared track focus until disarmed or closed."),
    "audio cue off": ("Disarm headphone preview", "audio cue off", "No arguments or options.",
                      "Silences the cue without closing its device or changing master routing."),
    "audio cue level": ("Set headphone preview level", "audio cue level <0..1>",
                        "level: linear gain from 0 to 1.", "Only changes the open headphone output. Start low."),
    "audio cue mix": ("Blend focused preview with the master in headphones", "audio cue mix <0..1>",
                      "0: focused track only. 0.5: equal blend. 1: master output only.",
                      "The blend is audible only when preview is armed. It does not change the master."),
    "midi": ("Manage MIDI ports and controller connections",
             "midi ports input|output\nmidi input generic|beatstep|midimix|xonek2 ...\nmidi output midimix|xonek2 ...",
             "Ports use a zero-based hardware index or quoted name. See the input and output topics for each template.",
             "Assign generic input channels with set <track> .midi_in. Inspect routes and controller mappings with show midi."),
    "midi ports": ("List MIDI hardware ports", "midi ports input\nmidi ports output",
                   "direction: input or output.", "Hardware port indexes start at zero, unlike active-input numbers. Related: midi input."),
    "midi ports input": ("List MIDI input ports", "midi ports input", "No additional arguments or options.",
                         "Lists zero-based hardware input indexes and names. Related: midi input."),
    "midi ports output": ("List MIDI output ports", "midi ports output", "No additional arguments or options.",
                          "Lists zero-based hardware output indexes and names. Related: midi output."),
    "midi input": ("Open or close MIDI inputs",
                   "midi input generic|beatstep|midimix|xonek2 ...",
                   "Choose a template: generic, beatstep, midimix or xonek2. Tab completes valid choices.",
                   "Generic inputs follow track .midi_in assignments. Dedicated controllers use their own mappings."),
    "midi input generic": ("Open or close a generic MIDI input",
                           "midi input generic <port>\nmidi input generic close <active-number>",
                           "port: zero-based input index or quoted name. active-number: 1-based position in show midi.",
                           'Example: midi input generic "USB Keyboard". Use set <track> .midi_in to assign channels.'),
    "midi input generic close": ("Close a generic MIDI input",
                                 "midi input generic close <active-number>",
                                 "active-number: 1-based position among currently open generic inputs, shown by show midi.",
                                 "Not a hardware port index. Remaining active inputs are renumbered."),
    "midi input midimix": ("Open or close MIDI Mix controls",
                           "midi input midimix <port>\nmidi input midimix close",
                           "port: zero-based input index or quoted name.",
                           "Controls strips for tracks 1-8 or 9-16 by bank and the global master. LED output is independent."),
    "midi input beatstep": ("Open or close BeatStep Pro",
                            "midi input beatstep [port]\nmidi input beatstep close",
                            "port: zero-based input index or quoted name; omit it to discover one matching controller.",
                            "Uses dedicated mappings for notes and controls and receives clock and transport. "
                            "Do not also open the port as generic input. Close releases held controls and disables reconnection."),
    "midi input xonek2": ("Open or close Xone:K2 controls",
                           "midi input xonek2 [port]\nmidi input xonek2 close",
                           "port: zero-based input index or quoted name; omit for one matching K2 port.",
                           "Set the controller to MIDI channel 15 and All Controls latching, then select red."),
    "midi output": ("Manage controller MIDI outputs", "midi output midimix|xonek2 ...",
                    "Choose midimix or xonek2. These outputs send LED feedback, not track MIDI."),
    "midi output midimix": ("Open or close MIDI Mix LED feedback",
                            "midi output midimix <port>\nmidi output midimix close",
                            "port: zero-based output index or quoted name. Use midi ports output to find it.",
                            "The LED output can be opened or closed independently of the controls input."),
    "midi output xonek2": ("Open or close Xone:K2 LED feedback",
                            "midi output xonek2 [port]\nmidi output xonek2 close",
                            "port: zero-based output index or quoted name; omit for one matching K2 port.",
                            "The LED output can be opened or closed independently of the controls input."),
    "clock": ("Inspect or control shared timing",
              "clock\nclock <bpm>\nclock source auto|internal|link|beatstep\nclock start|stop|continue|align",
              "bpm: positive finite beats per minute. Example: clock 128.\n"
              "No arguments: show BPM, selected/active source, sync status, and sequencer state and position.",
              "An external timing source may override the new tempo. "
              "Transport actions control built-in sequences, not deck play/pause. Four beats per bar. "
              "Tempo and source are saved; live transport state and position are not restored."),
    "clock source": ("Select timing authority", "clock source auto|internal|link|beatstep",
                     "auto: BeatStep Pro clock, then Link peers, then internal timing.",
                     "Connecting USB alone does not reset transport. Missing external clock holds over internally."),
    "clock start": ("Start the sequencer transport from beat one", "clock start",
                    "No additional arguments.", "Resets the shared position to beat one and runs built-in sequences."),
    "clock stop": ("Stop the sequencer transport", "clock stop",
                   "No additional arguments.", "Freezes sequence position and releases held notes. Decks keep playing."),
    "clock continue": ("Resume the sequencer transport", "clock continue",
                       "No additional arguments.", "Resumes built-in sequences from the stopped position."),
    "clock align": ("Set the current instant as beat one", "clock align",
                    "No additional arguments.", "Confirms the downbeat without changing whether the transport is running."),
    "note": ("Send a timed MIDI test note", "note <1-16> <midi_note> [--velocity <value>] [--duration-ms <value>]",
             "midi_note: integer 0-127. --velocity: integer 0-127, default 100.\n--duration-ms: positive finite milliseconds, default 300.",
             "Options may appear in either order, once each. Example: note 1 60 --duration-ms 500 --velocity 90."),
    "seq": ("Edit and route sequence banks",
            "seq\nseq <bank> [notes...]\nseq link <bank> <track>\nseq cut <track>\nseq clear <bank>",
            "bank: 1-16. track: 1-16. notes: note names with optional accidentals/octaves.",
            "Omitted notes reads a bank; no arguments lists banks. Notes are evenly spaced over a bar. Examples: seq 1 d c b a; seq 3 C#5 Bb4."),
    "seq link": ("Attach a sequence bank to a track", "seq link <bank> <track>",
                 "bank: 1-16. track: 1-16.", "Queues the pattern's first step for the next shared bar; follows global transport. Related: seq; clock."),
    "seq cut": ("Detach sequences from a track", "seq cut <track>", "track: 1-16.",
                "Retains sequence bank contents. Related: seq link."),
    "seq clear": ("Clear a sequence bank", "seq clear <bank>", "bank: 1-16.",
                  "Removes the bank's notes and routing. Related: seq."),
    "ableton": ("Control Ableton Link", "ableton link [bpm]\nableton cut",
                "bpm: positive finite beats per minute; omitted preserves current tempo.",
                "Link synchronizes tempo and phase with peers. Related: clock; seq."),
    "ableton link": ("Enable Ableton Link", "ableton link [bpm]",
                     "bpm: positive finite beats per minute; omitted preserves current tempo.",
                     "Reports actual enabled tempo. Example: ableton link 128. Related: ableton cut."),
    "ableton cut": ("Disable Ableton Link", "ableton cut", "No additional arguments or options.",
                    "Disconnects Link; local tempo remains available. Related: clock."),
    "save": ("Save a named session", "save [name]",
             "name: session name/path, optionally ending in .json; quote spaces.\nDefault: previously loaded named session.",
             "Relative names resolve under ~/.config/vcpi/sessions/. The automatic session is written on shutdown. Example: save \"Live Set\". Related: load."),
    "load": ("Restore a named session", "load <name>",
             "name: session name/path, optionally ending in .json; quote spaces.",
             "Relative names resolve under ~/.config/vcpi/sessions/. Restores saved audio state and updates the automatic session; named files change only on save. Related: save."),
    "status": ("Show overall host status", "status", "No arguments or options.",
               "Includes current session, audio and headphone cue, MIDI connections (including Xone:K2 input and output), Link state and dependency availability. Related: show; audio diagnose."),
    "ps": ("Inspect processes and threads", "ps [--all] [--cpu|--mem]",
           "--all: include idle generic threads. --cpu: descending CPU. --mem: descending process RSS.\nDefault: process order; hidden idle generic threads.",
           "Samples about 200 ms. CPU 100% is one core; memory is MiB. Includes daemon descendants, not CLI client. Sort flags are mutually exclusive."),
    "debug": ("Read or set debug logging", "debug [on|off]",
              "mode: omitted reads logging state; on enables DEBUG; off restores INFO.",
              "Applies to daemon and live/new workers until exit. Native output is hidden unless enabled. Startup: LOG_LEVEL=DEBUG ./vcpid."),
    "quit": ("Exit the current CLI session", "quit", "No arguments or options.",
             "A socket client disconnects without stopping the daemon. Standalone CLI shuts down its host. Alias: exit. Related: shutdown."),
    "exit": ("Exit the current CLI session", "exit", "No arguments or options.",
             "Alias for quit. Socket clients leave the daemon running. Related: shutdown."),
    "shutdown": ("Shut down the host and server", "shutdown", "No arguments or options.",
                 "Stops the daemon, which may be restarted by its service manager. Unlike quit, affects every client."),
}


def command_entries(cli) -> list[tuple[str, str]]:
    """Return sorted (command, summary) rows for help output."""
    entries: list[tuple[str, str]] = []

    for attr in dir(cli.__class__):
        if not attr.startswith("do_"):
            continue

        command = attr[3:]
        if not command or command == "EOF" or command.startswith("_"):
            continue

        handler = getattr(cli, attr, None)
        if not callable(handler):
            continue

        if command == "exit":
            summary = "Alias for quit"
        else:
            summary = HELP_TOPICS[command][0]
            if command == "quit":
                summary += " (alias: exit)"

        entries.append((command, summary))

    entries.sort(key=lambda item: item[0])
    return entries


def show_help(ctx, arg, entries):
    """Show help: help [command]"""
    tokens = ctx.tokens(arg, "help [command [subcommand...]]")
    if tokens is None:
        return
    topic = " ".join(tokens)
    if topic:
        entry = HELP_TOPICS.get(topic)
        if entry is None:
            ctx.emit(f"No help for '{topic}'")
            return
        purpose, usage, arguments, behavior = entry
        ctx.emit(purpose + ".")
        for heading, text in (("Usage", usage), ("Arguments / Options", arguments),
                              ("Behavior", behavior)):
            ctx.emit(f"\n{heading}:")
            for line in text.splitlines():
                ctx.emit(f"  {line}")
        children = sorted(key for key in HELP_TOPICS
                          if key.startswith(topic + " ") and key.count(" ") == topic.count(" ") + 1)
        if children:
            ctx.emit("\nRelated help: " + "; ".join("help " + key for key in children))
        return

    entries = [
        (name, summary) for name, summary in entries
        if name != "exit"
    ]
    if not entries:
        ctx.emit("No commands available.")
        return

    width = max(len(name) for name, _ in entries)
    ctx.emit("Available commands:")
    groups = (
        ("Save & load sessions", ("save", "load")),
        ("Status, signal & logging", ("status", "ps", "debug")),
        ("Help, exit & shutdown", ("help", "quit", "shutdown")),
        None,
        ("Overview", ("show", "screen")),
        ("Instruments & effects", ("track", "get", "set", "focus")),
        ("Audio devices & output", ("audio",)),
        ("MIDI ports & routing", ("midi", "note")),
        ("Sequencing, tempo & Link", ("clock", "ableton", "seq")),
    )
    remaining = dict(entries)
    for group in groups:
        if group is None:
            ctx.emit("\n" + "-" * 60)
            continue
        title, commands = group
        rows = [(name, remaining[name]) for name in commands if name in remaining]
        if not rows:
            continue
        ctx.emit(f"\n{title}:")
        for name, summary in rows:
            ctx.emit(f"  {name:<{width}}  {summary}")
            remaining.pop(name)
    if remaining:
        ctx.emit("\nOther commands:")
        for name, summary in remaining.items():
            ctx.emit(f"  {name:<{width}}  {summary}")
    ctx.emit()
    ctx.emit("Tip: use 'help <command>' for detailed usage.")

