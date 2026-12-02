from datetime import datetime, timedelta, timezone
from threading import Barrier, Thread
import unittest

from rail_access.demo import demo_shift, demo_topology
from rail_access.ledger import Signal
from rail_access.permits import Crew, CrewPhase, PermitPhase
from rail_access.shift import Blocked, Shift
from rail_access.topology import Isolation
from rail_access.transfers import TransferPhase


def codes(blockers):
    return {blocker.code for blocker in blockers}


class ShiftTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 2, 1, 7, tzinfo=timezone.utc)
        self.shift = Shift(demo_topology())
        for zone in sorted(self.shift.topology.zones):
            self.shift.observe_isolation(self.start, zone, Isolation.ISOLATED)

    def at(self, minute):
        return self.start + timedelta(minutes=minute)

    def grant(self, permit, section, minute=1):
        self.shift.grant(self.at(minute), permit, {'crew': Crew({section})})

    def test_partial_clearance_keeps_shared_section_and_checks_each_inventory(self):
        self.shift.grant(self.at(1), 'work', {
            'first': Crew({'platform', 'west_approach'}, {'gauge': 2}),
            'second': Crew({'platform'}, {'gauge': 1}),
        })
        for crew in ('first', 'second'):
            self.shift.enter(self.at(2), 'work', crew)
        self.shift.begin_handover(self.at(3), 'work')
        before = self.shift.events()
        with self.assertRaises(Blocked) as caught:
            self.shift.clear_crew(self.at(4), 'work', 'first', {'gauge': 1}, 'exit')
        self.assertEqual(codes(caught.exception.blockers), {'tool_inventory_mismatch'})
        self.assertEqual(self.shift.events(), before)
        self.shift.clear_crew(self.at(4), 'work', 'first', {'gauge': 2}, 'first exit')
        self.assertEqual(self.shift.snapshot().permits['work'].phase, PermitPhase.HANDOVER)
        with self.assertRaises(Blocked) as caught:
            self.grant('too_early', 'platform', 4)
        self.assertIn('shared_section', codes(caught.exception.blockers))
        self.assertEqual(self.shift.handover_ready_sections('work'), {'west_approach'})
        self.shift.handover(self.at(4), 'west_approach', 'work', 'west clear')
        self.grant('west', 'west_approach', 4)
        self.shift.enter(self.at(4), 'west', 'crew')
        self.shift.clear_crew(self.at(5), 'work', 'second', {'gauge': 1}, 'second exit')
        self.grant('next', 'platform', 5)
        self.assertEqual(codes(self.shift.entry_blockers('next', 'crew')), {'handover_evidence_missing'})
        self.shift.handover(self.at(6), 'platform', 'work', 'track report')
        self.shift.enter(self.at(6), 'next', 'crew')
        self.assertEqual(self.shift.snapshot().permits['work'].phase, PermitPhase.CLEARED)
        self.assertEqual(self.shift.snapshot(self.at(4)).permits['work'].occupied, {'platform'})

    def test_conflicts_distinguish_shared_zone_crossing_and_independent_teams(self):
        self.grant('station', 'platform')
        with self.assertRaises(Blocked) as caught:
            self.grant('inspection', 'inspection_track')
        self.assertEqual(codes(caught.exception.blockers), {'shared_isolation'})
        self.grant('east', 'east_approach')
        with self.assertRaises(Blocked) as caught:
            self.grant('crossing', 'crossing_track')
        self.assertEqual(codes(caught.exception.blockers), {'shared_boundary'})
        self.grant('remote', 'remote_siding')
        for permit in ('station', 'east', 'remote'):
            self.shift.enter(self.at(2), permit, 'crew')
        self.shift.clear_crew(self.at(3), 'remote', 'crew', {}, 'exit')
        self.assertEqual(self.shift.snapshot().permits['station'].phase, PermitPhase.ACTIVE)

    def test_reroute_arrival_and_closure_release_different_sections(self):
        self.grant('work', 'platform')
        old = ('loading_track', 'west_approach', 'platform')
        new = ('loading_track', 'east_approach', 'platform')
        self.assertIn('permit_not_dispatchable', codes(self.shift.dispatch_blockers('work', old)))
        self.shift.enter(self.at(2), 'work', 'crew')
        self.shift.dispatch(self.at(3), 'load', 'work', old, 'fasteners')
        self.grant('crossing', 'crossing_track', 3)
        with self.assertRaises(Blocked) as caught:
            self.shift.reroute(self.at(4), 'load', new)
        self.assertEqual(codes(caught.exception.blockers), {'shared_boundary'})
        self.assertEqual(self.shift.snapshot().transfers['load'].route, old)
        self.shift.withdraw_reservation(self.at(4), 'crossing', 'crew', 'cancelled')
        self.shift.begin_handover(self.at(4), 'work')
        self.assertIn('permit_not_dispatchable', codes(self.shift.dispatch_blockers('work', new)))
        self.shift.reroute(self.at(5), 'load', new)
        self.grant('west', 'west_approach', 5)
        self.shift.enter(self.at(5), 'west', 'crew')
        with self.assertRaises(Blocked) as caught:
            self.grant('east', 'east_approach', 5)
        self.assertEqual(codes(caught.exception.blockers), {'vehicle_channel'})
        self.shift.confirm_arrival(self.at(6), 'load', 'delivery receipt')
        self.grant('east', 'east_approach', 6)
        self.shift.enter(self.at(6), 'east', 'crew')
        self.shift.clear_crew(self.at(7), 'work', 'crew', {}, 'exit')
        self.assertEqual(codes(self.shift.handover_blockers('platform', 'work')), {'vehicle_channel'})
        with self.assertRaises(Blocked):
            self.grant('next', 'platform', 7)
        self.shift.close_transfer(self.at(8), 'load', 'unloaded and released')
        self.assertEqual(self.shift.handover_ready_sections('work', self.at(7)), set())
        self.assertEqual(self.shift.handover_ready_sections('work', self.at(8)), {'platform'})
        self.shift.handover(self.at(8), 'platform', 'work', 'handover record')
        self.grant('next', 'platform', 8)
        self.shift.enter(self.at(8), 'next', 'crew')
        self.assertEqual(self.shift.snapshot(self.at(3)).transfers['load'].route, old)
        self.assertEqual(self.shift.snapshot(self.at(7)).transfers['load'].phase, TransferPhase.ARRIVED)

    def test_restoration_separates_site_clearance_evidence_and_signal(self):
        self.grant('work', 'platform')
        self.shift.enter(self.at(2), 'work', 'crew')
        self.assertEqual(codes(self.shift.restoration_blockers('platform')), {
            'crew_still_on_site', 'handover_evidence_missing', 'signal_unknown', 'isolation_isolated',
        })
        self.shift.observe_signal(self.at(3), 'platform', Signal.VERIFIED, 'early report')
        self.shift.clear_crew(self.at(4), 'work', 'crew', {}, 'exit')
        self.shift.observe_isolation(self.at(5), 'station', Isolation.OPEN)
        self.shift.observe_signal(self.at(5), 'platform', Signal.FAILED, 'simulated failure')
        self.assertEqual(codes(self.shift.restoration_blockers('platform')), {
            'handover_evidence_missing', 'signal_failed',
        })
        self.shift.handover(self.at(6), 'platform', 'work', 'field handover')
        with self.assertRaises(Blocked):
            self.shift.restore(self.at(6), 'platform', 'attempt')
        self.shift.observe_signal(self.at(7), 'platform', Signal.VERIFIED, 'recheck')
        self.shift.restore(self.at(7), 'platform', 'acceptance')
        self.assertFalse(self.shift.snapshot(self.at(6)).sections['platform'].restored)
        self.assertTrue(self.shift.snapshot(self.at(7)).sections['platform'].restored)
        self.assertEqual(self.shift.events(self.at(7))[-1].evidence, 'acceptance')
        self.shift.observe_isolation(self.at(8), 'station', Isolation.UNKNOWN)
        self.assertFalse(self.shift.snapshot().sections['platform'].restored)
        self.assertEqual(codes(self.shift.restoration_blockers('platform')), {'signal_unknown', 'isolation_unknown'})

    def test_unknown_preserved_and_backdated_updates_are_atomic(self):
        initial = self.shift.snapshot(self.at(-1))
        self.assertEqual(initial.isolation['station'], Isolation.UNKNOWN)
        self.assertEqual(initial.sections['platform'].signal, Signal.UNKNOWN)
        self.grant('work', 'platform', 2)
        self.shift.observe_isolation(self.at(3), 'station', Isolation.UNKNOWN)
        with self.assertRaises(Blocked) as caught:
            self.shift.enter(self.at(3), 'work', 'crew')
        self.assertEqual(codes(caught.exception.blockers), {'isolation_unknown'})
        self.assertEqual(self.shift.entry_blockers('work', 'crew', self.at(2)), ())
        with self.assertRaises(ValueError):
            self.shift.observe_isolation(self.at(2), 'station', Isolation.ISOLATED)
        snapshot = self.shift.snapshot()
        self.assertEqual(snapshot.permits['work'].crews['crew'].phase, CrewPhase.RESERVED)
        snapshot.permits.clear()
        self.assertIn('work', self.shift.snapshot().permits)
        self.assertEqual(self.shift.snapshot().isolation['station'], Isolation.UNKNOWN)
        self.assertEqual(self.shift.events(self.at(-1)), ())

    def test_concurrent_conflicting_grants_commit_only_once(self):
        ready = Barrier(2)
        outcomes = []

        def attempt(permit):
            ready.wait()
            try:
                self.grant(permit, 'platform')
                outcomes.append('granted')
            except Blocked:
                outcomes.append('blocked')

        threads = [Thread(target=attempt, args=(permit,)) for permit in ('first', 'second')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertCountEqual(outcomes, ['granted', 'blocked'])
        self.assertEqual(len(self.shift.snapshot().permits), 1)

    def test_demo_reaches_restoration(self):
        self.assertTrue(demo_shift().snapshot().sections['platform'].restored)
