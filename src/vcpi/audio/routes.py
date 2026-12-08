"""PortAudio endpoint identities and ordered, device-local output pairs."""

from collections import Counter
from dataclasses import dataclass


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

    @property
    def endpoint(self):
        return {'name': self.name, 'hostapi_name': self.hostapi_name}

    def saved(self):
        return {**self.endpoint, 'channels': list(self.channels)}

    def shares_device(self, other):
        return self.name == other.name and self.hostapi_name == other.hostapi_name

    def conflicts(self, other):
        return (self.shares_device(other) and
                (self.channels[0] in other.channels or self.channels[1] in other.channels))

    @classmethod
    def from_saved(cls, value):
        if value is None:
            return None
        if (not isinstance(value, dict) or set(value) != {'name', 'hostapi_name', 'channels'}
                or any(not isinstance(value[k], str) or not value[k].strip()
                       for k in ('name', 'hostapi_name'))):
            raise ValueError('audio route must specify name, hostapi_name and channels, or be null')
        return cls(value['name'], value['hostapi_name'], channel_pair(value['channels']))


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


def resolve_endpoint(devices, endpoint):
    if isinstance(endpoint, AudioRoute):
        matches = [d for d in devices if d['name'] == endpoint.name
                   and d['hostapi_name'] == endpoint.hostapi_name]
    elif isinstance(endpoint, str):
        matches = [d for d in devices if d['name'] == endpoint]
        if not matches:
            matches = [d for d in devices if f"{d['hostapi_name']}::{d['name']}" == endpoint]
    else:
        raise ValueError('select an exact output endpoint name; see audio output')
    if len(matches) != 1:
        raise ValueError(f'output endpoint {endpoint!r} is missing or ambiguous; see audio output')
    return matches[0]


def resolve_output(devices, endpoint, channels):
    channels = channel_pair(channels)
    device = resolve_endpoint(devices, endpoint)
    if max(channels) > device['max_output_channels']:
        raise ValueError(f"{device['name']} has only {device['max_output_channels']} output channels")
    return AudioRoute(device['name'], device['hostapi_name'], channels)
