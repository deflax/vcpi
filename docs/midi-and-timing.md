# MIDI and Timing

[Documentation index](README.md)

## MIDI Commands

Choose an input template when opening a port. Use `generic` for devices that
should follow the track MIDI channel assignments.

| Command | Description |
|---|---|
| `midi ports input` | List MIDI input ports |
| `midi ports output` | List MIDI output ports |
| `midi input generic <port>` | Open a generic MIDI input by 0-based hardware index or quoted name |
| `midi input generic close <active-number>` | Close the generic input at its 1-based position in `show midi` |
| `midi input midimix <port>` / `midi input midimix close` | Open or close Akai MIDI Mix controls |
| `midi output midimix <port>` / `midi output midimix close` | Open or close the MIDI Mix LED feedback output |
| `midi input beatstep [port]` | Open BeatStep Pro by port, or discover one unambiguous device |
| `midi input beatstep close` | Close BeatStep Pro and disable automatic reconnection |
| `midi input xonek2 [port]` / `midi input xonek2 close` | Open or close Xone:K2 red-layer controls |
| `midi output xonek2 [port]` / `midi output xonek2 close` | Open or close Xone:K2 LED feedback |
| `set <track> .midi_in <channels\|off>` | Replace or clear that track's generic input channels |
| `get <track> .midi_in` | Read that track's generic input channels |
| `show midi [midimix\|beatstep\|xonek2]` | Inspect open connections, routes and controller mappings |
| `note <track> <note> [--velocity <value>] [--duration-ms <value>]` | Send a test MIDI note (0–127); velocity defaults to 100, duration to 300 ms |

Index discovery:

```text
vcpi> midi ports input
  [0] Arturia BeatStep Pro MIDI 1
  [1] Novation 25 LE
  [2] MIDI Mix MIDI 1

vcpi> midi ports output
  [0] MIDI Mix MIDI 1
```

Use the zero-based number in `[]` from `midi ports input` to open an input and
from `midi ports output` to open the MIDI Mix LED output. Indexes can change
after reboot or replug. Quoted port names also work, for example
`midi input generic "Keyboard MIDI"`.
`midi input generic close 1` closes the first active generic input in `show midi`,
not hardware port 1. Active-input numbers shift when an input is closed.
Note velocity must be 0–127 and duration must be positive and finite.

Multiple generic inputs share the same channel assignments. Set a single
channel or a comma-separated list (1–16); a write replaces the track's whole
list, and `off` clears it. A channel can belong to only one track: clear it
from the old track before assigning it to another. You can assign channels
to an empty track or before opening hardware. BeatStep Pro and MIDI Mix use
their own mappings, and there is no track MIDI output setting.

### Example: route instruments from a keyboard

Install [plugdata](plugins.md#plugdatapure-data-helpers) and load the bundled
patches. Run `midi ports input` first and replace the example input index with
your keyboard's. Switch its transmit channel to select the track.

```text
track 1 pd classic-subtractive-synth --name Lead
track 2 pd sine --name Bass
track 3 pd poly-pad --name Pad
midi input generic 1
set 1 .midi_in 1
set 2 .midi_in 2
set 3 .midi_in 3
audio start
show
```

Connect a mixer with `midi input midimix <port>`, add a [VST3 effect](plugins.md#plugin-commands),
or enable Link with `ableton link 120`.

## Akai MIDI Mix

Use `midi input midimix <port>` for the dedicated control input and optionally
`midi output midimix <port>` for LED feedback. The eight strips target tracks 1–8
or 9–16 depending on the selected bank. For banking, fader pickup, and LEDs, see
the [controller views](cli.md#visualization-commands). Run
`show midi midimix` to inspect the configured bindings.

| Factory control | MIDI message (strip order where applicable) |
|---|---|
| Strip faders | CC 19, 23, 27, 31, 49, 53, 57, 61 |
| Master fader | CC 62 |
| Top knobs (high EQ) | CC 16, 20, 24, 28, 46, 50, 54, 58 |
| Middle knobs (mid EQ) | CC 17, 21, 25, 29, 47, 51, 55, 59 |
| Bottom knobs (low EQ) | CC 18, 22, 26, 30, 48, 52, 56, 60 |
| Mute | Notes 1, 4, 7, 10, 13, 16, 19, 22 |
| Solo + Mute | Notes 2, 5, 8, 11, 14, 17, 20, 23 |
| Rec Arm (track focus) | Notes 3, 6, 9, 12, 15, 18, 21, 24 |
| Bank Left / Right | Notes 25 / 26 |

## BeatStep Pro Controller

The dedicated controller is automatically discovered after startup when exactly
one matching input is present. `--beatstep-input` or `midi input beatstep <port>`
selects a specific input; `midi input beatstep` discovers it explicitly. Saved
targets reconnect by name after replug, not by unstable hardware index.
`midi input beatstep close` releases held notes/nudges and disables reconnection until explicitly opened.
Do not open the same port as generic MIDI input.

The profile in `src/vcpi/controllers/beatstep_pro.py` matches a captured
BeatStep Pro CONTROL template. No MIDI learn, template upload or hardware
rewriting occurs. Other hardware templates may send different messages.

| Section | Expected MIDI channel / messages | Destination |
|---|---|---|
| SEQUENCER 1 | Channel 1 | Track 1 |
| SEQUENCER 2 | Channel 2 | Track 2 |
| DRUM | Channel 10 | Track 3 |
| CONTROL step buttons 1–16 | USER (channel 16), Gate CCs 20–31 then 52–55, in button order | Select focused track 1–16 only |
| CONTROL rotaries 1–16 | USER (channel 16), CCs `10, 74, 71, 76, 77, 93, 73, 75, 114, 18, 19, 16, 17, 91, 79, 72` in rotary order | Focused track; all absolute 0–127 |
| CONTROL performance pads | USER (channel 16), Gate notes 36, 43–45, 47–48 and 50–51 (see pad labels below) | Focused deck on any track |

SEQ1, SEQ2, and DRUM keep [Arturia's default channels](https://support.arturia.com/hc/en-us/article_attachments/4428077505938/QuickStart_Using-your-Beatstep-Pro-with-Ableton.pdf#page=3).
The [Arturia manual (§2.2)](https://dl.arturia.net/products/beatstep-pro/manual/beatstep-pro_Manual_2_0_EN.pdf#page=23)
defaults CONTROL's USER channel to 1, which overlaps SEQ1. For vcpi, enter
CONTROL mode, hold CHAN, and press step 16 to set USER to channel 16.

If your template differs, use MIDI Control Center to match these assignments.
Set the mapped controls to USER, step buttons to Gate CC rather than Scene
recall, and performance pads to Gate MIDI Note. Custom `BeatStepProProfile`
mappings can use notes or CCs for buttons and pads, but CONTROL must stay on
a channel unused by the sequencers.

To check what the hardware actually sends, run `show midi beatstep` to confirm
the input is open, then run `debug on` and move one control at a time. Look in the
daemon terminal or service journal (not the client) for
`vcpi.controllers.beatstep_pro` lines such as `MIDI ch 16 CC 20 value=127`.
The log shows incoming channels and values even when they don't match the
profile. Clock ticks are omitted. Compare the messages with the table above
or `show midi beatstep`, then run `debug off`.

All rotaries follow the application's shared focused track, initially track 1.
Tracks 1–3 can still be focused to adjust gain and exposed source parameters
without changing the BeatStep sequencer routing.
Read the selection with `focus` or check a specific track with
`get <track> .focus`. Both `focus <track>` and `set <track> .focus on` select
the same track as a CONTROL step button. Focus is shared and saved with sessions.
Step buttons select focus only: they never change MIDI routing,
playback, song selection or global transport. Empty tracks are selectable,
but their rotaries and performance pads make no changes.

| Rotary | Focused deck | Focused non-deck source |
|---|---|---|
| 1 | Track gain | Track gain |
| 2 | Track trim, 0 to +6 dB | Track trim, 0 to +6 dB |
| 3 | Phase offset, −0.5 to +0.5 beats; absolute center is flat | Bank control 1 |
| 4 | Manual pitch, −16% to +16%; audible when sync is inactive | Bank control 2 |
| 5 | Coarse seek; absolute mode spans the song | Bank control 3 |
| 6 | Fine seek; 0.1 seconds per increment | Bank control 4 |
| 7 | Loop length: 1/32 to 32 bars, doubling at each step | Bank control 5 |
| 8 | Immediate stepped `index` | Previous/next source-control bank |
| 9–16 | Insert-effect controls 1–8 | Bank controls 6–13 |

Trim defaults to 0 dB, applies after the track's inserts and EQ, and is saved
per track, not per song. Rotary 1 and the MIDI Mix fader still top out at unity;
trim adds boost separately and can clip the mix if there's not enough headroom.
In absolute mode, sweep rotary 2 across the focused track's current trim to
pick it up. In relative mode, changes start from the current trim immediately.

Deck insert controls are the first eight exposed controls in chain order.
Non-deck banks contain thirteen exposed **source-plugin** controls, assigned in
order to rotaries 3–7 and 9–16; they do not target inserts. Both mappings skip
settings, MIDI helpers, unused slots and plugdata's global `volume`. Unsupported
controls retain their ordinals rather than shifting later controls into their
slots. Numeric controls without a finite, ordered range remain inactive; vcpi
does not invent bounds or send NaN values. Bank selection is remembered per
track generation, resets for a replacement source, and clamps to available banks
when control metadata changes.

All rotaries default to `"absolute"`. Rotary 8 (CC 75) uses its first sample
to set a baseline; later value changes step through songs or banks. Absolute
fine seek also uses changes rather than a position. Focus changes clear both
baselines. Bank changes clear other baselines but retain rotary 8's sample.
At a hardware endpoint (0 or 127), the encoder cannot step farther in that
direction. Custom profiles can use relative `"twos_complement"` (1/+1, 127/−1),
`"offset"` (65/+1, 63/−1), or `"sign_magnitude"` (1/+1, 65/−1). These are MIDI
wire encodings, not Arturia mode numbers; the hardware must match the profile.

Song selection is immediate, without a confirmation button: rotary 8 requests
the selected playlist entry asynchronously. Accepted requests do not immediately
pause playback; a successful commit restores the chosen song's remembered state. A failed
load leaves the current song playing, and the newest selection wins.

| Performance pad | Default note | Focused deck action |
|---|---|---|
| C/Forward | 36 | `play_toggle`: play/pause |
| Bottom row, pads 2–7 | 37–42 | Hold to play automatic loop slices 1–6; release to return to the deck |
| C#/Chromatic | 44 | `cue_jump`: return to cue without changing play/pause |
| D#/Major | 45 | `cue_set`: set cue |
| Minor | 46 | `phase_reset`: reset phase correction |
| F# | 47 | `sync`: toggle sync |
| Oct−/Blues | 50 | `loop_toggle`: arm or exit the deck loop |
| Oct+/User | 51 | `nudge_down`: slower while held |
| C/1/32 | 43 | `nudge_up`: faster while held |

G#/Mixolydian (note 48) and A# (note 49) select the previous and next USB screen
page in CONTROL mode, even when a non-deck track is focused. Custom mappings
of these notes take precedence. In slideshow or Follow mode, a page pad
leaves that mode and pins the page it selects. Page switching does not affect playback,
track focus, or MIDI Mix banking.
Pad aftertouch does not trigger actions.
Rotary 7 (CC 73) selects one of eleven loop lengths in equal zones in absolute mode,
or steps through them in a relative mode. On a focused deck, `show midi beatstep`
shows the selected length and the Oct−/Blues pad's loop state.
In **Follow** mode, either control opens the deck's loop view (Session),
even when the loop is off or the rotary is already at its limit.
With an active loop, `show midi beatstep` also shows which slice pads are ready.

Deck performance pads do nothing on non-decks. A deck on tracks 1–3 responds to
CONTROL pads but still ignores sequencer notes. A held nudge belongs to the
original track generation: changing focus does not redirect its release to
another deck or a replacement source. Disconnect, close and lifecycle clearing
release held notes/nudges. While disconnected, mappings remain configured
expectations, not active hardware input.

`show midi` groups general routing and timing separately from each controller's
connection, expected profile and mappings. `show midi beatstep` shows only the
BeatStep Pro group, including fixed note routes and mappings for the current focus:
unassigned, unsupported, empty and disconnected slots, ranges, modes and
unavailable reasons. Hardware sequencers retain their fixed routing,
independently of focus and generic `.midi_in` routes, and do not control vcpi
sequence banks.

Use the BeatStep Pro's INT sync mode to supply its own clock. Received MIDI
Clock/Start/Continue/Stop/SPP and MMC Play/Stop/Pause feed the selected timeline
authority. Transport output depends on the existing device settings; MMC Play
alone carries no bar position. See [shared timing](#shared-clock-and-transport).

The BeatStep Pro's transport buttons do not pause or resume decks. Use the
focused deck's CONTROL play/pause pad or `set <track> play true|false`.

## Allen & Heath Xone:K2

Set the K2 to MIDI channel **15** and **All Controls** latching (option 5 in
the [Xone:K2 User Guide](https://www.allen-heath.com/content/uploads/2023/06/XoneK2_UG_AP8509_3.pdf)).
Select the **red** layer. Amber and green do not control vcpi.

Run `midi input xonek2` for controls and `midi output xonek2` for LEDs, or
give each command its own port index or quoted name if more than one device
matches. Do not open the same K2 input as generic MIDI. Sessions remember both
ports by name and reopen them on load or daemon restart when available. If you
replug the K2 while vcpi is running, reopen the ports manually. Use
`show midi xonek2` to inspect them.

| Physical control | Red-layer action |
|---|---|
| Faders, left to right | Gain for tracks 1–4. Move through the current gain to pick up a fader when connecting or after replacing a source. |
| Three pot rows, top to bottom | High, mid, and low EQ on all four strips. |
| Top encoders | Turn to step loop length; press to toggle that strip's deck loop. |
| Four buttons just above the faders | Focus tracks 1–4. A button flashes red when its strip's post-fader peak reaches 0 dBFS, even if another strip is focused or headphone preview is off. Otherwise, only the focused strip lights. |
| Lower left encoder | While playing, turn to adjust the focused deck's phase by 1/128 beat per step (−0.5 to +0.5 beats). While paused, turn to seek ¼, 1, or 2½ beats per step depending on turn speed. This uses the song's beat grid whether **Sync** is on or off. Without a grid, the steps are 0.1, 0.4, and 1 second. Reversing direction goes back to fine steps. Press to reset phase to zero. With **Encoder Shift** on, adjust or reset manual pitch instead. With **Phones Shift** on, turning adjusts headphone volume and pressing does nothing. |
| Lower right encoder | Turn to browse songs by BPM in the focused deck; press to load. With **Encoder Shift** on, turn to adjust the shared tempo instead. With **Phones Shift** on, turning adjusts the headphone cue/master blend and pressing cannot load a song. |
| Exit Setup (bottom right) | Flashes red when the master output peaks at 0 dBFS or higher. |

Phase changes don't move focus or change tempo. They affect beat alignment
when deck sync is active. **N** cycles phase from 0 to +0.5 to −0.5 beats and
back to 0; a phase in between returns to 0 on the first press. Use the strip
buttons to focus tracks 1–4, or `focus <track>` for any track.

The lower grid follows shared focus. Deck actions do nothing on a non-deck
track; headphone preview works for any source. Focus, play, sync, both shift
pads, and each strip's loop send red LED feedback when the MIDI output is open.
While the focused deck is playing, its Play LED flashes at the playback BPM
for the last 20% of the seekbar and at twice that rate for the last 10%.
Songs without a detected BPM use 120 BPM for the warning.

| Grid row, top to bottom | Left | Center-left | Center-right | Right |
|---|---|---|---|---|
| 1 | Play/pause | Cue jump | Cue set | Sync |
| 2 (E–H) | Toggle **Encoder Shift** | — | — | Cancel staged song |
| 3 (I–L) | Jump back 4 bars | Jump back 1 bar | Jump forward 1 bar | Jump forward 4 bars |
| 4 (M–P) | Hold nudge slower | Cycle phase (0, +0.5, −0.5) | Hold nudge faster | Toggle **Phones Shift** (red note 27) |

Tap **E** to toggle **Encoder Shift**; it lights red when on. Tap it again to
return the lower encoders to phase/seek and song browsing.

With **Encoder Shift** on and **Phones Shift** off, turn the lower-left encoder
to adjust the focused deck's manual pitch by 0.1 percentage points per detent,
from −16% to +16%. Press the encoder to reset pitch to 0%. Turn **Sync** off
with **D** first. In **Follow** mode, pitch adjustments show the Decks page.

Turn the lower-right encoder in this mode to adjust the **shared tempo** by
**0.1 BPM** per detent.
It works without a focused deck and does not change clock authority. With
Ableton Link active it changes the session tempo. When BeatStep Pro is selected
or supplying the clock, set the tempo on the BeatStep instead. Pressing the
encoder with **Encoder Shift** on leaves any staged song untouched.

In **Follow** mode, shared tempo adjustments show Overview. With both shifts
off, turning or pressing the lower-right encoder shows
the focused deck's Playlist without moving track focus. Press the encoder
to load a staged song; with none staged it just shows Playlist. The deck's
Cue Jump button (**B**) takes the screen back to Decks.
Turning a lower encoder with Phones Shift on shows Overview. Turning or
pressing a deck's top encoder shows its loop in Session without changing
track focus. Pinned pages and the slideshow stay in their selected mode.

Cancel clears only the highlighted song. It doesn't stop playback or cancel a
load you've already confirmed. To cancel a pending switch, browse back to the
still-loaded song and press the encoder.

The beat jumps preserve play/pause, cue and
phase offset. They use the focused song's beat grid (four beats per bar), work
with sync off, and wait for matching beat phase during synced playback. A jump
does nothing without a usable grid, while a loop is armed or active, while
another deck move is loading, or if it would land outside the song. Quick
presses before a jump lands add together.
Tap **I–L** for one jump, or hold to repeat. Repeats start after about a third
of a second and speed up to roughly six jumps per second when the deck is
ready. A repeat waits for any pending seek to land. Let go to stop; if you
press another jump button while holding one, the newer button takes over.
With MIDI output open, the button you pressed flashes once for an accepted
one-bar jump or twice for an accepted four-bar jump. Rejected jumps stay dark.

Nudge releases go to the deck that was focused when the key was pressed, even
if focus has since moved. `audio cue start` opens a separate output and
starts preview of the focused track. Phase and nudge controls don't change
preview. The K2 headphone jack uses USB playback 1–2; the rear RCA outputs
3–4 remain silent.
See [headphone setup](audio.md#headphone-preview-on-the-xonek2).
Tap **P** to switch the lower encoders to headphone controls without
changing focus or the staged song. The left encoder adjusts volume by 2 percentage
points per step; the right adjusts blend by 5 points per step, from focused cue only
through 50/50 to master only. Phones Shift takes priority over Encoder Shift
without turning it off. Closing or reopening MIDI input resets both shifts.
Preview off silences both headphone sources.


## Sequencer Commands

vcpi has a built-in step sequencer with up to 16 sequence banks. Notes in
a bank loop over one bar at the current tempo. Notes are evenly spaced:
1 note plays once per bar, 4 notes play as quarter notes, etc.
Playback follows the shared musical timeline and transport, with or without
Link. Mixed pattern lengths share the same bar grid. Late wake-ups skip expired
positions instead of retriggering notes or emitting a catch-up burst.

| Command | Description |
|---|---|
| `seq` | Show all sequence banks |
| `seq <bank>` | Show a single bank |
| `seq <bank> <note> [note ...]` | Set notes in a bank (e.g. `seq 1 d c b a`) |
| `seq clear <bank>` | Clear a bank |
| `seq link <bank> <track>` | Attach a bank; first step launches on the next shared bar while transport runs |
| `seq cut <track>` | Remove all sequence links from a track |

Note names are case-insensitive. Sharps (`C#`), flats (`Bb`), and octave
suffixes (`C5`, `F#3`) are supported. Default octave is 4 (middle C).

Examples:

```text
vcpi> seq 1 d c b a        # bank 1: D4 C4 B4 A4, plays as 4 quarter notes
vcpi> seq 2 c              # bank 2: just C4, plays once per bar
vcpi> seq 3 C#5 Bb4 G4     # bank 3: 3 notes per bar
vcpi> seq link 1 5          # play bank 1 through track 5
vcpi> seq link 2 3          # play bank 2 through track 3
vcpi> seq cut 5             # stop sequence on track 5
vcpi> seq clear 1           # remove bank 1
```

Linking a bank does not start a stopped transport. All banks obey `clock`
transport actions: `clock stop` releases held notes, `clock continue` resumes
without replaying a played step, and `clock start` resets to beat one and
launches linked banks from their first step. Source handover does not turn
pending launches into mid-bar starts. There is no separate sequencer freewheel
clock.

## Ableton Link Commands

All Ableton Link operations are subcommands of `ableton`:

| Command | Description |
|---|---|
| `ableton link [bpm]` | Enable Ableton Link (optionally set BPM) |
| `ableton cut` | Disable Ableton Link |

Link BPM must be positive and finite. Omitting it when enabling Link preserves
the current tempo.

## Shared Clock and Transport

| Command | Meaning |
|---|---|
| `clock` | Show BPM, selected/active authority, sync status, running/stopped state, beat, bar phase, and position confidence |
| `clock <bpm>` | Set the shared tempo to a positive finite BPM (for example, `clock 128`) |
| `clock source auto\|internal\|link\|beatstep` | Select timing authority |
| `clock start` | Reset shared position to beat one and run |
| `clock stop` | Freeze built-in sequence position and release held notes |
| `clock continue` | Resume from the stopped sequence position |
| `clock align` | Declare the current instant beat one without changing running/stopped state |

The shared timeline defines a four-quarter-note bar. It runs internally on a
fresh startup. Source choice and tempo are saved; live position and transport
state are not restored. Deck play/pause remains independent, and their phase
clock continues while sequence transport is stopped.

Auto prioritizes stable BeatStep Pro MIDI clock, then enabled Link with peers,
then internal timing. Explicit Link selection also works without peers.
External acquisition waits for a bar boundary when running. Clock loss holds
over at the last tempo and position; an explicit Stop stays stopped even if the
device disconnects. Merely connecting USB never resets or starts transport.

MIDI Clock supplies 24 pulses per quarter note, not a downbeat. Connecting to
an already-playing device can acquire tempo with **position unconfirmed**.
Received MIDI Start resets to beat one; Continue resumes; Song Position Pointer
sets location in sixteenth-note units. `clock align` supplies a manual
downbeat when no position message is available. MMC Play/Deferred Play resumes
without claiming a known downbeat; MMC Stop/Pause stops the shared transport.

Once BeatStep clock is locked, vcpi smooths the tempo estimate and filters
short-term MIDI tick arrival jitter before it reaches decks and sequencers.
Sustained tempo changes still pass through; MIDI Start and Song Position
Pointer still apply immediately.

Link is a collaborative tempo/phase session, not a hardware master/slave bus.
With Link selected, vcpi follows peer phase and shared transport changes. With
BeatStep Pro selected and Link enabled, vcpi publishes received tempo, phase and
transport to Link. Setting BPM with `clock` changes the timeline, but an external
authority may replace that tempo; select `internal` for independent tempo control.
