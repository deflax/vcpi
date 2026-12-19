"""Browse live sequence banks and apply one revision-checked edit at a time."""

import json
from typing import TYPE_CHECKING

from vcpi.sequencer import NUM_SEQ_BANKS, SequenceBank

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

SEQUENCER_PANEL_REQUEST = "\x02sequencer"
_VIEW = {"bank"}
_EDIT = _VIEW | {"revision", "action"}
_VALUE = _EDIT | {"value"}


def sequencer_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    sequencer = host.sequencer
    if request == {}:
        return sequencer.playback_view(0)
    if not isinstance(request, dict) or request.keys() not in (_VIEW, _EDIT, _VALUE):
        raise ValueError("Expected a bank, with revision and action when editing.")
    number = request["bank"]
    if type(number) is not int or not 1 <= number <= NUM_SEQ_BANKS:
        raise ValueError(f"Bank must be 1-{NUM_SEQ_BANKS}.")
    index = number - 1
    if request.keys() == _VIEW:
        return sequencer.playback_view(index)

    bank = sequencer.bank_for_edit(index, request["revision"])
    action, value = request["action"], request.get("value")
    if action == "notes" and isinstance(value, str):
        names = value.split()
        if not names:
            raise ValueError("Enter note names or use Clear to empty the bank.")
        sequencer.set_bank(index, names, velocity=bank.velocity if bank is not None else SequenceBank.velocity)
        message = f"Bank {number} updated."
    elif action == "link" and type(value) is int:
        if not 1 <= value <= len(host.engine.tracks):
            raise ValueError("Invalid track number.")
        sequencer.link(index, value - 1)
        message = f"Bank {number} linked to track {value}."
    elif action == "unlink" and request.keys() == _EDIT:
        sequencer.detach_bank(index)
        message = f"Bank {number} unlinked."
    elif action == "clear" and request.keys() == _EDIT:
        sequencer.clear_bank(index)
        message = f"Bank {number} cleared."
    else:
        raise ValueError("Invalid sequencer action or value.")
    result = sequencer.playback_view(index)
    result["message"] = message
    return result
