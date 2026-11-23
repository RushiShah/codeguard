from dataclasses import dataclass


@dataclass
class RawFile:
    path: str
    data: bytes
