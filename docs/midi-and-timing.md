# MIDI and Timing

[Documentation index](README.md)

## MIDI Commands

Choose an input template when opening a port. Use `generic` for devices that
should follow the track MIDI channel assignments.

| Command | Description |
|---|---|
| `midi input` | List MIDI input port names |
| `midi output` | List MIDI output port names |
| `midi generic <port>` / `midi generic stop <port>` | Open or close a named generic MIDI input |
| `midi midimix input <port>` / `midi midimix input stop` | Open or close Akai MIDI Mix controls |
| `midi midimix leds <port>` / `midi midimix leds stop` | Open or close MIDI Mix LED feedback |
| `midi beatstep <port>` | Open the named BeatStep Pro input |
| `midi beatstep stop` | Close BeatStep Pro and disable automatic reconnection |
| `midi xonek2 input <port>` / `midi xonek2 input stop` | Open or close Xone:K2 red-layer controls |
| `midi xonek2 leds <port>` / `midi xonek2 leds stop` | Open or close Xone:K2 LED feedback |
| `set <track> .midi_in <channels\|off>` | Replace or clear that track's generic input channels |
| `get <track> .midi_in` | Read that track's generic input channels |
| `show midi [midimix\|beatstep\|xonek2]` | Inspect open connections, routes and controller mappings |
| `note <track> <note> [--velocity <value>] [--duration-ms <value>]` | Send a test MIDI note (0–127); velocity defaults to 100, duration to 300 ms |

Use the exact port name shown by `midi input` for controller inputs and `midi
output` for LED feedback. The two connections are independent; stopping one
leaves the other open. Quote names containing spaces. For example:

```text
midi generic "Keyboard MIDI"
midi generic stop "Keyboard MIDI"
```

`show midi` lists active names, including the names to pass to `generic stop`.
An ambiguous name is not a connection selector.
Note velocity must be 0–127 and duration must be positive and finite.

Multiple generic inputs share the same channel assignments. Set a single
channel or a comma-separated list (1–16); a write replaces the track's whole
list, and `off` clears it. A channel can belong to only one track: clear it
from the old track before assigning it to another. You can assign channels
to an empty track or before opening hardware. BeatStep Pro and MIDI Mix use
their own mappings, and there is no track MIDI output setting.

### Example: route instruments from a keyboard

Install [plugdata](plugins.md#plugdatapure-data-helpers) and load the bundled
patches. Run `midi input` and `audio output` first and replace the example names
with your keyboard and stereo output. Switch the keyboard's transmit channel
to select the track.

```text
track 1 pd classic-subtractive-synth --name Lead
track 2 pd sine --name Bass
track 3 pd poly-pad --name Pad
midi generic "Keyboard MIDI"
set 1 .midi_in 1
set 2 .midi_in 2
set 3 .midi_in 3
set master .out "Your output device" 1 2
show
```

Connect a mixer with `midi midimix input <port>`, add a [VST3 effect](plugins.md#plugin-commands),
or enable Link with `ableton link 120`.

## Akai MIDI Mix

Use `midi midimix input <port>` for the dedicated control input and optionally
`midi midimix leds <port>` for LED feedback. The eight strips target tracks 1–8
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
one matching input is present. `--beatstep-input` or `midi beatstep <port>`
selects a specific input. If the startup input is unavailable, vcpi waits for
the exact name, even across session saves and restarts. After a successful
connection, it can follow a unique ALSA client number change on replug.
`midi beatstep stop` releases held notes/nudges and disables reconnection
until explicitly opened.
Do not open the same port as generic MIDI input.

The profile in `src/vcpi/controllers/beatstep_pro.py` matches a captured
BeatStep Pro CONTROL template. No MIDI learn, template upload or hardware
rewriting occurs. Other hardware templates may send different messages.

| Section | Expected MIDI channel / messages | Destination |
|---|---|---|
| SEQUENCER 1 | Channel 1 | Track 5 |
| SEQUENCER 2 | Channel 2 | Track 6 |
| DRUM | Channel 10 | Track 7 |
| CONTROL step buttons 1–16 | USER (channel 16), Gate CCs 20–31 then 52–55, in button order | Select focused track 1–16; hold for deck transport shortcuts |
| CONTROL rotaries 1–16 | USER (channel 16), CCs `10, 74, 71, 76, 77, 93, 73, 75, 114, 18, 19, 16, 17, 91, 79, 72` in rotary order | Focused track; all absolute 0–127 |
| CONTROL pads | USER (channel 16), Gate notes 36–51 (see pad labels below) | Deck performance and USB screen page controls |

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
Tracks 5–7 can still be focused to adjust gain and exposed source parameters
without changing the BeatStep sequencer routing.
Read the selection with `focus` or check a specific track with
`get <track> .focus`. Both `focus <track>` and `set <track> .focus on` select
the same track as a CONTROL step button. Focus is shared and saved with sessions.
Step buttons on their own select focus: they never change MIDI routing,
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

To navigate a deck, **hold its CONTROL step button** and tap:

| Pad | Action while the deck's step button is held |
|---|---|
| G#/Mixolydian (note 48) | Previous phrase |
| A# (note 49) | Next phrase |
| C#/Chromatic (note 44) | Rewind to song start without moving the cue; cancels any loop |

Release the step button to return those pads to page switching and cue jump.
Phrase jumps and rewind preserve play/pause. Exit any loop before a phrase jump.
Pad aftertouch does not trigger actions.
Rotary 7 (CC 73) selects one of eleven loop lengths in equal zones in absolute mode,
or steps through them in a relative mode. On a focused deck, `show midi beatstep`
shows the selected length and the Oct−/Blues pad's loop state.
In **Follow** mode, either control opens the deck's loop view (Session),
even when the loop is off or the rotary is already at its limit.
With an active loop, `show midi beatstep` also shows which slice pads are ready.

Deck performance pads do nothing on non-decks. A deck on tracks 5–7 responds to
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

Run `midi xonek2 input <input-name>` for controls and `midi xonek2 leds <output-name>`
for LEDs, using names from the corresponding direction. Do not open the same K2
input as generic MIDI. Sessions remember both
ports by name and reopen them on load or daemon restart when available. If you
replug the K2 while vcpi is running, reopen the ports manually. Use
`show midi xonek2` to inspect them.

| Physical control | Red-layer action |
|---|---|
| Faders, left to right | Gain for tracks 1–4. Move through the current gain to pick up a fader when connecting or after replacing a source. |
| Three pot rows, top to bottom | High, mid, and low EQ on all four strips. |
| Top encoders | Turn to step loop length; press to toggle that strip's deck loop. |
| Four buttons just above the faders | Focus tracks 1–4. Normally the focused strip lights and a clipping strip flashes. If the master clips, all four flash together instead. |
| Lower left encoder | While playing with sync active, turn to trim phase by 1/128 beat per step. While playing unsynced, turning does nothing. While paused, turn to seek ¼, 1, or 2½ grid beats per step depending on turn speed (0.1, 0.4, or 1 second without a grid). Reversing direction returns to fine steps. Press to reset phase to zero. |
| Lower right encoder | Turn to browse songs by grid BPM in the focused deck; press to load the staged song. |
| Exit Setup (bottom right, below the grid) | Flashes red on each shared clock beat. Tap to set the internal tempo. |

Phase changes adjust beat alignment (−0.5 to +0.5 beats); they don't move
track focus or change tempo. Tap **N** to cycle phase from 0 to +0.5 to −0.5
beats and back to 0; a phase in between returns to 0 on the first tap.
To correct a half- or double-time detection, **pause**, then **hold N**:
each hold advances **Auto → ×2 → ×½ → Auto** for the focused song. It needs
a usable grid and no pending load. Holding N doesn't also cycle phase.
The [Decks page](dashboard.md#decks--screen-decks) shows the choice and resulting BPM.

Deck controls on the lower grid follow shared focus and do nothing on a
non-deck track. Headphone preview works for any source. Focus, play, sync,
both shift pads, and each strip's loop send red LED feedback when the MIDI
output is open.
While the focused deck is playing, its Play LED flashes at the playback BPM
for the last 20% of the seekbar and at twice that rate for the last 10%.
Songs without a usable grid use 120 BPM for the warning.
**B** (Cue Jump) lights red when the focused song has a cue point, including
one set right at the start. Tap **C** to set the cue on release, or hold it
for about 0.6 seconds to clear the cue and turn **B** off without seeking
or changing play/pause.

| Grid row, top to bottom | Left | Center-left | Center-right | Right |
|---|---|---|---|---|
| 1 (A–D) | Play/pause | Cue jump | Tap to set cue; hold to clear | Sync |
| 2 (E–H) | — | Previous phrase | Next phrase | — |
| 3 (I–L) | Rewind to song start | Jump back 1 bar (L: 4) | Jump forward 1 bar (L: 4) | Encoder Shift |
| 4 (M–P) | Hold nudge slower | Tap: cycle phase; hold paused: cycle grid | Hold nudge faster | Phones Shift |

**I** jumps to the start of the focused song, even if a cue is set elsewhere.
It preserves play/pause and cancels any loop when the rewind takes effect.
Use **F** and **G** to seek between estimated phrase starts on the focused deck.
Exit any loop before jumping. These buttons don't repeat when held and don't
change the bar jumps on **J** and **K**.

Tap **L** or **P** to latch its shift; tap it again to unlatch. Hold it
instead for a temporary shift, then release to return to the previous mode.
Using a shifted control while holding the pad doesn't latch it. **P takes
priority:** while Phones Shift is active, L can't change the encoder mode.
An already latched L resumes when P is off. Only the effective shift lights;
changing shifts alone doesn't switch screen pages.

| Shift | Lower left: turn / press | Lower right: turn / press |
|---|---|---|
| **L** Encoder | Take over manual pitch from the current playback speed and trim by 0.1 percentage points per detent / reset to original speed **only if Sync is off** | Adjust shared tempo by 0.1 BPM per detent / cancel the staged song |
| **P** Phones | Adjust headphone volume by 2 percentage points per detent / no action | Adjust headphone cue/master blend by 5 percentage points per detent / no action |

With **L**, the first left detent turns Sync off without jumping back to an
old manual pitch; pressing without turning never drops Sync. The right encoder
can change the shared tempo without a focused deck. It doesn't change clock
authority: with Link active it changes the session tempo; when BeatStep Pro is
selected or supplying the clock, set tempo on the BeatStep instead.

The **Exit Setup** LED follows the shared clock even with sequence transport
stopped. Tap it on successive beats to set BPM when `clock source internal`
is selected or `auto` is running internally. The second tap sets the tempo;
further taps smooth it over the last four intervals. After a pause of more
than two seconds, start tapping again. With Link or BeatStep Pro timing,
the button still flashes, but pressing it does not change tempo.

With MIDI LED output open, a strip flashes at a post-fader peak of 0 dBFS
or higher, regardless of headphone preview. Master clipping at the same
threshold temporarily overrides all four focus/cue LEDs with a single
synchronized flash pattern, then individual focus and clip indications resume.

In **Follow** mode, shared tempo adjustments show Overview. With both shifts
off, turning or pressing the lower-right encoder shows
the focused deck's Playlist without moving track focus. Press the encoder
to load a staged song; with none staged it just shows Playlist. The deck's
Cue Jump button (**B**) takes the screen back to Decks.
Turning a lower encoder with Phones Shift on shows Overview. Turning or
pressing a deck's top encoder shows its loop in Session without changing
track focus. Pinned pages and the slideshow stay in their selected mode.

**L + right press** clears only the highlighted song. It doesn't stop playback or cancel a
load you've already confirmed. To cancel a pending switch, browse back to the
still-loaded song and press the encoder.

The beat jumps preserve play/pause, cue and
phase offset. They use the focused song's beat grid (four beats per bar), work
with sync off, and wait for matching beat phase during synced playback. A jump
does nothing without a usable grid, while a loop is armed or active, while
another deck move is loading, or if it would land outside the song. Quick
presses before a jump lands add together.
Tap **J/K** for one jump, or hold to repeat. Use **L + J/K** for four bars.
Repeats start after about a third
of a second and speed up to roughly six jumps per second when the deck is
ready. A repeat waits for any pending seek to land. Let go to stop; if you
press another jump button while holding one, the newer button takes over.
With MIDI output open, the button you pressed flashes once for an accepted
one-bar jump or twice for an accepted four-bar jump. Rejected jumps stay dark.

Hold **M/O** while playing to nudge slower/faster. With sync active this
moves the phase target; unsynced, it holds a temporary ±2% speed bend.
The plain jog never bends unsynced playback. Releasing the button, pausing,
changing focus, or leaving the song clears the nudge on the original deck.

`set cue .out <endpoint> <left> <right>` routes preview of the focused track.
Phase and nudge controls don't change preview. Use local
USB playback channels 1–2 on the K2 for its headphone jack.
See [headphone setup](audio.md#headphone-preview-on-the-xonek2).
**P** changes neither focus nor the staged song. Its blend runs from focused
cue only, through 50/50, to master only. Closing or reopening the MIDI input
resets both shifts. Preview off silences both headphone sources.


## Sequencer Commands

vcpi has a built-in step sequencer with up to 16 sequence banks. Notes in
a bank loop over one bar at the current tempo. Notes are evenly spaced:
1 note plays once per bar, 4 notes play as quarter notes, etc.
Playback follows the shared musical timeline and transport, with or without
Link. Mixed pattern lengths share the same bar grid. Late wake-ups skip expired
positions instead of retriggering notes or emitting a catch-up burst.

In the terminal, **F10 Sequencer** shows all banks, their links, and the
current step. Use it to edit notes and link or unlink a bank without issuing
commands. Starting and stopping the shared transport stays in **F9 Clock &
Transport**.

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
The same applies when a running clock drops out before acquisition and later
returns without a fresh position. A stopped cursor survives the gap.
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
