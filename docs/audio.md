# Audio

[Documentation index](README.md)

## Audio Commands

Use `audio` to discover devices, `set` and `get` to configure routes, and `show audio` to inspect them:

| Command | Description |
|---|---|
| `audio input` | List hardware capture endpoints and their selectors |
| `audio output` | List endpoints with output channels and their selectors |
| `set <1-16\|master\|cue> .out <endpoint> <left> <right>` | Assign a hardware stereo pair to a track, master, or cue |
| `get <1-16\|master\|cue> .out` / `set <1-16\|master\|cue> .out off` | Read or clear a saved output assignment |
| `set <1-16> .in <endpoint> <left> <right>` | Feed a hardware input pair to a compatible VCV or Pd source plugin |
| `get <1-16> .in` / `set <1-16> .in off` | Read or clear a saved input assignment |
| `show audio` | Inspect live routes, mixer controls, realtime scheduling, MIDI delivery counters, and lifetime signal peaks |
| `set cue .enabled on` / `set cue .enabled off` | Arm preview of the focused track, or silence it without closing the device |
| `set cue .level <0..1>` | Set the open preview's linear gain independently of master and track gain |
| `set cue .mix <0..1>` | Headphone blend: 0 focused cue, 0.5 equal blend, 1 master-only |

The daemon spawns an audio-output process and a persistent native process per
loaded track. Command parsing/display work, MIDI ports, Link, sequencing, and
session-file I/O remain in Python. Each track's C++ render thread owns its
instrument and insert effects; the C++ PortAudio callback owns mixing and
master FX. Neither rendering path calls Python or acquires the GIL. The callback
never waits for track rendering, command responses, display work, or filesystem
operations. Python API entry points constructing `VcpiCore` must use the usual
`if __name__ == "__main__":` spawn guard.

Use the selector printed by `audio input` or `audio output`. Quote names with spaces. The list
includes the backend and channel capacity. Use `backend::name` to distinguish
matching names across backends. If a selector is ambiguous, vcpi does not guess.
Discovery refreshes these lists without stopping playback.

Channel numbers start at **1 on each endpoint**, and their order determines left
and right. An interface with four output channels can carry both routes:

```text
set master .out "Studio Interface" 1 2
set cue .out "Studio Interface" 3 4
```

The two channels of a route must be distinct, and output routes on the same endpoint
must not overlap. On one endpoint, the routes share a multichannel stream.
On different endpoints, they use separate outputs. A change that needs a
different stream configuration may briefly interrupt playback.

An output named `default` on ALSA is a system alias, not a physical socket.
Use the actual hardware endpoint when selecting multiple output pairs.

### Direct outputs on a mixer

Numbered tracks can send their post-insert signal to their own stereo pair,
before track EQ and fader. Track mute and solo affect the internal mix, not
the direct signal. The normal track path still feeds the internal master bus.
Removing the master hardware route does not stop working direct outputs.

On the Xone:96, for example, USB playback pairs 1–2 and 3–4 go to mixer
strips 1 and 2. Use the actual selector printed by `audio output` and select
the corresponding USB source on the physical strips:

```text
set 1 .out "XONE 96 USB 1" 1 2
set 2 .out "XONE 96 USB 1" 3 4
set master .out off
```

`show audio` reports whether a saved assignment is active or waiting. Direct
outs and the hardware master can coexist, but avoid putting both into the
same physical mix unless you want to hear the track twice.

### Hardware inputs to VCV and Pd

`.in` feeds the main audio input bus of the track's VCV or Pd source plugin.
The patch has to use that input. There is no dry monitor path: only the
plugin's **output** can reach the track inserts, EQ, fader, master, or direct out.
On an empty track or a source with no compatible audio input, the assignment
is saved but does not open capture.

```text
audio input
set 1 .in "XONE 96 USB 1" 9 10
get 1 .in
show audio
```

Capture requires the daemon's graph sample rate. When capture and playback use
the same endpoint, they share one full-duplex stream and opening or changing
capture may briefly reopen playback. On separate devices, capture is buffered
to account for clock drift. The same capture pair can feed more than one track.

On the Xone:96, capture pairs 9–10 and 11–12 carry mixer sends (11–12 can
instead carry the master mix). Avoid feeding a patch's output back into the
same mixer bus being captured unless you want a feedback loop.

### Headphone preview on the Xone:K2

Choose the Pi DAC as **master** and the K2's USB **audio** output (not its MIDI
port) for cue. Replace these example names with the selectors in your list:

```text
audio output
set master .out "Pi DAC" 1 2
set cue .out "Xone:K2" 1 2
set cue .level 0.05
focus 2
```

Plug headphones into the K2's front jack: preview uses USB playback **1–2**;
the rear RCA pair **3–4** stays silent. Start with a low software cue level.

Opening the cue uses the current level and mix. With no saved settings, the
level starts at **0.1** and the mix is focused cue only. Preview follows focus
across all tracks. The cue side hears the stereo track after inserts and EQ but before trim, fader, mute and solo. The
master side hears the finished master output, including master FX and gain.
Mixing the two in headphones never changes the house mix. An empty focused
track contributes silence.

On the K2 red layer, tap **P** (the bottom-right pad) to latch **Phones Shift**
or hold P temporarily. Its red LED lights while active if MIDI output is open.
Turn the **lower-left encoder** for volume and the **lower-right encoder** for
cue/master blend. Neither encoder press does anything. P takes priority over
Encoder Shift (**L**); unlatching or releasing P returns to the previous mode.
It doesn't turn preview on or off. Strip focus LEDs flash individually for
strip clipping; if the master clips, all four flash together instead.

`set cue .enabled off` silences headphones without closing the device;
`set cue .enabled on` resumes preview. `set cue .out off` releases and forgets
the device but keeps the cue level and mix.

Sessions save the cue endpoint and its channel pair, whether preview was armed,
the level, and the mix. A saved cue can reopen without a master route and stays
silent if it was saved with `set cue .enabled off`. The daemon scans about every two
seconds while a configured output is missing and retries its saved channel
pair. For ALSA hardware names such as `USB Audio (hw:2,0)`, the card number
can change across boots. A saved route matches by the label and PCM device
number (the second number) only if the match is unique. `set <target> .out off`
cancels retries for that route. If the label changed, the
match is ambiguous, or the channels conflict, run `audio output` and select
the intended endpoint and channels.

### Diagnosing a running but silent engine

For a quick check at the terminal, open [F11 Signal Check](startup.md#signal-check).
It shows cached route status and live master-send and master-mix peaks without
querying the audio owner. For transport counters and pre-mixer diagnostics,
open [F2 → Audio Diagnostics](startup.md#audio-diagnostics) or run `show audio`.

`show audio` reads native engine/track transport counters and cached track
metadata through the audio owner's control channel. It does not inspect plugins,
refresh the device catalog, or stop rendering. The output includes the selected
output index/name/backend, running state, master gain, callback errors/underruns,
output and track realtime scheduling, and each loaded track's gain, mute/solo
state, worker failure, missing blocks, and:

- **MIDI sent / consumed / pending:** messages published to that track's native
  MIDI FIFO, messages dequeued by its renderer, and messages still queued.
  Consumption establishes delivery to the renderer, not that the instrument
  accepted the note or produced sound.
- **Track audio peak:** highest absolute rendered sample after track inserts,
  before mixer gain/mute/solo.
- **Primary output peak:** highest absolute final sample submitted to the primary
  device's callback buffer. It includes the output pairs on that device, not
  outputs on separate devices. It does not measure what the speakers play.

Long worker errors are shortened in status and diagnostics, preserving both
the opening context and the final cause.

Peaks are **cumulative high-water marks**, not current meters: the output peak
is retained since audio-owner creation, and each track peak since that track's
transport was created. A short test note remains visible after its note-off.
Stopping/restarting audio or changing gain does not reset them. Replacing a track
starts that track's peak anew; restarting the daemon creates a new output owner.
An already nonzero peak cannot prove that a later note produced sound, and an
unchanged peak may simply mean that the later signal was quieter.

For a concrete test, use an already loaded instrument track and take before/after
snapshots (replace `1` with its track number):

```text
buhl> show audio
buhl> note 1 60 --velocity 100 --duration-ms 1000
# Wait at least a second for the note and note-off to reach the renderer.
buhl> show audio
```

Compare the MIDI counters and inspect the signal chain in order:

1. If output is not running or a worker failure is reported, address that
   failure first. Zero render errors alone do not establish an audible signal.
2. If that track's sent count does not advance, the test did not reach its native
   MIDI FIFO. If sent advances but consumed does not catch up and pending
   remains nonzero, delivery is stalled before the track renderer.
3. If consumed advances but the track peak is still zero, the rendered track has
   not produced a nonzero sample during its lifetime. Inspect the instrument's
   preset/note range and track insert chain; correct MIDI delivery is not enough.
4. If the track peak is nonzero but output peak is still zero, inspect track gain,
   mute, other tracks' solo flags, master gain, and master FX. A solo on another
   track can exclude this track even when its own `solo` flag is false.
5. If output peak is nonzero but playback remains inaudible, native output has
   produced signal at some point. Check the displayed selected device against
   the intended speakers/headphones, then macOS/device volume, output routing,
   and physical connections. This result does not certify the current note or
   hardware playback.

When reporting silence, include both `show audio` snapshots and the exact
test-note command. If old peaks obscure a fresh test, use a newly loaded track
for its peak, or restart the daemon to reset the output owner's peak.


All track audio uses preallocated shared-memory stereo buffers with sequence
tags and nonblocking ownership checks. Each callback consumes the previous
track block and requests the next; this adds **one block** to note-to-sound
latency: **512 samples / 11.610 ms** at the defaults, in addition to backend and
plugin latency. The three handoff cells do not add three blocks of latency.
An unavailable/late block silences only that track for that block and increments
its missing-block counter; old blocks are never replayed. Muted and solo-excluded
tracks still render so MIDI note-offs and plugin tails advance. Gain/mix
and event storage are preallocated. Processes increase memory/scheduling cost;
native rendering removes interpreter contention but does not guarantee hard
real-time behavior from the OS, device backend, or third-party plugins.

Native output controls use a bounded 128-entry FIFO. Each track has a fixed
4096-message MIDI FIFO with a maximum encoded message size of 1024 bytes.
MIDI order and note-offs are preserved even when late audio jobs are skipped.
Heavy traffic can increase rendering/control latency. Global ingress saturation
explicitly stops the output owner; track MIDI overflow or oversized messages
explicitly fail only that track. Events for a retired generation cannot affect
its replacement.

Instrument/Cardinal/plugdata loads initialize and warm a new track process while
existing tracks continue playing. A ready replacement switches at a callback
boundary; only then is the old process retired. Failed loading leaves the old
source playing. Removal stops only that track. Insert edits and parameter
inspection/setters use native plugin ownership and may briefly interrupt that
track, not the output stream or other tracks. Failed chain construction/warmup
retains the previous chain. Master-chain edits and native master metadata capture
still pause the output stream. Restoration deliberately stays paused until
complete. If reopening fails, audio remains stopped; failed native teardown is
terminal when callback quiescence cannot be established.

For persistent underruns, restart the daemon with `./vcpid --buffer-size 1024` (or
`2048`), reconnect, and reopen your master route if it wasn't restored. Larger
buffers provide more scheduling headroom at the cost of note-to-sound latency.

### Audio benchmarking

Start the daemon, load your usual session, start audio, and run the benchmark
from a second terminal using the Python environment where vcpi is installed:

```bash
python -m vcpi.benchmark --output baseline.json
```

The defaults allow 30 seconds of warmup, then measure for 300 seconds with
one-second CPU sampling intervals. For a shorter run or a non-default socket:

```bash
python -m vcpi.benchmark --socket /tmp/my-vcpi.sock \
  --warmup 5 --duration 60 --interval 1 --output baseline.json
```

The benchmark observes an already-running workload; it does not load patches,
generate notes, or change polling/scheduling. Keep the audio device, sample rate,
buffer size, track/effect setup, musical pattern, logging level, and background
load the same between runs. Measure on the target hardware. Repeat each version
several times before drawing conclusions.

When master effects are loaded, the daemon defers periodic session saves until
the benchmark stops or disconnects; those saves would otherwise pause audio.
Any overdue save runs when the connection releases timing. Save important
changes before starting a benchmark.

The console summary and optional JSON report include:

- **CPU:** daemon and descendant process CPU, counted once per process;
  100% means one fully occupied core. The separate benchmark client is excluded.
  The summary also lists whole-window contributions for the daemon, audio-output
  process, each track worker, and other observed descendants. JSON process rows
  retain PID and OS creation time, so reused PIDs are not merged. Each contribution
  uses the full measurement-window duration, not an average of interval percentages.
  Process churn or inaccessible CPU readings make the CPU measurement incomplete;
  partial process totals are marked incomplete and retain observed contributions.
- **Audio counters:** increases during the measurement window, not lifetime
  totals, including callbacks, underruns, render errors, deadline misses, and
  per-track missing blocks. A missing block silences that track even when output
  underruns remain zero.
- **Request-to-render delay:** time from publishing a track's audio request to
  starting its DSP. This includes notification/scheduling delay, ownership contention,
  and MIDI collection; it is not a pure OS wakeup-latency measurement.
- **Render elapsed:** wall-clock duration of processing the track instrument and
  inserts, including time the renderer is descheduled or blocked during DSP,
  excluding publication of its completed audio block.
- **Render CPU:** user plus system CPU time consumed by that same renderer
  thread around DSP, measured with `CLOCK_THREAD_CPUTIME_ID`. It excludes time
  asleep/descheduled, other threads' work, deck read-ahead, and notification or
  bookkeeping outside DSP. This is distinct from whole-process CPU percentages.
- **Elapsed-minus-CPU:** mean elapsed duration minus mean renderer CPU duration.
  A large gap suggests non-running time inside the measured interval, which can
  include plugin blocking as well as scheduling delays. It is not a direct
  measurement of scheduler latency, core placement, or CPU frequency.

Timing is disabled normally and enabled only for the benchmark connection.
Stopping the benchmark or disconnecting releases it; concurrent benchmarks are
not allowed. Timing uses fixed-size native histograms, monotonic wall timestamps,
and thread CPU timestamps without audio-thread logging or allocation. CPU timing
adds two thread-clock reads per measured render; the elapsed interval includes
those reads. Instrumentation itself adds overhead, so compare runs with the same
measurement settings. CPU-clock failures invalidate the measurement rather than
being reported as zero CPU; rendering continues normally.

Timing means are calculated from duration sums; p50/p95/p99 are approximate
**upper bounds** from power-of-two nanosecond histogram buckets, not exact
percentiles. Only requests actually rendered produce timing samples: skipped
requests are not represented by a latency sample. Read missing-block counters
alongside timing, never in isolation.

The independent wall/CPU clocks have platform-dependent resolution, so a small
negative elapsed-minus-CPU value can reflect clock quantization and is not clamped.
Both duration distributions are reported separately; subtracting their percentile
bounds does not produce a percentile of non-running time.

JSON reports use schema version `3`: whole-window process CPU rows are in
`aggregate.cpu.processes`, and each track's native `wakeup_mode` appears in
baseline/end snapshots and interval/aggregate audio rows. Renderer CPU
sums/histograms and the signed `render_wall_minus_cpu_mean_ns` diagnostic remain.
Restart the daemon through `./vcpid` after updating to rebuild the native engine;
the benchmark rejects a daemon without CPU timing or explicit wakeup-mode support.

Runs with stopped/replaced audio, changed track identities/configuration, worker
failures, or unusable timing snapshots are rejected rather than presented as
comparable results. Avoid editing the session during a run. The client keeps its
waits outside the daemon, so other CLI commands and playback can continue.

`VALID` means the measurement is usable, not that playback was dropout-free;
nonzero missing blocks or underruns remain reliability problems to investigate.

Prefer lower CPU or shorter timing tails only if audio reliability does not
regress. Synthetic/null outputs can exercise reporting but do not establish
real-device latency, dropout performance, or suitability for live playback.

#### Comparing polling and notifications

`VCPI_TRACK_WAKEUP=poll` is the default on Linux and macOS. Track workers check
for work and sleep for 100 microseconds when idle. `VCPI_TRACK_WAKEUP=notify`
instead blocks on shared futexes (Linux) or Mach semaphores (macOS). Polling
transports do not create or signal native wakeup objects, including the macOS
semaphore broker. Only `notify` and `poll` are accepted.

An exported `VCPI_TRACK_WAKEUP=notify` still overrides the default. Use
`unset VCPI_TRACK_WAKEUP` before a normal launch to clear an earlier override.

This switch changes only worker wakeups: both modes use the same optimized sinc
renderer, realtime scheduling requests, MIDI handling, and one-block buffering.
Polling reproduces the idle-wait approach on the current engine, not the entire
historical implementation. It is a diagnostic comparison, not an assumed CPU
or latency improvement.

Use `shutdown` in the vcpi CLI before changing modes, then start the first run:

```bash
VCPI_TRACK_WAKEUP=notify VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

Play the usual session and run in another terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output wakeup-notify.json
```

Use `shutdown` again, restart with polling, and replay the same workload:

```bash
VCPI_TRACK_WAKEUP=poll VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

In the other terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output wakeup-poll.json
```

Both measurements keep the default 30-second warmup. Keep power source, Low
Power Mode, device, sample rate, buffer size, musical pattern, effects, logging,
and background load fixed. Then repeat the notification run to check for
order-dependent drift; repeat both modes before concluding that a difference
is reproducible. The realtime setting is ignored on Linux, where FIFO requests
are unchanged.

Every track summary must show the intended `wakeup mode` and matching scheduling
requests. Compare total and per-process CPU, render CPU, request-to-render tails,
and missing blocks/underruns together. Wakeup modes are chosen when the output
owner creates each transport; joining renderers obey its shared mode, not their
own environment. Restart the whole daemon between runs. The switch is not saved
in sessions, and changing a track's reported mode during measurement invalidates
the run. To return to normal operation, restart without `VCPI_TRACK_WAKEUP` or
set it explicitly to `poll`.

#### Comparing macOS renderer scheduling

`VCPI_MACOS_TRACK_REALTIME` is a macOS-only startup setting: `1` (the default)
requests the existing time-constraint policy; `0` skips that request and leaves
each new renderer thread's OS scheduling unchanged. It does not change Mach
semaphore wakeups, DSP, CoreAudio scheduling, Linux FIFO requests, or session
files. Only `0` and `1` are accepted on macOS.

Shut down the current daemon with `shutdown`, then start the enabled run:

```bash
VCPI_MACOS_TRACK_REALTIME=1 ./vcpid
```

Load/play your usual session and, in another terminal, measure it:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output realtime-on.json
```

Use `shutdown` again (not `quit`), restart with promotion disabled, and replay the
same session/pattern at the same buffer size and sample rate:

```bash
VCPI_MACOS_TRACK_REALTIME=0 ./vcpid
```

In the other terminal:

```bash
.venv/bin/python -m vcpi.benchmark --duration 60 --output realtime-off.json
```

Both runs retain the default 30-second warmup. Keep power source, Low Power Mode,
background load, effects, and musical workload fixed. The setting is read when a
renderer is constructed; it does not change existing workers and is not saved in
the session. Restart the whole daemon between modes so all spawned workers
inherit the intended environment.

Each benchmark track now prints its scheduling state and includes its native
`realtime` diagnostics in the aggregate and interval JSON rows. Check for
`configured` in the enabled run and `disabled` in the disabled run. If enabled
reports `denied`, that run did not obtain the requested policy. `configured`
still reports only startup acceptance, not a continuously verified live policy.
Changing the requested policy during a measurement invalidates that run.
Compare CPU and render timing together with missing blocks/underruns; neither
mode is assumed faster or more reliable.

### Selective realtime scheduling

On Linux, native rendering attempts `SCHED_FIFO` priority **20** for the output
callback thread and **10** for each track DSP thread by default. Promotion is
attempted once per render-thread lifetime: at the output's first actual callback
after stream startup, and at track-runner startup. Python and process-control
threads retain normal `SCHED_OTHER` scheduling; process isolation is unchanged.

On macOS, each native track DSP thread requests Mach
`THREAD_TIME_CONSTRAINT_POLICY` once at track-runner startup. Diagnostics call
this policy `THREAD_TIME_CONSTRAINT`, not FIFO: it has no numeric FIFO priority.
The period and constraint are one audio block (`buffer_size / sample_rate`),
with a nominal computation budget of half that period and preemption enabled.
The output callback remains **CoreAudio-managed**;
vcpi does not change its scheduling policy. Python and process-control threads
are not promoted.

For a controlled macOS comparison, set `VCPI_MACOS_TRACK_REALTIME=0` before
starting the daemon to skip track promotion. Diagnostics report `disabled`,
`policy=unchanged`, and `requested_policy=none`, not FIFO or a claimed live policy.
Omitting the setting or setting it to `1` preserves the usual startup request.

There is no whole-daemon realtime-priority flag. Other platforms report
`unsupported` and change no scheduling policy. Build the extension on each
platform as described in `README.md`.

`status` displays cached output/track scheduling health, without RPC to native
owners. `show audio` requests fresh native stats through the control
channel. On Linux, live OS policy/priority queries happen on the control side,
not in the render callback. Both commands show the scheduling state, policy,
requested policy, native thread ID (TID), and any platform-specific error;
Linux also shows actual/requested FIFO priority. On macOS, track diagnostics
report the **startup request result**, not a live-policy query. `configured`
means Mach accepted the request at startup; the kernel can subsequently demote
the thread, so this state does not establish continued realtime scheduling.

| State | Meaning |
|---|---|
| `inactive` | No output stream or track runner is active; TID is 0. The requested policy is still shown. |
| `pending` | Scheduling setup has not completed; on Linux output, the first callback has not attempted promotion yet. |
| `active` | Linux: the live thread has `SCHED_FIFO` at exactly the requested priority. |
| `configured` | macOS track: Mach accepted the time-constraint request at startup; continued live policy is not monitored. |
| `disabled` | macOS track: promotion was explicitly skipped; vcpi leaves OS scheduling unchanged. |
| `backend-managed` | macOS output: the stream is started and scheduling is managed by CoreAudio, not changed or verified by vcpi. |
| `denied` | The initial scheduling request failed. Linux reports actual policy/priority and errno; macOS reports the Mach error code and message. Rendering continues. |
| `degraded` | Linux: promotion succeeded initially, but the live policy/priority no longer matches the request. |
| `unavailable` | Scheduling information for the live thread is unavailable. |
| `unsupported` | Selective scheduling is supported on Linux and macOS, not this platform. |

An output stop resets scheduling health to `inactive`; restarting attempts
Linux promotion again on the new callback thread, or reports `backend-managed`
for CoreAudio. Track scheduling health remains associated with that track's
runner lifetime even while output is stopped. `denied` is nonterminal:
rendering continues without the requested policy. On Linux this is commonly
`SCHED_OTHER priority 0`, with e.g. `errno=1 (Operation not permitted)`.
Check the reported result rather than assuming requested priority means success.

Native `Engine.stats()` and `Transport.stats()` expose a `realtime` dictionary
with `state`, `policy`, `priority`, `requested_policy`, `requested_priority`,
`error` (integer code, 0 on success), `error_domain`, `error_message`, and
`thread_id`. Linux uses `requested_policy=SCHED_FIFO`, `error_domain=errno`,
actual/requested numeric priorities, and the native Linux TID. macOS tracks use
`policy=requested_policy=THREAD_TIME_CONSTRAINT`, priority fields of 0 (not FIFO
priorities), `error_domain=mach`, a Mach `kern_return_t` error and its
`mach_error_string` message, and the 64-bit native pthread thread ID. CoreAudio
output uses `policy=requested_policy=CoreAudio`, priority fields of 0, error 0
and TID 0: those values do not describe its actual callback scheduling policy.
Before track startup, TID is 0.
When macOS track promotion is disabled, policy is `unchanged`, requested policy
and error domain are `none`, priority/error fields are 0, and the renderer's
native TID is still reported.
The control facade carries output health as `RemoteAudioEngine.output_realtime`
and track health as `InstrumentTrack.worker_realtime` in initial state and through
its existing periodic update channel.

Linux permission must be configured separately from promotion. The supplied
[Pi service](../rpi-build/README.md#selective-realtime-scheduling) grants a finite
`LimitRTPRIO=20` allowance inherited by children while still running as `pi`;
it does not set a default FIFO policy or add `CAP_SYS_NICE`. An SSH/login shell
does not inherit the service's allowance, so manual startup may report `denied`;
inspect the shell's limit with `ulimit -r`. Do not run the whole daemon under
`chrt` or as root to bypass this distinction.

Realtime promotion does **not** change buffers or the one-block track handoff
latency. Track-worker wakeups use the event-driven mechanism below independently
of scheduling policy. Neither change guarantees dropout-free audio or that
overloaded plugins, device backends, or the OS meet
deadlines. Under desktop CPU contention, a track renderer can miss its handoff
even when the output callback runs on time: the callback mixes silence for that
track and increments its missing-block counter. Callback underruns instead
reflect the output backend running short of audio; zero underruns do not mean
that every track block arrived. Measure callback timing, underruns, and missing
track blocks separately before tuning. Global realtime promotion, memory locking,
affinity, governor changes, and kernel tuning are not enabled by these features.

### Event-driven track wakeups

Native track workers wait for notifications rather than checking for requests
every 100 microseconds. Linux uses a process-shared futex; macOS uses a Mach
semaphore with its send right transferred separately into each spawned process.
Notification setup happens before rendering, not in the audio callback.

The callback publishes a request and signals the worker without waiting for it
to finish. Notifications coalesce: a busy worker renders the latest available
request rather than accumulating an unbounded queue of wakeups. A notification
published before the worker begins waiting remains pending. Barriers, native
track-control completion, and shutdown also wake the worker, including when
audio output is stopped. Control-thread waits and deck read-ahead are separate
from this worker-request mechanism.

On macOS, each transport's creator has a control-only Mach rendezvous thread;
spawned workers import their own semaphore send rights through a UUID-named
bootstrap endpoint. The processes must share an accessible bootstrap namespace
with permission to register/resolve that endpoint. Setup errors are reported;
there is no polling fallback. Rendezvous ports and semaphore rights are released
when their transports are retired. Cleanup decrements the owned receive/send
references explicitly rather than using deprecated blanket port destruction.

Restart the daemon through `./vcpid` after updating so the native engine rebuilds
and all audio processes use the new transport layout. Existing session files and
one-block audio latency are unchanged. Use the same session and
`python -m vcpi.benchmark --output event-driven.json` to compare against a saved
polling baseline; changing the wakeup mechanism alone establishes no performance
or reliability improvement.
