"""Standard-library tests for the optional duty-handover (值守移交) layer.

The chosen design records duty responsibility at the field-responsibility
layer: live crew sections, unsigned section hand-backs and current vehicle
occupancy form entanglement components (shared section / isolation zone /
protection boundary, transitive), and each component answers to one officer.
The canonical briefing drill from the task is exercised through the public
handover, field-operation and query entries only.
"""
import io
import contextlib
import unittest

from rail_access.duty_drill import (
    DAY_OFFICER,
    NIGHT_OFFICER,
    PERMIT,
    build_drill_shift,
    drill_clock,
    duty_topology,
    run_split_narrative,
    run_whole_permit_narrative,
)
from rail_access.ledger import Signal
from rail_access.permits import Crew, CrewPhase, PermitPhase
from rail_access.shift import (
    Blocked,
    ProposalStatus,
    Shift,
)
from rail_access.topology import Isolation
from rail_access.transfers import TransferPhase


def codes(blockers):
    return {blocker.code for blocker in blockers}


def responsibility_keys(shift, permit=PERMIT):
    return {
        'jia_crew': Shift.crew_key(permit, 'jia'),
        'yi_crew': Shift.crew_key(permit, 'yi'),
        'A_handback': Shift.handback_key(permit, 'A'),
        'B_handback': Shift.handback_key(permit, 'B'),
        'T_vehicle': Shift.vehicle_key('T'),
    }


class SplitDecisionDrillTests(unittest.TestCase):
    """The same briefing drill that decides the recording layer."""

    def setUp(self):
        self.shift, self.at = build_drill_shift()
        self.keys = responsibility_keys(self.shift)

    def confirm_both(self, proposal_id='H1', day_at=11, night_at=12):
        self.shift.confirm_handover(self.at(day_at), proposal_id, DAY_OFFICER,
                                    'day sign-off credential')
        self.shift.confirm_handover(self.at(night_at), proposal_id, NIGHT_OFFICER,
                                    'night sign-off credential')

    def handover_jia(self, proposal_id='H1', created_at=10):
        return self.shift.propose_handover(
            self.at(created_at), proposal_id, PERMIT, initiator='jia',
            crews=['jia'], outgoing=DAY_OFFICER, incoming=NIGHT_OFFICER,
            evidence='day shift requests duty takeover for crew jia')

    def test_split_takeover_drill_blocks_x_reroute_and_runs_night_flow(self):
        shift, at, keys = self.shift, self.at, self.keys

        # -- proposal document lists exactly jia, T and the pending A hand-back --
        proposal = self.handover_jia()
        self.assertEqual(proposal.status, ProposalStatus.PENDING)
        self.assertEqual(proposal.crews, ('jia',))
        self.assertEqual(proposal.instructions, ('T',))
        self.assertEqual(proposal.sections, ('A',))
        self.assertEqual([p.id for p in shift.pending_proposals()], ['H1'])
        self.assertEqual(shift.duty_owners()[keys['jia_crew']], DAY_OFFICER)

        self.confirm_both()

        # -- cutoff just before the effect event: day still owns jia, ... --
        before_effect = shift.snapshot(at(12))
        self.assertEqual(before_effect.duty[keys['jia_crew']], DAY_OFFICER)
        self.assertEqual(before_effect.duty[keys['T_vehicle']], DAY_OFFICER)
        self.assertEqual(before_effect.permits[PERMIT].crews['jia'].phase,
                         CrewPhase.ON_SITE)
        self.assertEqual(before_effect.transfers['T'].route, ('W', 'A'))
        self.assertEqual(before_effect.proposals['H1'].status, ProposalStatus.PENDING)

        # -- effect moves only the independent jia component to night --
        effected = shift.effect_handover(at(13), 'H1')
        self.assertEqual(effected.status, ProposalStatus.EFFECTED)
        self.assertEqual(set(effected.effect_keys),
                         {keys['jia_crew'], keys['A_handback'], keys['T_vehicle']})
        owners = shift.duty_owners()
        self.assertEqual(owners[keys['jia_crew']], NIGHT_OFFICER)
        self.assertEqual(owners[keys['A_handback']], NIGHT_OFFICER)
        self.assertEqual(owners[keys['T_vehicle']], NIGHT_OFFICER)
        # 乙 and B are an independent component and stay with the day officer
        self.assertEqual(owners[keys['yi_crew']], DAY_OFFICER)
        self.assertEqual(owners[keys['B_handback']], DAY_OFFICER)

        # -- handover itself changes no field state --
        live = shift.snapshot()
        self.assertEqual(live.permits[PERMIT].phase, PermitPhase.ACTIVE)
        self.assertEqual(live.permits[PERMIT].crews['jia'].phase, CrewPhase.ON_SITE)
        self.assertEqual(live.permits[PERMIT].crews['yi'].phase, CrewPhase.ON_SITE)
        self.assertEqual(live.permits[PERMIT].crews['jia'].tools, {'wrench': 1})
        self.assertEqual(live.transfers['T'].route, ('W', 'A'))
        self.assertEqual(live.transfers['T'].phase, TransferPhase.DISPATCHED)
        self.assertIn(PERMIT, live.sections['A'].pending_handover)
        self.assertIn(PERMIT, live.sections['B'].pending_handover)

        # -- THE DECISION: night's X reroute would create a shared boundary
        #    with the day-owned B responsibility and must be blocked, judged
        #    from the post-reroute actual occupancy --
        events_before = shift.events()
        with self.assertRaises(Blocked) as caught:
            shift.reroute(at(14), 'T', ('W', 'X', 'A'), officer=NIGHT_OFFICER)
        self.assertIn('duty_scope_entangled', codes(caught.exception.blockers))
        entangled = {b.subject for b in caught.exception.blockers
                     if b.code == 'duty_scope_entangled'}
        self.assertEqual(entangled, {keys['yi_crew'], keys['B_handback']})
        self.assertEqual(shift.snapshot().transfers['T'].route, ('W', 'A'))
        self.assertEqual(shift.events(), events_before)

        # -- old officer cannot touch the transferred vehicle or clear jia --
        with self.assertRaises(Blocked) as caught:
            shift.reroute(at(15), 'T', ('W', 'X', 'A'), officer=DAY_OFFICER)
        self.assertIn('duty_not_responsible', codes(caught.exception.blockers))
        self.assertEqual(shift.snapshot().transfers['T'].route, ('W', 'A'))

        with self.assertRaises(Blocked) as caught:
            shift.clear_crew(at(15), PERMIT, 'jia', {'wrench': 1},
                              'day exit attempt', officer=DAY_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})
        self.assertEqual(shift.snapshot().permits[PERMIT].crews['jia'].phase,
                         CrewPhase.ON_SITE)
        self.assertEqual(shift.events(), events_before)

        # The ticket-wide clearance flag is also unavailable to the stripped
        # day officer while the permit still spans both duty domains.
        with self.assertRaises(Blocked) as caught:
            shift.begin_handover(at(15), PERMIT, officer=DAY_OFFICER)
        self.assertIn('duty_scope_entangled', codes(caught.exception.blockers))
        self.assertFalse(shift.snapshot().permits[PERMIT].handing_over)
        self.assertEqual(shift.events(), events_before)

        # -- new duty officer completes the vehicle on the original route --
        shift.confirm_arrival(at(16), 'T', 'T arrival receipt at A',
                              officer=NIGHT_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].phase, TransferPhase.ARRIVED)
        shift.close_transfer(at(17), 'T', 'T unloaded and accounted for',
                             officer=NIGHT_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].phase, TransferPhase.CLOSED)

        # -- a newly dispatched vehicle may not borrow day-owned B scope --
        with self.assertRaises(Blocked) as caught:
            shift.dispatch(at(18), 'T2', PERMIT, ('W', 'X', 'A'), 'ballast',
                           officer=NIGHT_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_scope_entangled'})
        self.assertNotIn('T2', shift.snapshot().transfers)

        # -- omitting the duty officer cannot bypass the dispatch check --
        with self.assertRaises(Blocked) as caught:
            shift.dispatch(at(19), 'T3', PERMIT, ('W', 'A'), 'rails')
        self.assertIn('duty_officer_required', codes(caught.exception.blockers))
        self.assertNotIn('T3', shift.snapshot().transfers)

        # -- tool-count error leaves jia on site; full inventory clears --
        with self.assertRaises(Blocked) as caught:
            shift.clear_crew(at(20), PERMIT, 'jia', {'wrench': 2},
                             'wrong tool count', officer=NIGHT_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'tool_inventory_mismatch'})
        self.assertEqual(shift.snapshot().permits[PERMIT].crews['jia'].phase,
                         CrewPhase.ON_SITE)
        shift.clear_crew(at(21), PERMIT, 'jia', {'wrench': 1},
                          'jia exit register', officer=NIGHT_OFFICER)
        self.assertEqual(shift.snapshot().permits[PERMIT].crews['jia'].phase,
                         CrewPhase.CLEARED)

        # -- A was never handed back: the current owner does the field hand-over
        #    under the original conditions; the old officer is rejected --
        self.assertIn(PERMIT, shift.snapshot().sections['A'].pending_handover)
        with self.assertRaises(Blocked) as caught:
            shift.handover(at(22), 'A', PERMIT, 'day tries the A hand-back',
                           officer=DAY_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})
        self.assertIn(PERMIT, shift.snapshot().sections['A'].pending_handover)
        shift.handover(at(23), 'A', PERMIT, 'A field hand-over notes',
                       officer=NIGHT_OFFICER)
        self.assertNotIn(PERMIT, shift.snapshot().sections['A'].pending_handover)

        # -- final historical look-back at the pre-takeover cutoff --
        historical = shift.snapshot(at(12))
        self.assertEqual(historical.duty[keys['jia_crew']], DAY_OFFICER)
        self.assertEqual(historical.permits[PERMIT].crews['jia'].phase,
                         CrewPhase.ON_SITE)
        self.assertEqual(historical.transfers['T'].route, ('W', 'A'))
        self.assertEqual(historical.transfers['T'].phase, TransferPhase.DISPATCHED)
        action_names = [event.action for event in shift.events()]
        self.assertIn('duty_handover_effected', action_names)
        self.assertNotIn('transfer_rerouted', action_names)
        self.assertEqual(
            shift.pending_section_handovers(),
            (('B', frozenset({PERMIT})),))

    def test_whole_scope_proposal_covering_yi_too_allows_the_x_reroute(self):
        """Same scope-layer mechanism expresses the authorised whole-permit
        handover: when both independent components are actually declared and
        signed for, night owns B as well and the X reroute is legal."""
        shift, at = self.shift, self.at
        proposal = shift.propose_handover(
            at(10), 'HALL', PERMIT, initiator='jia', crews=['jia', 'yi'],
            outgoing=DAY_OFFICER, incoming=NIGHT_OFFICER,
            evidence='both officers authorise coverage of the whole permit')
        self.assertEqual(proposal.crews, ('jia', 'yi'))
        self.assertEqual(proposal.sections, ('A', 'B'))
        self.assertEqual(proposal.instructions, ('T',))
        shift.confirm_handover(at(11), 'HALL', DAY_OFFICER, 'day sign-off')
        shift.confirm_handover(at(12), 'HALL', NIGHT_OFFICER, 'night sign-off')
        shift.effect_handover(at(13), 'HALL')
        owners = shift.duty_owners()
        for key in self.keys.values():
            self.assertEqual(owners[key], NIGHT_OFFICER)
        shift.reroute(at(14), 'T', ('W', 'X', 'A'), officer=NIGHT_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].route, ('W', 'X', 'A'))


class EntanglementRevalidationTests(unittest.TestCase):
    """The 'vehicle via the boundary section' case and arrival re-check."""

    def setUp(self):
        # T starts on the corridor that reaches X, which shares guard_xb with B.
        self.shift, self.at = build_drill_shift(route=('W', 'X', 'A'))
        self.keys = responsibility_keys(self.shift)

    def test_partial_jia_proposal_cannot_effect_while_entangled_with_yi(self):
        shift, at, keys = self.shift, self.at, self.keys
        shift.propose_handover(at(10), 'H1', PERMIT, initiator='jia',
                               crews=['jia'], outgoing=DAY_OFFICER,
                               incoming=NIGHT_OFFICER, evidence='partial proposal')
        proposal = shift.proposal('H1')
        self.assertEqual((proposal.crews, proposal.instructions, proposal.sections),
                         (('jia',), ('T',), ('A',)))

        shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'day signature')
        shift.confirm_handover(at(12), 'H1', NIGHT_OFFICER, 'night signature')

        blockers = shift.proposal_blockers('H1')
        self.assertIn('duty_entanglement', codes(blockers))
        missing = {b.subject for b in blockers if b.code == 'duty_entanglement'}
        self.assertEqual(missing, {keys['yi_crew'], keys['B_handback']})

        with self.assertRaises(Blocked) as caught:
            shift.effect_handover(at(13), 'H1')
        self.assertIn('duty_entanglement', codes(caught.exception.blockers))
        self.assertEqual(shift.proposal('H1').status, ProposalStatus.PENDING)
        self.assertEqual(shift.duty_owners()[keys['jia_crew']], DAY_OFFICER)

        # Actual arrival keeps only the endpoint occupancy {A}; the old X
        # corridor no longer links the jia component to B.
        shift.confirm_arrival(at(14), 'T', 'arrival receipt at A',
                               officer=DAY_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].footprint, frozenset({'A'}))

        # Signatures taken before arrival cover the old final scope and cannot
        # execute against the new one.
        with self.assertRaises(Blocked) as caught:
            shift.effect_handover(at(15), 'H1')
        self.assertEqual(codes(caught.exception.blockers),
                         {'proposal_confirmation_stale'})

        # Both parties re-confirm the recomputed final scope.
        shift.confirm_handover(at(16), 'H1', DAY_OFFICER, 'day re-sign after arrival')
        shift.confirm_handover(at(17), 'H1', NIGHT_OFFICER, 'night re-sign after arrival')
        self.assertEqual(shift.proposal_blockers('H1'), ())

        effected = shift.effect_handover(at(18), 'H1')
        self.assertEqual(effected.status, ProposalStatus.EFFECTED)
        owners = shift.duty_owners()
        self.assertEqual(owners[keys['jia_crew']], NIGHT_OFFICER)
        self.assertEqual(owners[keys['A_handback']], NIGHT_OFFICER)
        self.assertEqual(owners[keys['T_vehicle']], NIGHT_OFFICER)
        self.assertEqual(owners[keys['yi_crew']], DAY_OFFICER)
        self.assertEqual(owners[keys['B_handback']], DAY_OFFICER)

        # The new owner finishes the vehicle, clears jia and signs A.
        shift.close_transfer(at(19), 'T', 'closed', officer=NIGHT_OFFICER)
        shift.clear_crew(at(20), PERMIT, 'jia', {'wrench': 1}, 'jia exit',
                         officer=NIGHT_OFFICER)
        shift.handover(at(21), 'A', PERMIT, 'A notes', officer=NIGHT_OFFICER)
        self.assertNotIn(PERMIT, shift.snapshot().sections['A'].pending_handover)

    def test_fresh_jia_only_proposal_after_arrival_is_eligible_when_independent(self):
        shift, at, keys = self.shift, self.at, self.keys
        shift.confirm_arrival(at(10), 'T', 'arrived', officer=DAY_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].footprint, frozenset({'A'}))

        shift.propose_handover(at(11), 'H2', PERMIT, initiator='jia',
                               crews=['jia'], outgoing=DAY_OFFICER,
                               incoming=NIGHT_OFFICER)
        shift.confirm_handover(at(12), 'H2', DAY_OFFICER, 'day sign')
        shift.confirm_handover(at(13), 'H2', NIGHT_OFFICER, 'night sign')
        effected = shift.effect_handover(at(14), 'H2')
        self.assertEqual(set(effected.effect_keys),
                         {keys['jia_crew'], keys['A_handback'], keys['T_vehicle']})
        owners = shift.duty_owners()
        self.assertEqual(owners[keys['yi_crew']], DAY_OFFICER)
        self.assertEqual(owners[keys['B_handback']], DAY_OFFICER)

    def test_party_and_initiator_rules(self):
        shift, at = self.shift, self.at
        shift.propose_handover(at(10), 'H1', PERMIT, initiator='jia',
                               crews=['jia'], outgoing=DAY_OFFICER,
                               incoming=NIGHT_OFFICER)
        with self.assertRaises(Blocked) as caught:
            shift.confirm_handover(at(11), 'H1', 'eve', 'stranger signature')
        self.assertEqual(codes(caught.exception.blockers), {'proposal_party_mismatch'})

        shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'day sign')
        with self.assertRaises(Blocked) as caught:
            shift.effect_handover(at(12), 'H1')
        self.assertIn('proposal_confirmation_missing', codes(caught.exception.blockers))

        with self.assertRaises(ValueError):
            shift.propose_handover(at(13), 'H1', PERMIT, initiator='jia',
                                   crews=['jia'], outgoing=DAY_OFFICER,
                                   incoming=NIGHT_OFFICER)
        with self.assertRaises(ValueError):
            shift.propose_handover(at(13), 'H2', PERMIT, initiator='yi',
                                   crews=['jia'], outgoing=DAY_OFFICER,
                                   incoming=NIGHT_OFFICER)

    def test_initiator_must_be_an_on_site_crew(self):
        shift, at = self.shift, self.at
        # A second permit with a reserved crew on X is blocked by the existing
        # occupancy claims, so build a minimal enabled shift directly.
        local = Shift(duty_topology(), duty_handover=True)
        clock = drill_clock()
        for zone in sorted(local.topology.zones):
            local.observe_isolation(clock(0), zone, Isolation.ISOLATED)
        local.grant(clock(1), 'Q1', {'rookie': Crew({'X'})}, duty_officer=DAY_OFFICER)
        with self.assertRaises(Blocked) as caught:
            local.propose_handover(clock(2), 'HQ', 'Q1', initiator='rookie',
                                   crews=['rookie'], outgoing=DAY_OFFICER,
                                   incoming=NIGHT_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'initiator_not_on_site'})


class DutyAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.shift, self.at = build_drill_shift()

    def test_omitted_officer_is_rejected_at_every_guarded_entry(self):
        cases = [
            ('grant', lambda s, t: s.grant(t(5), 'P2', {'r': Crew({'W'})}),
             'permit_granted'),
            ('begin_handover', lambda s, t: s.begin_handover(t(5), PERMIT),
             'handover_started'),
            ('enter', lambda s, t: s.enter(t(5), PERMIT, 'jia'), 'crew_entered'),
            ('clear_crew',
             lambda s, t: s.clear_crew(t(5), PERMIT, 'jia', {'wrench': 1}, 'e'),
             'crew_cleared'),
            ('withdraw_reservation',
             lambda s, t: s.withdraw_reservation(t(5), PERMIT, 'jia', 'e'),
             'reservation_withdrawn'),
            ('dispatch',
             lambda s, t: s.dispatch(t(5), 'X1', PERMIT, ('W', 'A'), 'm'),
             'transfer_dispatched'),
            ('reroute',
             lambda s, t: s.reroute(t(5), 'T', ('W', 'X', 'A')),
             'transfer_rerouted'),
            ('confirm_arrival',
             lambda s, t: s.confirm_arrival(t(5), 'T', 'receipt'),
             'transfer_arrived'),
            ('section_handover',
             lambda s, t: s.handover(t(5), 'A', PERMIT, 'e'),
             'section_handed_over'),
            ('restore', lambda s, t: s.restore(t(5), 'A', 'e'), 'section_restored'),
        ]
        for label, mutate, action in cases:
            with self.subTest(label=label):
                shift, at = build_drill_shift()
                baseline = len(shift.events())
                with self.assertRaises(Blocked) as caught:
                    mutate(shift, at)
                self.assertIn('duty_officer_required', codes(caught.exception.blockers))
                self.assertEqual(len(shift.events()), baseline,
                                 f'{label} recorded an event despite missing officer')
                self.assertNotIn(action,
                                 [event.action for event in shift.events()[baseline:]])

        # close_transfer needs an arrived vehicle first; the missing officer
        # on the close itself must still be rejected.
        shift, at = build_drill_shift()
        shift.confirm_arrival(at(4), 'T', 'receipt', officer=DAY_OFFICER)
        with self.assertRaises(Blocked) as caught:
            shift.close_transfer(at(5), 'T', 'close evidence')
        self.assertIn('duty_officer_required', codes(caught.exception.blockers))
        self.assertNotIn('transfer_closed',
                         [event.action for event in shift.events()])

    def test_officer_of_another_permit_cannot_command_this_permit(self):
        at = drill_clock()
        shift = Shift(duty_topology(), duty_handover=True)
        for zone in sorted(shift.topology.zones):
            shift.observe_isolation(at(0), zone, Isolation.ISOLATED)
        shift.grant(at(1), 'P1', {'jia': Crew({'A'}, {'wrench': 1})},
                    duty_officer=DAY_OFFICER)
        shift.enter(at(2), 'P1', 'jia', officer=DAY_OFFICER)
        shift.dispatch(at(3), 'T', 'P1', ('W', 'A'), 'materials',
                       officer=DAY_OFFICER)
        shift.grant(at(4), 'P2', {'yi': Crew({'B'})}, duty_officer=NIGHT_OFFICER)
        shift.enter(at(5), 'P2', 'yi', officer=NIGHT_OFFICER)

        with self.assertRaises(Blocked) as caught:
            shift.clear_crew(at(6), 'P1', 'jia', {'wrench': 1}, 'x',
                             officer=NIGHT_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})
        with self.assertRaises(Blocked) as caught:
            shift.confirm_arrival(at(6), 'T', 'r', officer=NIGHT_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})
        with self.assertRaises(Blocked) as caught:
            shift.clear_crew(at(6), 'P2', 'yi', {}, 'x', officer=DAY_OFFICER)
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})
        # The rightful officer of P2 can still run its own crew action.
        shift.clear_crew(at(7), 'P2', 'yi', {}, 'yi exit', officer=NIGHT_OFFICER)
        self.assertEqual(shift.snapshot().permits['P2'].crews['yi'].phase,
                         CrewPhase.CLEARED)

    def test_padded_officer_identity_is_normalized(self):
        shift, at = self.shift, self.at
        shift.propose_handover(at(10), 'H1', PERMIT, 'jia', ['jia'],
                               DAY_OFFICER, NIGHT_OFFICER)
        shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'd')
        shift.confirm_handover(at(12), 'H1', NIGHT_OFFICER, 'n')
        shift.effect_handover(at(13), 'H1')
        # Whitespace-padded identity still resolves to the registered officer.
        shift.confirm_arrival(at(14), 'T', 'r', officer='  night  ')
        self.assertEqual(shift.snapshot().transfers['T'].phase, TransferPhase.ARRIVED)
        with self.assertRaises(Blocked) as caught:
            shift.clear_crew(at(15), PERMIT, 'jia', {'wrench': 1}, 'exit',
                             officer='  day  ')
        self.assertEqual(codes(caught.exception.blockers), {'duty_not_responsible'})

    def test_preflight_blocker_queries_report_duty_denials(self):
        shift, at = self.shift, self.at
        shift.propose_handover(at(10), 'H1', PERMIT, 'jia', ['jia'],
                               DAY_OFFICER, NIGHT_OFFICER)
        shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'd')
        shift.confirm_handover(at(12), 'H1', NIGHT_OFFICER, 'n')
        shift.effect_handover(at(13), 'H1')
        route = ('W', 'X', 'A')
        self.assertIn('duty_scope_entangled',
                      codes(shift.dispatch_blockers(PERMIT, route, officer=NIGHT_OFFICER)))
        self.assertIn('duty_officer_required',
                      codes(shift.dispatch_blockers(PERMIT, route)))
        self.assertIn('duty_not_responsible',
                      codes(shift.handover_blockers('A', PERMIT, officer=DAY_OFFICER)))
        night_a = codes(shift.handover_blockers('A', PERMIT, officer=NIGHT_OFFICER))
        self.assertNotIn('duty_not_responsible', night_a)
        # A stranger cannot use the restoration preflight either.
        self.assertIn('duty_officer_unknown',
                      codes(shift.restoration_blockers('A', officer='stranger@dispatch')))

    def test_restoration_by_current_owner_after_full_component_clearance(self):
        shift, at = self.shift, self.at
        shift.propose_handover(at(10), 'H1', PERMIT, 'jia', ['jia'],
                               DAY_OFFICER, NIGHT_OFFICER)
        shift.confirm_handover(at(11), 'H1', DAY_OFFICER, 'd')
        shift.confirm_handover(at(12), 'H1', NIGHT_OFFICER, 'n')
        shift.effect_handover(at(13), 'H1')
        shift.confirm_arrival(at(14), 'T', 'r', officer=NIGHT_OFFICER)
        shift.close_transfer(at(15), 'T', 'c', officer=NIGHT_OFFICER)
        shift.clear_crew(at(16), PERMIT, 'jia', {'wrench': 1}, 'exit',
                         officer=NIGHT_OFFICER)
        shift.handover(at(17), 'A', PERMIT, 'A notes', officer=NIGHT_OFFICER)
        shift.observe_isolation(at(18), 'zone_a', Isolation.OPEN)
        shift.observe_signal(at(19), 'A', Signal.VERIFIED, 'recheck record')

        # Once A's responsibility items are gone, an unregistered name still
        # cannot perform the restoration acceptance.
        with self.assertRaises(Blocked) as caught:
            shift.restore(at(20), 'A', 'accept', officer='stranger@dispatch')
        self.assertIn('duty_officer_unknown', codes(caught.exception.blockers))
        self.assertFalse(shift.snapshot().sections['A'].restored)
        shift.restore(at(21), 'A', 'restoration acceptance', officer=NIGHT_OFFICER)
        self.assertTrue(shift.snapshot().sections['A'].restored)

    def test_snapshot_exposes_occupied_sections_and_unsigned_handovers(self):
        shift, at = self.shift, self.at
        snapshot = shift.snapshot()
        self.assertEqual(snapshot.permits[PERMIT].occupied, frozenset({'A', 'B'}))
        self.assertEqual(snapshot.sections['A'].pending_handover, {PERMIT})
        self.assertEqual(snapshot.sections['B'].pending_handover, {PERMIT})
        self.assertEqual(snapshot.transfers['T'].footprint, frozenset({'W', 'A'}))
        self.assertEqual(
            shift.pending_section_handovers(),
            (('A', frozenset({PERMIT})), ('B', frozenset({PERMIT}))))
        shift.confirm_arrival(at(4), 'T', 'r', officer=DAY_OFFICER)
        self.assertEqual(shift.snapshot().transfers['T'].footprint, frozenset({'A'}))
        # Cutoff snapshots preserve the earlier occupancy view.
        early = shift.snapshot(at(3))
        self.assertEqual(early.transfers['T'].footprint, frozenset({'W', 'A'}))


class DutyDisabledCompatibilityTests(unittest.TestCase):
    def test_default_shift_keeps_the_original_contract(self):
        shift, at = build_drill_shift(duty_handover=False)
        # No duty assignments exist and every original entry works without officer.
        self.assertTrue(all(owner is None for owner in shift.duty_owners().values()))
        shift.confirm_arrival(at(4), 'T', 'receipt')
        shift.close_transfer(at(5), 'T', 'closed')
        shift.clear_crew(at(6), PERMIT, 'jia', {'wrench': 1}, 'jia exit')
        shift.clear_crew(at(6), PERMIT, 'yi', {}, 'yi exit')
        shift.handover(at(7), 'A', PERMIT, 'A notes')
        shift.handover(at(7), 'B', PERMIT, 'B notes')
        self.assertEqual(shift.snapshot().permits[PERMIT].phase, PermitPhase.CLEARED)
        with self.assertRaises(ValueError):
            shift.propose_handover(at(8), 'H', PERMIT, 'jia', ['jia'],
                                   DAY_OFFICER, NIGHT_OFFICER)

    def test_existing_demo_flow_still_runs_without_duty(self):
        from rail_access.demo import demo_shift
        shift = demo_shift()
        self.assertTrue(shift.snapshot().sections['platform'].restored)
        # Signal/observation entries are unaffected by the feature flag.
        self.assertEqual(shift.snapshot().sections['platform'].signal, Signal.VERIFIED)


class DrillModuleTests(unittest.TestCase):
    def test_runnable_split_narrative_reports_the_chosen_decision(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            shift, transcript = run_split_narrative()
        text = buffer.getvalue()
        self.assertIn('blocked codes=(\'duty_scope_entangled\',)', text)
        self.assertIn('owner jia=day', text)
        self.assertIn('T route=(\'W\', \'A\')', text)
        actions = [event.action for event in shift.events()]
        self.assertIn('duty_handover_effected', actions)
        self.assertNotIn('transfer_rerouted', actions)
        self.assertTrue(all(step for step, _ in transcript))

    def test_whole_permit_narrative_reroute_succeeds(self):
        with contextlib.redirect_stdout(io.StringIO()):
            _, outcome = run_whole_permit_narrative()
        self.assertEqual(outcome[0], 'succeeded')
        self.assertEqual(outcome[1], ('W', 'X', 'A'))

    def test_duty_topology_encodes_the_brief_conflicts(self):
        topology = duty_topology()
        self.assertEqual(topology.conflicts(('W', 'A'), ('B',)), ())
        self.assertTrue(topology.conflicts(('W', 'X', 'A'), ('B',)))
        self.assertEqual(topology.route(('W', 'X', 'A')), ('W', 'X', 'A'))
        self.assertEqual(topology.route(('W', 'A')), ('W', 'A'))


if __name__ == '__main__':
    unittest.main()
