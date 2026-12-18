"""Command help metadata, introspection, and rendering."""

from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL
from vcpi.models import SCREEN_MODES


# Purpose, usage lines, arguments/options, and behavior. The same topic keys
# drive help completion, so nested help cannot drift into an unrelated topic.
HELP_TOPICS = {
    "help": ("Browse command help", "help\nhelp <command> [subcommand...]",
             "command/subcommand: a topic name; Tab lists valid topics.",
             "No arguments lists commands. Examples: help set .out; help track deck; help midi generic."),
    "track": ("Manage instruments and effects",
              "track <1-16> <deck|loop|vcv|pd|clear> ...\ntrack <1-16|master> fx ...",
              "track: 1-based track number. --name <label>: optional display label for every source and effect.",
              "Quote paths and labels containing spaces. Use help track <type> for source-specific usage."),
    "track deck": ("Edit or control a deck playlist",
                   "track <1-16> deck <audio-file|directory> [--bpm-hint <bpm>] [--no-sync-filter] [--name <label>]\ntrack <1-16> deck reanalyze\ntrack <1-16> deck sort bpm\ntrack <1-16> deck seek <seconds>\ntrack <1-16> deck rewind\ntrack <1-16> deck phrase <next|previous>\ntrack <1-16> deck cue [set]\ntrack <1-16> deck phase reset\ntrack <1-16> deck loop",
                   "audio-file|directory: WAV, AIFF, MP3 or FLAC file, or directory. Paths can contain spaces; use straight quotes to preserve repeated spaces or shell characters. Replaces the whole playlist and resets song memory; directories are scanned recursively in path order, with a summary and confirmation before loading. Sync-ready filtering is on by default: initial load skips entries without reliable beat grids, and controls skip pending/unavailable entries without renumbering. --no-sync-filter: allow manual/unreliable audio; saved with the deck. --bpm-hint: expected median tempo, finite 60–200 BPM, applied to every loaded song; guides analysis without forcing an exact BPM. --name: optional display label. Options may appear in any order. seconds: absolute source time.",
                   "\nLoading a playlist starts one beat-grid pass for entries without valid cached results. Session restore uses cached grids only.\n"
                   "Replacement retains the mixer, routing and inserts. Use track <1-16> clear to remove the whole deck. Each song remembers position, play/pause, cue, manual speed, sync, phase_offset and grid choice across selection and session restore. Unvisited songs start paused at zero. Decks follow global tempo and phase by default; momentary nudge is not saved."),
    "track deck reanalyze": ("Discard cached beats and analyze the current song again",
                            "track <1-16> deck reanalyze",
                            "track: 1-based loaded deck track. No additional arguments.",
                            "Pauses at the current position, removes this song's disk cache and bypasses its in-memory result. Analysis runs asynchronously; inspect show <track> until ready. Remains paused and retains cue, manual speed, sync, phase_offset, grid choice, playlist and effects. A fresh analysis can still reject the song."),
    "track deck sort": ("Renumber playlist slots", "track <1-16> deck sort bpm",
                        "bpm: sort from slowest to fastest source grid tempo, including per-song corrections.",
                        "Wait for playlist analysis and any selection or seek to finish first."),
    "track deck sort bpm": ("Renumber playlist slots by grid BPM", "track <1-16> deck sort bpm",
                            "Wait for playlist analysis and any selection or seek to finish. Entries with equal BPM keep their order; unavailable entries stay in order at the end.",
                            "The current song, transport and song memory are unchanged. Save the session to keep the new order. Later analysis never renumbers slots automatically."),
    "track deck seek": ("Seek a deck", "track <1-16> deck seek <seconds>",
                        "seconds: absolute source position in seconds.",
                        "Retains play state. While playing, blends to the new position as soon as it is ready. Seeking to the end wraps to the beginning while playing. Use show <track> to inspect applied transport."),
    "track deck rewind": ("Rewind to the start of the current song", "track <1-16> deck rewind",
                          "No additional arguments.",
                          "Preserves play/pause and the cue point. Cancels any loop when the rewind takes effect."),
    "track deck phrase": ("Jump between estimated phrase starts", "track <1-16> deck phrase <next|previous>",
                          "Starts are estimated from rhythmic entries and groups of eight 4/4 bars.",
                          "Previous restarts the current phrase, or skips to the preceding phrase within its first second while playing. Preserves play/pause and cue. Exit any loop first. Does not wrap."),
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
    "track loop": ("Create a track for recorded loops", "track <1-16> loop [--name <label>]",
                   "Assign a stereo hardware input with set <track> .in and focus the track before recording.",
                   "Starts silent. Master Rec records four bars on the focused loop track, saves the WAV, then loops it from its first beat. "
                   "Loop tracks use the deck controls and retain mixer settings and effects between takes."),
    "rec": ("Record the focused loop track", "rec\nrec status",
            "Focus a loop track with an active input. Omit arguments to arm it for the next bar; use status to check the current or most recent take.",
            "Records four bars at the clock tempo when armed. Press again to queue one more take on the track focused at that press, without cutting the current one. "
            "Each take is saved separately in loops/. The BeatStep Pro master Rec button does the same when set to MMC."),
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
            "get master [fx_index] [name|listing_flag]\nget master .gain\n"
            "get <1-16> .in\nget <1-16> .delay\nget <1-16|master|cue> .out\n"
            "get <1-16|master|cue> .out_delay\nget cue [.enabled|.level|.mix|--all]",
            "name: exact parameter name. Numbered tracks expose .focus, .midi_in, .in and .out, including empty tracks. "
            "Loaded tracks also expose .gain, .low, .mid, .high, .mute, .solo and .delay. "
            "Use one name or one listing flag: --controls, --settings, --midi, --unused, --all.",
            "Loaded tracks show Source controls then Mixer. With --all, Mixer follows the four source groups. "
            "Empty tracks list only focus and routing. "
            "--controls lists only musical controls. Effect targets list plugin parameters only. "
            "Bare get master shows mixer gain, output and effect 1 controls if loaded. "
            "Use get master .gain to read just mixer gain. get cue lists the headphone controls. "
            ".in and .out show preferred endpoints and channels, even when disconnected; show audio shows active routes. "
            ".delay is a relative track offset in ms; .out_delay is calibration for the assigned output pair. "
            "Reads show units, ranges or choices where available. For decks, get reads seek position; "
            "use show <track> for playback and diagnostics or show <track> playlist for full paths."),
    "set": ("Set a source, effect or mixer parameter",
            "set <1-16> <name> <value>\nset <1-16> fx <fx_index> <name> <value>\n"
            "set master <fx_index> <name> <value>\nset master .gain <value>\n"
            "set <1-16> .in <endpoint> <left> <right>\nset <1-16> .in off\n"
            "set <1-16> .delay <-1000..1000>\n"
            "set <1-16|master|cue> .out <endpoint> <left> <right>\nset <1-16|master|cue> .out off\n"
            "set <1-16|master|cue> .out_delay <0..1000>\n"
            "set cue .enabled <on|off>\nset cue .level <0..1>\nset cue .mix <0..1>",
            "Loaded tracks: .gain is linear 0–1; .low, .mid and .high are EQ in dB (−24 to +6); "
            ".mute and .solo require on or off. .delay is a signed track offset in ms. "
            "Master has .gain and .out. .out_delay calibrates an assigned output pair in ms. "
            "For effects, fx_index is 1-based and required. "
            "Plugin values use native units; booleans accept true/false. Quote enum values containing spaces.",
            "Reports applied value. Mute and solo update controller LEDs. Use set <track> .focus on to select a track, "
            "or focus to read or change the global selection. There is no .focus off. "
            "Use help set .in for source plugin inputs and help set .out for hardware outputs. "
            "Use set <track> .midi_in to assign generic MIDI channels. Unused slots cannot be set. "
            "Deck seek sets position in source seconds while preserving play/pause; track <track> deck seek <seconds> "
            "is equivalent. Deck index reports request acceptance, not completed loading. Example: set 1 index 2."),
    "set .delay": ("Offset a loaded track relative to the other tracks",
                   "set <1-16> .delay <-1000..1000>\nget <1-16> .delay",
                   "Milliseconds after inserts, before the signal splits to master, cue and direct outputs.",
                   "A negative offset delays the other tracks instead of predicting future audio. "
                   "For example, with track 1 at -10 and all others at zero, track 1 plays immediately "
                   "and the others wait 10 ms. Does not move the deck grid or phase. Saved in the session."),
    "set .in": ("Assign or clear a stereo hardware input for a track",
                "set <1-16> .in <endpoint> <left> <right>\n"
                "set <1-16> .in off\nget <1-16> .in",
                "Use an exact selector from audio input and two distinct 1-based local channels. "
                "Quote names containing spaces. Example: set 1 .in \"USB Interface\" 3 4.",
                "A compatible VCV or Pd source receives live input; a loop track uses it only for recording. "
                "No dry signal goes to inserts, the mixer or any output. Other sources keep the assignment without using it. "
                "off clears only this input. Use show audio to inspect active routes."),
    "set .out": ("Assign or clear a stereo hardware output",
                 "set <1-16|master|cue> .out <endpoint> <left> <right>\n"
                 "set <1-16|master|cue> .out off\nget <1-16|master|cue> .out",
                 "Use an exact selector from audio output and two distinct 1-based local channels. "
                 "Quote names containing spaces. Pairs on one endpoint cannot overlap.",
                 "A track's direct output follows inserts but bypasses EQ, fader, mute and solo. "
                 "The track still feeds the internal master. off forgets the route and its .out_delay. "
                 'Example: set 1 .out "USB Interface" 3 4. Use show audio to inspect active routes.'),
    "set .out_delay": ("Calibrate one hardware output pair",
                       "set <1-16|master|cue> .out_delay <0..1000>\nget <1-16|master|cue> .out_delay",
                       "Milliseconds added after mixing the selected master, cue or direct output. "
                       "Use .out first. Example: set cue .out_delay 7.5.",
                       "Saved with the endpoint and ordered channels, even when disconnected. "
                       "Selecting another endpoint or pair resets calibration to zero. "
                       "For a relative offset across every output of a track, use .delay."),
    "set cue": ("Monitor the focused track on headphones",
                "set cue .out <endpoint> <left> <right>\nset cue .out off\nset cue .enabled <on|off>\n"
                "set cue .out_delay <0..1000>\nset cue .level <0..1>\nset cue .mix <0..1>\nget cue",
                "Open an output before adjusting preview. .level sets linear gain; start low. "
                ".mix blends focused track (0) and master (1), with an equal blend at 0.5.",
                "The focused signal follows inserts and EQ but precedes the fader. "
                ".enabled off silences preview without clearing its route. .out off closes and forgets the route."),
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
    "show": ("Inspect routing and controls",
             "show [all|midi|audio|1-16|master]\nshow midi [midimix|beatstep|xonek2]\n"
             "show <1-16> playlist\nshow <1-16|master> fx <fx_index>",
             "Bare show prints the system overview. Targeted views include cached metadata, diagnostics and inactive mappings where applicable.\n"
             "show midi groups general routing and timing, MIDI Mix, BeatStep Pro, and Xone:K2. Add a controller name to see just its group. "
             "The MIDI group in show <track> lists only routes and controls for that track.\n"
             "show <track> includes deck transport, source grid BPM, requested/active sync, errors, grid confidence and offsets, and the playlist sorted by BPM with source folders and playlist slot numbers. "
             "Use show <track> playlist for full song titles, IDs and paths. "
             "The applied entry is marked current; a different requested entry is marked separately. "
             "Playlist analysis displays pending analysis, analyzing or unavailable until a reliable BPM is known. "
             "BPMs describe source audio, not shared/global tempo.\nfx_index: explicit 1-based effect position.",
             "Only explicit show audio queries the audio owner for live diagnostics. Other views, including show all, use cached state. Related: get; status."),
    "show audio": ("Inspect audio routing and live diagnostics", "show audio",
                   "No arguments or options.",
                   "Shows track inputs, master, cue and direct outputs, callback and MIDI delivery counters, and lifetime peak high-water marks (not current levels)."),
    "audio": ("Discover audio endpoints", "audio input|output",
              "List endpoints and their device-local channel ranges without opening a stream.",
              "Use help set .in or help set .out for routing and show audio for active routes."),
    "audio input": ("Discover audio inputs", "audio input", "No arguments or options.",
                    "Refreshes input selectors, backends and local channel ranges without opening capture. "
                    "Use set <track> .in to assign a pair to a source plugin."),
    "audio output": ("Discover audio outputs", "audio output", "No arguments or options.",
                     "Refreshes endpoints with output channels and lists exact selectors, backends, and local channel ranges. Indistinguishable endpoints cannot be selected."),
    "midi": ("Discover MIDI endpoints and connect controller roles",
             "midi input|output\nmidi generic <name> | midi generic stop <name>\n"
             "midi beatstep <name|stop>\nmidi midimix|xonek2 input|leds <name|stop>",
             "Use an exact case-sensitive endpoint name in the role's direction. Quote spaces. Use quotes for a port literally named 'stop'.",
             "Controller input and LEDs connect independently. Assign generic MIDI channels with set <track> .midi_in; inspect routes with show midi."),
    "midi input": ("Discover MIDI inputs", "midi input", "No arguments or options.",
                   "Lists input endpoint names. Duplicate names are ambiguous and cannot be selected."),
    "midi output": ("Discover MIDI outputs", "midi output", "No arguments or options.",
                    "Lists output endpoint names for LED feedback. Duplicate names are ambiguous and cannot be selected."),
    "midi generic": ("Open or stop a generic MIDI input", "midi generic <name>\nmidi generic stop <name>",
                     "name: exact input port name, quoted if it contains spaces.",
                     "Open multiple inputs by name. All follow the shared set <track> .midi_in map."),
    "midi generic stop": ("Stop one generic MIDI input", "midi generic stop <name>",
                          "name: exact active input name shown by show midi.",
                          "Works even after the port disappears from hardware discovery."),
    "midi beatstep": ("Connect or stop the BeatStep Pro", "midi beatstep <name>\nmidi beatstep stop",
                      "name: exact MIDI input name.", "Stop releases held controls and disables automatic reconnection."),
    "midi midimix": ("Connect MIDI Mix controls and LEDs",
                     "midi midimix input|leds <name|stop>",
                     "input uses a MIDI input port; leds uses a MIDI output port.", "Stop either connection independently."),
    "midi midimix input": ("Connect or stop MIDI Mix controls", "midi midimix input <name|stop>",
                           "name: exact MIDI input name.", "Controls mixer strips by bank and the global master."),
    "midi midimix leds": ("Connect or stop MIDI Mix LED feedback", "midi midimix leds <name|stop>",
                          "name: exact MIDI output name.", "LED output is independent of the controls input."),
    "midi xonek2": ("Connect Xone:K2 controls and LEDs",
                    "midi xonek2 input|leds <name|stop>",
                    "input uses a MIDI input port; leds uses a MIDI output port.", "Stop either connection independently."),
    "midi xonek2 input": ("Connect or stop Xone:K2 controls", "midi xonek2 input <name|stop>",
                          "name: exact MIDI input name.", "Use MIDI channel 15 and All Controls latching, then select red."),
    "midi xonek2 leds": ("Connect or stop Xone:K2 LED feedback", "midi xonek2 leds <name|stop>",
                         "name: exact MIDI output name.", "LED output is independent of the controls input."),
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
             "midi_note: integer 0-127. --velocity: integer 0-127, default 100.\n--duration-ms: positive milliseconds within the system timer range, default 300.",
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
             "Relative names resolve under ~/.config/vcpi/sessions/. This is separate from the automatic session. Example: save \"Live Set\". Related: load."),
    "load": ("Restore a named session", "load <name>",
             "name: session name/path, optionally ending in .json; quote spaces.",
             "Relative names resolve under ~/.config/vcpi/sessions/. Restores saved audio state and updates the automatic session; named files change only on save. Related: save."),
    "status": ("Show overall host status", "status", "No arguments or options.",
               "Includes current session, audio and headphone cue, MIDI connections (including Xone:K2 input and output), Link state and dependency availability. Related: show; show audio."),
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
        ("Instruments & effects", ("track", "get", "set", "focus", "rec")),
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

