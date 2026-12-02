"""Material instructions and their live engineering vehicle footprint."""
from dataclasses import dataclass
from enum import Enum


class TransferPhase(str, Enum):
    DISPATCHED = 'dispatched'
    ARRIVED = 'arrived'
    CLOSED = 'closed'


@dataclass
class Transfer:
    permit: str
    route: tuple[str, ...]
    materials: str
    phase: TransferPhase = TransferPhase.DISPATCHED
    receipt: str | None = None

    @property
    def footprint(self):
        if self.phase == TransferPhase.DISPATCHED:
            return frozenset(self.route)
        if self.phase == TransferPhase.ARRIVED:
            return frozenset((self.route[-1],))
        return frozenset()
