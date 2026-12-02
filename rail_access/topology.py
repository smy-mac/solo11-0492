"""Track adjacency, shared protection boundaries and isolation observations."""
from dataclasses import dataclass
from enum import Enum
from typing import Iterable


class Isolation(str, Enum):
    UNKNOWN = 'unknown'
    ISOLATED = 'isolated'
    OPEN = 'open'


@dataclass(frozen=True)
class Section:
    name: str
    isolation_zone: str
    boundaries: frozenset[str] = frozenset()

    def __post_init__(self):
        if not self.name or not self.isolation_zone:
            raise ValueError('section and isolation zone are required')
        object.__setattr__(self, 'boundaries', frozenset(self.boundaries))


class Topology:
    def __init__(self, sections: Iterable[Section], links: Iterable[tuple[str, str]]):
        self._sections = {}
        self._links = set()
        for section in sections:
            if section.name in self._sections:
                raise ValueError(f'duplicate section {section.name}')
            self._sections[section.name] = section
        for a, b in links:
            self.require(a)
            self.require(b)
            if a == b:
                raise ValueError('self link')
            self._links.add(frozenset((a, b)))

    @property
    def names(self):
        return frozenset(self._sections)

    @property
    def zones(self):
        return frozenset(section.isolation_zone for section in self._sections.values())

    def require(self, name):
        if name not in self._sections:
            raise ValueError(f'unknown section {name}')
        return self._sections[name]

    def route(self, names):
        route = tuple(names)
        if not route or len(set(route)) != len(route):
            raise ValueError('route must contain distinct sections')
        for name in route:
            self.require(name)
        for a, b in zip(route, route[1:]):
            if frozenset((a, b)) not in self._links:
                raise ValueError(f'non-adjacent route sections {a}, {b}')
        return route

    def conflicts(self, left, right):
        reasons = set()
        for a in left:
            for b in right:
                first, second = self.require(a), self.require(b)
                if a == b:
                    reasons.add(('shared_section', a))
                if first.isolation_zone == second.isolation_zone:
                    reasons.add(('shared_isolation', first.isolation_zone))
                for boundary in first.boundaries & second.boundaries:
                    reasons.add(('shared_boundary', boundary))
        return tuple(sorted(reasons))
