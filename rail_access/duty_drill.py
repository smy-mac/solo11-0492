"""Local drill data and the night-shift duty-handover decision exercise.

Design decision
---------------
Duty responsibility is recorded at the **field-responsibility layer**, not
at the permit layer.  A responsibility item is the live footprint of one
non-cleared crew, one section whose field hand-back is still unsigned, or one
open material instruction's current vehicle occupancy.  Items linked by a
shared section, isolation zone or protection boundary form one entangled
component (transitive closure), and every component must answer to a single
duty officer.  A proposal can only take effect when its declared scope is a
union of whole entangled components and both parties' confirmations cover the
recomputed final scope.

This module encodes the briefing drill:

* 甲 works section A and 乙 works section B; both crews are on site and the
  A/B section hand-backs are still pending.
* vehicle T is in transit on the direct route W -> A; W, A and B do not
  conflict with each other.
* the legal alternative route W -> X -> A exists; X and B share only the
  protection boundary ``guard_xb``.
* every isolation zone is isolated; there are no other permits or vehicles.

Under the chosen field-responsibility approach the 甲 proposal covers only
the independent component ``{crew 甲, hand-back A, vehicle T}``; 乙/B stay with
the day officer.  The night officer's later reroute of T via X must therefore
be blocked: the post-reroute occupancy creates a shared protection boundary
with the day-owned B responsibility.  (A proposal that explicitly covers both
independent components -- the brief's "authorised to cover the whole permit"
case -- transfers both to night and the same reroute is then legal.)
"""
from datetime import datetime, timedelta, timezone

from .permits import Crew
from .shift import Blocked, Shift
from .topology import Isolation, Section, Topology

DRILL_START = datetime(2026, 3, 1, 7, tzinfo=timezone.utc)
DAY_OFFICER = 'day'
NIGHT_OFFICER = 'night'
PERMIT = 'P1'


def duty_topology():
    """A, B, W, X with the single X<->B protection boundary."""
    return Topology([
        Section('A', 'zone_a'),
        Section('B', 'zone_b', frozenset({'guard_xb'})),
        Section('W', 'zone_w'),
        Section('X', 'zone_x', frozenset({'guard_xb'})),
    ], [
        ('W', 'A'),      # T's original direct route
        ('W', 'X'),      # alternative corridor
        ('X', 'A'),
    ])


def drill_clock(start=DRILL_START):
    return lambda minute: start + timedelta(minutes=minute)


def build_drill_shift(route=('W', 'A'), duty_handover=True):
    """Build the exact briefing state through the public Shift entries."""
    at = drill_clock()
    shift = Shift(duty_topology(), duty_handover=duty_handover)
    for zone in sorted(shift.topology.zones):
        shift.observe_isolation(at(0), zone, Isolation.ISOLATED)
    officer = DAY_OFFICER if duty_handover else None
    shift.grant(at(1), PERMIT, {
        'jia': Crew({'A'}, {'wrench': 1}),
        'yi': Crew({'B'}),
    }, duty_officer=officer)
    shift.enter(at(2), PERMIT, 'jia', officer=officer)
    shift.enter(at(2), PERMIT, 'yi', officer=officer)
    shift.dispatch(at(3), 'T', PERMIT, route, 'steel rails', officer=officer)
    return shift, at


def blocker_codes(call):
    """Run a public operation and return the sorted blocker codes, or ()."""
    try:
        call()
    except Blocked as exc:
        return tuple(sorted({blocker.code for blocker in exc.blockers}))
    return ()


def run_split_narrative():
    """Execute the chosen split branch; return the shift and a transcript."""
    shift, at = build_drill_shift()
    transcript = []

    def record(step, outcome):
        transcript.append((step, outcome))
        print(f'{step}: {outcome}')

    proposal = shift.propose_handover(
        at(10), 'H1', PERMIT, initiator='jia', crews=['jia'],
        outgoing=DAY_OFFICER, incoming=NIGHT_OFFICER,
        evidence='day shift requests duty takeover for crew jia')
    record('propose H1', f'{proposal.status.value} '
                        f'crews={proposal.crews} instructions={proposal.instructions} '
                        f'sections={proposal.sections}')

    shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'day sign-off credential')
    shift.confirm_handover(at(12), 'H1', NIGHT_OFFICER, 'night sign-off credential')
    record('confirmations', 'both parties signed the same scope')

    effected = shift.effect_handover(at(13), 'H1')
    owners = shift.duty_owners()
    record('effect H1', f'{effected.status.value}; '
                        f'jia/A/T -> {owners[Shift.crew_key(PERMIT, "jia")]}, '
                        f'yi/B -> {owners[Shift.crew_key(PERMIT, "yi")]}')

    codes = blocker_codes(lambda: shift.reroute(at(14), 'T', ('W', 'X', 'A'),
                                                officer=NIGHT_OFFICER))
    record('night reroute via X (split scope)', f'blocked codes={codes}; '
                                               f'route={shift.snapshot().transfers["T"].route}')

    codes = blocker_codes(lambda: shift.reroute(at(15), 'T', ('W', 'X', 'A'),
                                                officer=DAY_OFFICER))
    record('day reroute after takeover', f'blocked codes={codes}')

    codes = blocker_codes(lambda: shift.clear_crew(
        at(15), PERMIT, 'jia', {'wrench': 1}, 'day exit attempt', officer=DAY_OFFICER))
    record('day clear jia after takeover', f'blocked codes={codes}')

    shift.confirm_arrival(at(16), 'T', 'T arrived at A, receipt R1', officer=NIGHT_OFFICER)
    shift.close_transfer(at(17), 'T', 'T unloaded and closed', officer=NIGHT_OFFICER)
    record('night closes T', shift.snapshot().transfers['T'].phase.value)

    codes = blocker_codes(lambda: shift.dispatch(
        at(18), 'T2', PERMIT, ('W', 'X', 'A'), 'ballast', officer=NIGHT_OFFICER))
    record('night dispatch T2 via X', f'blocked codes={codes}')

    codes = blocker_codes(lambda: shift.clear_crew(
        at(20), PERMIT, 'jia', {'wrench': 2}, 'wrong tool count', officer=NIGHT_OFFICER))
    record('night clear jia with wrong tools',
           f'blocked codes={codes}; phase='
           f'{shift.snapshot().permits[PERMIT].crews["jia"].phase.value}')

    shift.clear_crew(at(21), PERMIT, 'jia', {'wrench': 1},
                     'jia exit register', officer=NIGHT_OFFICER)
    record('night clear jia with full tools',
           shift.snapshot().permits[PERMIT].crews['jia'].phase.value)

    codes = blocker_codes(lambda: shift.handover(
        at(22), 'A', PERMIT, 'day tries the A hand-back', officer=DAY_OFFICER))
    record('day sign A hand-back', f'blocked codes={codes}')

    shift.handover(at(23), 'A', PERMIT, 'A field hand-over notes', officer=NIGHT_OFFICER)
    record('night signs A hand-back',
           f'A pending for {PERMIT} = {PERMIT in shift.snapshot().sections["A"].pending_handover}')

    before = shift.snapshot(at(12))
    record('cutoff before effect (at 12m)',
           f'owner jia={before.duty[Shift.crew_key(PERMIT, "jia")]}, '
           f'jia phase={before.permits[PERMIT].crews["jia"].phase.value}, '
           f'T route={before.transfers["T"].route}')
    return shift, transcript


def run_whole_permit_narrative():
    """Contrast branch: one proposal covering jia and yi together."""
    shift, at = build_drill_shift()
    shift.propose_handover(
        at(10), 'HALL', PERMIT, initiator='jia', crews=['jia', 'yi'],
        outgoing=DAY_OFFICER, incoming=NIGHT_OFFICER,
        evidence='both officers authorise coverage of the whole permit')
    shift.confirm_handover(at(11), 'HALL', DAY_OFFICER, 'day sign-off')
    shift.confirm_handover(at(12), 'HALL', NIGHT_OFFICER, 'night sign-off')
    shift.effect_handover(at(13), 'HALL')
    try:
        shift.reroute(at(14), 'T', ('W', 'X', 'A'), officer=NIGHT_OFFICER)
        outcome = ('succeeded', shift.snapshot().transfers['T'].route)
    except Blocked as exc:
        outcome = ('blocked', tuple(sorted({b.code for b in exc.blockers})))
    return shift, outcome


if __name__ == '__main__':
    print('== split field-responsibility takeover (chosen implementation) ==')
    run_split_narrative()
    print()
    print('== whole-permit-scope proposal covering jia and yi ==')
    _, outcome = run_whole_permit_narrative()
    print('whole-scope night reroute via X:', outcome)
