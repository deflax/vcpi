"""PortAudio endpoint identities and ordered, device-local output pairs."""

import re
from collections import Counter
from dataclasses import dataclass


_ALSA_HW_NAME = re.compile(r'(.+) \(hw:[0-9]+,([0-9]+)\)')


def _alsa_hardware_identity(name):
    """PortAudio's ALSA hardware label and PCM device number, without the card index."""
    match = _ALSA_HW_NAME.fullmatch(name)
    return match.groups() if match else None


def channel_pair(values):
    if (not isinstance(values, (tuple, list)) or len(values) != 2
            or any(type(channel) is not int or channel < 1 for channel in values)
            or values[0] == values[1]):
        raise ValueError('channels must be two distinct positive integers (left, right)')
    return tuple(values)


@dataclass(frozen=True)
class AudioRoute:
    name: str
    hostapi_name: str
    channels: tuple[int, int] = (1, 2)
    delay_ms: float = 0.0

    def __post_init__(self):
        if type(self.delay_ms) not in (int, float) or not 0 <= self.delay_ms <= 1000:
            raise ValueError('output delay_ms must be a number between 0 and 1000')

    @property
    def endpoint(self):
        return {'name': self.name, 'hostapi_name': self.hostapi_name}

    def saved(self):
        value = {**self.endpoint, 'channels': list(self.channels)}
        if self.delay_ms:
            value['delay_ms'] = self.delay_ms
        return value

    def shares_device(self, other):
        return self.name == other.name and self.hostapi_name == other.hostapi_name

    def ambiguous_with(self, other):
        """Distinct saved ALSA cards that cannot be told apart after renumbering."""
        if self.hostapi_name != 'ALSA' or other.hostapi_name != 'ALSA' or self.name == other.name:
            return False
        identity = _alsa_hardware_identity(self.name)
        return identity is not None and identity == _alsa_hardware_identity(other.name)

    def conflicts(self, other):
        return (self.shares_device(other) and
                (self.channels[0] in other.channels or self.channels[1] in other.channels))

    @classmethod
    def from_saved(cls, value, *, is_input=False):
        if value is None:
            return None
        if (not isinstance(value, dict) or value.keys() - {'delay_ms'} != {'name', 'hostapi_name', 'channels'}
                or any(not isinstance(value[k], str) or not value[k].strip()
                       for k in ('name', 'hostapi_name'))):
            raise ValueError('audio route must specify name, hostapi_name and channels, or be null')
        if is_input and 'delay_ms' in value:
            raise ValueError('delay_ms applies to output routes only')
        return cls(value['name'], value['hostapi_name'], channel_pair(value['channels']),
                   value.get('delay_ms', 0.0))


def directional_catalog(devices, direction):
    if direction not in ('input', 'output'):
        raise ValueError('audio direction must be input or output')
    rows = [device for device in devices if device[f'max_{direction}_channels'] > 0]
    names = Counter(device['name'] for device in rows)
    qualified = [f"{d['hostapi_name']}::{d['name']}" for d in rows]
    counts = Counter(qualified)
    return [dict(device, selector=(device['name'] if names[device['name']] == 1
                                   else key if counts[key] == 1 and key not in names else None))
            for device, key in zip(rows, qualified)]


def resolve_endpoint(devices, endpoint, direction="output"):
    if isinstance(endpoint, AudioRoute):
        identity = _alsa_hardware_identity(endpoint.name) if endpoint.hostapi_name == 'ALSA' else None
        # Even an exact hw:N,M match is ambiguous if another card has the
        # same label and PCM number: the cards could have swapped indexes.
        matches = [d for d in devices if d['hostapi_name'] == endpoint.hostapi_name
                   and (d['name'] == endpoint.name if identity is None
                        else _alsa_hardware_identity(d['name']) == identity)]
    elif isinstance(endpoint, str):
        matches = [d for d in devices if d['name'] == endpoint]
        if not matches:
            matches = [d for d in devices if f"{d['hostapi_name']}::{d['name']}" == endpoint]
    else:
        raise ValueError(f'select an exact {direction} endpoint name; see audio {direction}')
    if len(matches) != 1:
        raise ValueError(f'{direction} endpoint {endpoint!r} is missing or ambiguous; see audio {direction}')
    return matches[0]


def resolve_output(devices, endpoint, channels):
    return _resolve_route(devices, endpoint, channels, "output")


def resolve_input(devices, endpoint, channels):
    return _resolve_route(devices, endpoint, channels, "input")


def _resolve_route(devices, endpoint, channels, direction):
    channels = channel_pair(channels)
    device = resolve_endpoint(devices, endpoint, direction)
    capacity = device[f'max_{direction}_channels']
    if max(channels) > capacity:
        raise ValueError(f"{device['name']} has only {capacity} {direction} channels")
    # A saved route resolved by identity may have a new ALSA card number.
    # Its calibration belongs only to that output's ordered channel pair.
    calibrated = direction == 'output' and isinstance(endpoint, AudioRoute) and channels == endpoint.channels
    return AudioRoute(device['name'], device['hostapi_name'], channels,
                      endpoint.delay_ms if calibrated else 0.0)
