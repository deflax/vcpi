"""Entry point and argument parsing for vcpi.

Subcommands
-----------
serve   Run the host as a headless daemon with a Unix socket interface.
cli     Connect to a running server and open an interactive session.
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import signal
import sys
from typing import TYPE_CHECKING

from vcpi.logging_setup import configure_logging
from vcpi.link import validate_bpm
from vcpi.paths import DEFAULT_SOCK_PATH, config_dir
from vcpi.native_output import native_output

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


logger = logging.getLogger(__name__)


# -- shared helpers ----------------------------------------------------------

def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _nonnegative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return number


def _device_selector(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("endpoint name must not be empty")
    return value


def _add_host_args(parser: argparse.ArgumentParser):
    """Add grouped startup settings; None means preserve restored state."""
    audio = parser.add_argument_group("Audio setup")
    audio.add_argument("--sample-rate", type=_positive_int, default=44100,
                       metavar="HZ", help="Startup sample rate in Hz (default: 44100)")
    audio.add_argument("--buffer-size", type=_positive_int, default=512,
                       metavar="FRAMES", help="Startup buffer size in frames (default: 512)")
    audio.add_argument("--output", type=_device_selector, metavar="ENDPOINT",
                       help="Open master channels 1 and 2 on this exact audio output name "
                            "(default: restore saved master route)")

    tempo = parser.add_argument_group(
        "Tempo and synchronization",
        "Omitted Link options preserve saved state (default: disabled).")
    tempo.add_argument("--bpm", type=validate_bpm, metavar="BPM",
                       help="Positive finite beats/minute (default: saved tempo or 120)")
    link = tempo.add_mutually_exclusive_group()
    link.add_argument("--link", dest="link", action="store_true",
                      help="Enable Ableton Link, overriding saved state")
    link.add_argument("--no-link", dest="link", action="store_false",
                      help="Disable Ableton Link, overriding saved state")
    parser.set_defaults(link=None)
    tempo.add_argument("--clock-source", choices=("auto", "internal", "link", "beatstep"),
                       help="Timing authority (default: saved selection or auto)")

    midi = parser.add_argument_group("MIDI connections (exact endpoint names)")
    midi.add_argument("--midi-input", nargs="+", action="extend", type=_device_selector,
                      metavar="NAME",
                      help="Open one or more MIDI inputs; repeat to accumulate. "
                           "Replaces saved inputs when supplied (default: saved inputs or none)")
    midi.add_argument("--midimix-input", type=_device_selector, metavar="NAME",
                      help="MIDI Mix input (default: saved connection)")
    midi.add_argument("--midimix-output", type=_device_selector, metavar="NAME",
                      help="MIDI Mix LED-feedback output (default: saved connection)")
    midi.add_argument("--beatstep-input", type=_device_selector, metavar="NAME",
                      help="BeatStep Pro input (default: saved connection or automatic discovery)")

    session = parser.add_argument_group("Session restoration")
    session.add_argument("--session", metavar="PATH",
                         help="Session file (default: ~/.config/vcpi/session.json)")
    session.add_argument("--autosave-interval", type=_nonnegative_int, default=60, metavar="SECONDS",
                         help="Time between automatic session saves (default: %(default)s; 0 disables periodic saves)")
    session.add_argument("--no-restore", action="store_true",
                         help="Skip saved setup; use defaults and explicit options")


def _boot_host(args) -> "VcpiCore":
    """Create a VcpiCore from parsed arguments and optionally restore state."""
    from vcpi.host import VcpiCore

    host = VcpiCore(sample_rate=args.sample_rate, buffer_size=args.buffer_size,
                    session_path=args.session)
    try:
        overridden = {
            name for name in (
                "bpm", "link", "clock_source", "midi_input", "midimix_input",
                "midimix_output", "beatstep_input", "output"
            ) if getattr(args, name) is not None
        }
        if args.bpm is not None:
            host.timeline.bpm = args.bpm
        if args.clock_source is not None:
            host.timeline.select_source(args.clock_source)
        if not args.no_restore:
            try:
                with host.midi.reserve_startup_inputs(args.midi_input, args.midimix_input, args.beatstep_input):
                    host.restore_session(skip_settings=overridden)
            except Exception as e:
                logger.warning("session restore failed: %s", e)

        if args.output is not None:
            for error in host.outputs.resume(master_override=args.output):
                logger.warning("audio startup: %s", error)
        if args.link is not None:
            try:
                if args.link:
                    host.start_link()
                else:
                    host.stop_link()
            except Exception as e:
                logger.warning("link startup failed: %s", e)

        if args.midi_input is not None:
            for port in host.midi.select_inputs(args.midi_input):
                try:
                    host.midi.open_input(port)
                except Exception as e:
                    logger.warning("MIDI input startup failed for '%s': %s", port, e)

        if args.midimix_input is not None:
            host.midi.preferred_midimix_ports["input"] = args.midimix_input
            try:
                host.midi.open_mixer("input", args.midimix_input)
            except Exception as e:
                logger.warning("MIDI Mix startup failed: %s", e)

        if args.midimix_output is not None:
            host.midi.preferred_midimix_ports["output"] = args.midimix_output
            try:
                host.midi.open_mixer("output", args.midimix_output)
            except Exception as e:
                logger.warning("MIDI Mix OUT startup failed: %s", e)

        if args.beatstep_input is not None:
            try:
                host.midi.open_beatstep(args.beatstep_input)
            except Exception as e:
                host.midi.defer_beatstep(args.beatstep_input)
                logger.warning("BeatStep Pro startup failed: %s", e)
        host.midi.enable_discovery()
        # Startup controls and restored focus must not replace the first Overview.
        host.screen_pages.enable_follow()

        return host
    except BaseException:
        try:
            host.shutdown(save=False)
        except BaseException:
            logger.exception("startup cleanup failed")
        raise


# -- subcommand handlers -----------------------------------------------------

def _cmd_serve(args):
    """Run the host as a headless server."""
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    # Keep the file in place: all launches must lock the same inode.
    with (directory / "server.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Error: vcpi server is already running for this user. "
                     "Connect with vcpi (use --socket if needed).")

        from vcpi.presentation.banner import STARTUP_BANNER
        from vcpi.presentation.turing_smart_screen import startup_screen
        from vcpi.server import run_server

        print(f"\n{STARTUP_BANNER}\n", flush=True)

        with native_output("daemon"):
            level = configure_logging()
            logger.info("vcpi server starting (log level: %s)", logging.getLevelName(level))

            # Install before booting: unwind active RPCs instead of re-entering their
            # locks from a signal handler. Resource cleanup happens in finally blocks.
            def interrupt(signum, frame):
                del signum, frame
                raise SystemExit(0)

            signal.signal(signal.SIGINT, interrupt)
            signal.signal(signal.SIGTERM, interrupt)

            with startup_screen() as show_dashboard:
                host = None
                try:
                    host = _boot_host(args)
                    show_dashboard(host)
                    host.outputs.start_recovery()
                    run_server(host, args.socket, autosave_interval=args.autosave_interval)
                finally:
                    if host is not None:
                        # The server checkpoints on a running daemon's shutdown.
                        # If startup never reached it, only release resources.
                        host.shutdown(save=False)


def _cmd_cli(args):
    """Connect to a running server."""
    if args.tui:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit("Error: --tui requires an interactive terminal.")
        try:
            from vcpi.tui import run as connect
        except ModuleNotFoundError as exc:
            if exc.name != "textual":
                raise
            sys.exit("Error: install the TUI with `.venv/bin/python -m pip install -e '.[tui]'`.")
    else:
        from vcpi.client import connect

    # The launcher protects imports from a Pi checkout switch. An idle
    # interactive client must not keep the updater out after startup.
    lease = getattr(sys.modules["__main__"], "_vcpi_deployment_lock", None)
    if lease is not None:
        lease.close()

    connect(args.socket)


# -- main --------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="vcpi - Native VST3 Host + Ableton Link", allow_abbrev=False)
    sub = ap.add_subparsers(dest="command")

    # -- serve ---------------------------------------------------------------
    sp_serve = sub.add_parser(
        "serve",
        help="Run headless with a Unix socket control interface",
        description="Restore the host setup, reopen saved audio output, and serve commands.",
        epilog="Explicit options override saved settings; omitted options preserve them. "
               "Sample rate and buffer size are startup-only, never restored. "
               "Use audio output to list endpoints, then set master .out or set cue .out to open one. "
               "Quote device names or paths containing spaces.",
        allow_abbrev=False)
    _add_host_args(sp_serve)
    sp_serve.add_argument(
        "--socket", default=None, metavar="PATH",
        help=f"Unix socket path (default: {DEFAULT_SOCK_PATH})")
    sp_serve.set_defaults(func=_cmd_serve)

    # -- cli -----------------------------------------------------------------
    sp_cli = sub.add_parser(
        "cli",
        help="Connect to a running vcpi server",
        description="Open an interactive command session with a running vcpi server.",
        epilog="Type help for commands; shutdown stops the server; quit disconnects.",
        allow_abbrev=False)
    sp_cli.add_argument(
        "--socket", default=None, metavar="PATH",
        help=f"Unix socket path (default: {DEFAULT_SOCK_PATH})")
    sp_cli.add_argument("--tui", action="store_true", help="Open the terminal dashboard and prompt (requires the tui extra)")
    sp_cli.set_defaults(func=_cmd_cli)
    return ap


def main():
    ap = _build_parser()

    args = ap.parse_args()
    if args.command is None:
        ap.error("a command is required: serve or cli")
    args.func(args)


if __name__ == "__main__":
    main()
