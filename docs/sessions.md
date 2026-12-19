# Session Commands

[Documentation index](README.md)

| Command | Description |
|---|---|
| `save [name]` | Save a named session, or overwrite the active loaded session when name is omitted |
| `load <name>` | Load a named session and make it active |

Relative names resolve to `~/.config/vcpi/sessions/<name>.json` for the daemon
user, regardless of the working directory. The first named save creates the
directory. You can also pass an absolute path. Tab completion lists names from
the default directory; quote names containing spaces.

In the terminal, **F12 Sessions** shows the named files in the default directory.
Select a file to preview its saved tracks, master inserts, and audio and MIDI
connections. The preview does not load plugins, reconnect devices, or change
playback. **Save As** creates a new named file; **Overwrite** saves the live
set into the selected file. **Load** replaces the live set. Review and confirm
the operation before it runs. Sessions asks you to reload if the selected file
changed after you reviewed it.

Sessions from other format versions cannot be loaded. Moving a session file
into the default directory does not convert it to the current format.

Loading a session replaces the tracks, audio inputs, direct outputs, MIDI channel routes,
sequences, and master-effects chain. The previous sequencer stops before tracks are replaced,
and effects whose saved settings cannot be restored are left out. A reported
track or effect restore error leaves the automatic checkpoint unchanged; you
can still save the recovered set under a different name.

Bare `save` requires a previously loaded named session; otherwise supply a name.
The automatic session defaults to `~/.config/vcpi/session.json` (overridden by
`--session`). The daemon checkpoints it every 60 seconds by default, on
`load`, and on graceful shutdown. Set `--autosave-interval <seconds>` to
change the interval, or `--autosave-interval 0` to disable periodic saves
without disabling saves on load or shutdown. Named sessions are written by
explicit `save`; periodic checkpoints do not update them.

After an unexpected power loss, startup restores the last completed
checkpoint, not any changes made since then. If a scheduled capture fails,
the daemon logs the failure and tries again at the next interval.
If startup rejects the automatic checkpoint, periodic and shutdown saves leave
that file untouched. Save to a different name to keep new work, or start with
`--no-restore` if you intend to replace the automatic checkpoint. Loading a
valid named session also makes it the next checkpoint.

Saved/restored session state includes:

- Per-track instruments, native VST3 state, effects, gain, mute/solo and track delay
- Shared track focus (1–16)
- Native master-effect state and master gain
- MIDI channel routing
- BPM, timing-source selection and Ableton Link enabled state (not live position/transport)
- Sequencer banks and links
- Per-track hardware inputs for compatible VCV or Pd source plugins
- Master, headphone and per-track direct outputs with their local channel pairs and output delays
- MIDI connections, including the BeatStep Pro target or explicit disabled state
  and Xone:K2 control and LED ports

Sessions use only format **7**: each Cardinal/VCV or plugdata/Pd instrument, track
insert, and master effect stores a base64-encoded native state chunk. This preserves plugin-owned
settings, including settings not exposed as parameters, without replaying MIDI
helpers or action controls.
Only `vcv`, `pd`, `deck`, and `loop` track sources can be restored. Saved generic VST
instrument (`plugin`) entries report per-track restore errors; other tracks continue.
The former WAV sampler track type and bundled sample packs are no longer
supported. Saved sampler tracks report restore errors; other tracks continue
restoring. WAV audio files remain supported by decks.
Pure Data/plugdata tracks also use native chunks, embedding the main patch while
retaining its original location for resolving external files. Abstractions and
sample files must remain installed separately.
Decks instead store an explicit `deck` payload containing the full ordered
`tracks` list (stable ID, absolute audio path and title), playlist identity,
committed stable `track_id`, and `song_states` keyed by song ID. Every song's
state contains position and cue in source seconds, play/pause, manual speed,
sync, phase correction in beats, and the song's grid choice. Sessions without
`grid_octave` use Auto (0); 1 selects ×2 and −1 selects ×½. Without
`pitch_base`, manual pitch is relative to original speed (1). After a pitch
takeover the saved base preserves the matched speed, even outside the pitch
fader's range. Active-song fields are also recorded at the top level.
A cue explicitly set at the start of a song is saved as a set cue.
They do not store a VST3 chunk for the source; insert chunks are preserved normally.
A loop track restores its current take as deck audio, using the beat grid set
when the take was recorded. A loop track with no recording restores silently.
The session references the WAV; keep the recording files when moving a session.
Restore prepares the selected song at its saved position and restores its play
flag: saved playing decks become audible when audio output starts. Nudge resets
to zero. Restore reuses source-validated beat-grid cache entries without
running fresh analysis. A sync-filtered deck with no readable song that has a
valid cached grid reports a track restore error; load its playlist explicitly
to analyze it again.
If only the selected song is unavailable, the deck can load another sync-ready
song paused. This is reported as a track restore error and leaves the automatic
checkpoint unchanged.
Deck sessions require an embedded playlist; external bank manifests are not
restored. Missing audio or song IDs are reported per track; unaffected tracks
continue restoring. A pending selection is never persisted in place of the committed track.

Audio routes store an endpoint name, host API and ordered left/right channels.
`connections.track_inputs` and `connections.direct_outputs` each map track
numbers (`"1"` through `"16"`) to preferred routes, even for empty tracks or
disconnected devices. Unassigned tracks are omitted from each map. An input
assignment stays saved even if the current source cannot accept it.
Mixer instruments are under `tracks` and sequencer
destinations under `sequences[].linked_track`. Older, unknown, missing, or non-integer session
versions are rejected before changing live state. Session formats have no
backward-compatibility guarantee: future changes may require recreating sessions.

Saving waits for prior controls and captures each track between render jobs.
While audio is running, it also waits for each track to process previously
submitted MIDI. If that wait times out, the save fails without stopping audio.
While output is stopped, saving leaves queued MIDI for the next playback.
Pending VST3 parameter edits require one MIDI-free processing block before
serialization; ordinary captures without pending edits do not advance DSP.
Capture can delay the inspected track.
Without master effects, saving leaves the output stream running. With master
effects, saves (including periodic checkpoints) pause the output stream for
native master-state capture. For live sets where an interruption is
unacceptable, start with `--autosave-interval 0`.
Read-only diagnostics never capture chunks; ordinary updates do not carry them.

Restoration stays paused until plugin/control changes are complete. Native state
is validated before loading; deferred plugin loads are prerolled without MIDI
before metadata refresh and subsequent notes. Plugin entries require native
state chunks; parameter dictionaries are not restored. Invalid or missing
chunks are reported, not silently replaced by parameter replay. State transfers retain the ordinary
metadata limits and allow at most 128 MiB per chunk and 512 MiB per transfer,
with finite control-operation deadlines.

The control process flushes the new JSON before atomically replacing the old
session file. A failed native owner or state capture leaves the last good
session in place.

Startup and interactive `load` reconnect MIDI and restore saved audio inputs and outputs.
`--output` overrides only the master. If it overlaps a saved cue or direct
output on the same device, the master takes priority and the conflicting
route stays pending. `--no-restore` ignores all saved routes; an explicit
`--output` still starts the master.

An interrupted or failed startup retires native owners without saving; the
original session file remains unchanged. Native owners ignore
foreground Ctrl-C, leaving the control process to cancel pending work and
perform teardown. Canceled control channels cannot accept a late reply as a
subsequent operation. Track-parent supervision waits for confirmed parent death
before unlinking orphaned shared semaphore resources.
