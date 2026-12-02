"""Synthetic yard and a runnable shift example."""
from datetime import datetime, timezone

from .ledger import Signal
from .permits import Crew
from .shift import Shift
from .topology import Isolation, Section, Topology


def demo_topology():
    return Topology([
        Section('platform', 'station'),
        Section('west_approach', 'west'),
        Section('loading_track', 'loading'),
        Section('east_approach', 'east', {'crossing'}),
        Section('crossing_track', 'crossing', {'crossing'}),
        Section('inspection_track', 'station'),
        Section('remote_siding', 'remote'),
    ], [
        ('loading_track', 'west_approach'), ('west_approach', 'platform'),
        ('loading_track', 'east_approach'), ('east_approach', 'platform'),
        ('east_approach', 'crossing_track'), ('platform', 'inspection_track'),
    ])


def demo_shift():
    shift = Shift(demo_topology())
    at = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    for zone in sorted(shift.topology.zones):
        shift.observe_isolation(at, zone, Isolation.ISOLATED)
    shift.grant(at, 'M1', {'track': Crew({'platform'}, {'wrench': 1})})
    shift.enter(at, 'M1', 'track')
    shift.dispatch(at, 'T1', 'M1', ('loading_track', 'west_approach', 'platform'), 'fasteners')
    shift.confirm_arrival(at, 'T1', 'delivery receipt')
    shift.close_transfer(at, 'T1', 'vehicle and load accounted for')
    shift.begin_handover(at, 'M1')
    shift.clear_crew(at, 'M1', 'track', {'wrench': 1}, 'exit register')
    shift.handover(at, 'platform', 'M1', 'work and inspection notes')
    shift.observe_isolation(at, 'station', Isolation.OPEN)
    shift.observe_signal(at, 'platform', Signal.VERIFIED, 'simulated verification record')
    shift.restore(at, 'platform', 'restoration acceptance')
    return shift


if __name__ == '__main__':
    for event in demo_shift().events():
        print(event.sequence, event.at.isoformat(), event.action, *event.subject)
