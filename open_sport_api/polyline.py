from __future__ import annotations

import math


def _encode_signed(value: int) -> str:
    value = ~(value << 1) if value < 0 else value << 1
    chunks = []
    while value >= 0x20:
        chunks.append(chr((0x20 | (value & 0x1F)) + 63))
        value >>= 5
    chunks.append(chr(value + 63))
    return "".join(chunks)


def encode_polyline(points: list[list[float]]) -> str:
    previous_lat = 0
    previous_lon = 0
    encoded = []
    for lat, lon in points:
        scaled_lat = int(math.floor(lat * 1e5 + 0.5))
        scaled_lon = int(math.floor(lon * 1e5 + 0.5))
        encoded.append(_encode_signed(scaled_lat - previous_lat))
        encoded.append(_encode_signed(scaled_lon - previous_lon))
        previous_lat = scaled_lat
        previous_lon = scaled_lon
    return "".join(encoded)
