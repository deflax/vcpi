"""Terminal panels and navigation shared with the command prompt."""

VIOLACEA_VIOLET = "#8404D9"
DVAISKA_GREEN = "#00C600"
BANGFACE_YELLOW = "#FFE037"


_SETUP = ("#000000", BANGFACE_YELLOW)
_PERFORMANCE = ("#000000", DVAISKA_GREEN)
_OCCASIONAL = ("#FFFFFF", VIOLACEA_VIOLET)

# Key, compact label, and badge colors (foreground, background).
PANEL_SHORTCUTS = (
    ("f1", "Command", _SETUP),
    ("f2", "Audio", _SETUP),
    ("f3", "MIDI", _SETUP),
    ("f4", "Tracks", _SETUP),
    ("f5", "Mixer", _PERFORMANCE),
    ("f6", "Params", _PERFORMANCE),
    ("f7", "Decks", _PERFORMANCE),
    ("f8", "Loops", _PERFORMANCE),
    ("f9", "Clock", _OCCASIONAL),
    ("f10", "Sequencer", _OCCASIONAL),
    ("f11", "Signal", _OCCASIONAL),
    ("f12", "Sessions", _OCCASIONAL),
)
