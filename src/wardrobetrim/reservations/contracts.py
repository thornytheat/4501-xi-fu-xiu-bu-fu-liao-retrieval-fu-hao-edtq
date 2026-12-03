from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class HoldLine:
    """One roll's share of a pickup slip reservation."""
    roll_key: str
    dye_lot: str
    issue_cm: int
    cuts: int

    def summary(self):
        return {'roll_key': self.roll_key, 'dye_lot': self.dye_lot,
                'issue_cm': self.issue_cm, 'cuts': self.cuts}


@dataclass(frozen=True, slots=True)
class RollCapacity:
    """Available remainder of one roll after sealed length and active holds."""
    roll_key: str
    dye_lot: str
    physical_cm: int
    held_cm: int

    @property
    def available_cm(self):
        return max(0, self.physical_cm - self.held_cm)

    def summary(self):
        return {'roll_key': self.roll_key, 'dye_lot': self.dye_lot,
                'physical_cm': self.physical_cm, 'held_cm': self.held_cm,
                'available_cm': self.available_cm}


@dataclass(frozen=True, slots=True)
class Claim:
    """A schedulable issue plan for one requisition, ranked by business value."""
    request_id: str
    urgent: bool
    complete: bool
    same_lot: bool
    large_roll: bool
    shortage: int
    value: float
    lines: tuple[HoldLine, ...] = field(default_factory=tuple)

    def total_cm(self):
        return sum(line.issue_cm for line in self.lines)

    def roll_keys(self):
        return tuple(line.roll_key for line in self.lines)

    def summary(self):
        return {'request_id': self.request_id, 'urgent': self.urgent, 'complete': self.complete,
                'same_dye_lot': self.same_lot, 'large_roll': self.large_roll,
                'shortage_cm': self.shortage, 'value': round(self.value, 8),
                'lines': [line.summary() for line in self.lines]}
