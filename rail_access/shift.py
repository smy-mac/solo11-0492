"""In-memory shift coordination for a standalone maintenance exercise."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock

from .ledger import Ledger, SectionStatus, Signal, Snapshot
from .permits import CrewPhase, Permit, PermitPhase, inventory
from .topology import Isolation
from .transfers import Transfer, TransferPhase


@dataclass(frozen=True, order=True)
class Blocker:
    code: str
    subject: str
    detail: str = ''


class Blocked(ValueError):
    def __init__(self, blockers):
        self.blockers = tuple(sorted(set(blockers)))
        super().__init__(', '.join(' '.join(filter(None, (b.code, b.subject, b.detail)))
                                   for b in self.blockers))


def require_clear(blockers):
    if blockers:
        raise Blocked(blockers)


def require_evidence(evidence):
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('evidence is required')


class Shift:
    def __init__(self, topology):
        self.topology = topology
        self._lock = RLock()
        self._ledger = Ledger(Snapshot(
            isolation=dict.fromkeys(topology.zones, Isolation.UNKNOWN),
            sections={name: SectionStatus() for name in topology.names},
        ))

    @contextmanager
    def _change(self, at, action, *subject, evidence=None):
        with self._lock:
            state = self._ledger.snapshot()
            yield state
            self._ledger.record(at, action, subject, evidence, state)

    def snapshot(self, cutoff=None):
        with self._lock:
            return self._ledger.snapshot(cutoff)

    def events(self, cutoff=None):
        with self._lock:
            return self._ledger.events(cutoff)

    def _isolation_blockers(self, state, sections):
        zones = {self.topology.require(name).isolation_zone for name in sections}
        return [Blocker('isolation_' + state.isolation[zone].value, zone)
                for zone in zones if state.isolation[zone] != Isolation.ISOLATED]

    def _claims(self, state, sections, permit=None, transfer=None, reservations=True):
        blockers = []
        for key, candidate in state.permits.items():
            if key == permit:
                continue
            footprint = candidate.footprint if reservations else candidate.occupied
            blockers.extend(Blocker(code, key, detail)
                            for code, detail in self.topology.conflicts(sections, footprint))
        for key, candidate in state.transfers.items():
            if key != transfer:
                blockers.extend(Blocker('vehicle_channel', key, detail)
                                for _, detail in self.topology.conflicts(sections, candidate.footprint))
        return blockers

    def _evidence_blockers(self, state, sections, permit=None):
        return [Blocker('handover_evidence_missing', name, owner)
                for name, status in state.sections.items()
                if status.pending_handover and self.topology.conflicts(sections, (name,))
                for owner in status.pending_handover if owner != permit]

    @staticmethod
    def _invalidate(state, sections):
        for name in sections:
            status = state.sections[name]
            status.signal = Signal.UNKNOWN
            status.restored = False

    def observe_isolation(self, at, zone, status):
        status = Isolation(status)
        with self._change(at, 'isolation_observed', zone, status.value) as state:
            if zone not in state.isolation:
                raise ValueError(f'unknown isolation zone {zone}')
            if state.isolation[zone] != status:
                self._invalidate(state, (name for name in self.topology.names
                                         if self.topology.require(name).isolation_zone == zone))
            state.isolation[zone] = status

    def grant(self, at, permit, crews):
        crews = deepcopy(dict(crews))
        if not permit or not crews or any(not name for name in crews):
            raise ValueError('permit and named crews are required')
        if any(crew.phase != CrewPhase.RESERVED for crew in crews.values()):
            raise ValueError('new crews must be reserved')
        candidate = Permit(crews)
        with self._change(at, 'permit_granted', permit) as state:
            if permit in state.permits:
                raise ValueError(f'duplicate permit {permit}')
            require_clear(self._isolation_blockers(state, candidate.footprint)
                          + self._claims(state, candidate.footprint))
            state.permits[permit] = candidate

    def _entry_blockers(self, state, permit, crew):
        candidate = state.permits[permit]
        team = candidate.crews[crew]
        blockers = []
        if candidate.handing_over:
            blockers.append(Blocker('permit_in_handover', permit))
        if team.phase != CrewPhase.RESERVED:
            blockers.append(Blocker('crew_' + team.phase.value, crew))
        return (blockers + self._isolation_blockers(state, team.sections)
                + self._claims(state, team.sections, permit=permit)
                + self._evidence_blockers(state, team.sections, permit))

    def entry_blockers(self, permit, crew, cutoff=None):
        return tuple(sorted(set(self._entry_blockers(self.snapshot(cutoff), permit, crew))))

    def enter(self, at, permit, crew):
        with self._change(at, 'crew_entered', permit, crew) as state:
            require_clear(self._entry_blockers(state, permit, crew))
            team = state.permits[permit].crews[crew]
            team.phase = CrewPhase.ON_SITE
            self._invalidate(state, team.sections)
            for name in team.sections:
                state.sections[name].pending_handover.add(permit)

    def begin_handover(self, at, permit):
        with self._change(at, 'handover_started', permit) as state:
            candidate = state.permits[permit]
            if candidate.phase != PermitPhase.ACTIVE:
                raise Blocked([Blocker('permit_not_active', permit)])
            candidate.handing_over = True

    def clear_crew(self, at, permit, crew, returned_tools, evidence):
        require_evidence(evidence)
        returned_tools = inventory(returned_tools)
        with self._change(at, 'crew_cleared', permit, crew, evidence=evidence) as state:
            candidate = state.permits[permit]
            team = candidate.crews[crew]
            if team.phase != CrewPhase.ON_SITE:
                raise Blocked([Blocker('crew_not_on_site', crew)])
            if returned_tools != team.tools:
                raise Blocked([Blocker('tool_inventory_mismatch', crew)])
            team.phase = CrewPhase.CLEARED
            self._invalidate(state, team.sections)

    def withdraw_reservation(self, at, permit, crew, evidence):
        require_evidence(evidence)
        with self._change(at, 'reservation_withdrawn', permit, crew, evidence=evidence) as state:
            team = state.permits[permit].crews[crew]
            if team.phase != CrewPhase.RESERVED:
                raise Blocked([Blocker('crew_not_reserved', crew)])
            team.phase = CrewPhase.CLEARED

    def _dispatch_blockers(self, state, permit, route, transfer=None):
        candidate = state.permits[permit]
        blockers = self._isolation_blockers(state, route)
        if candidate.phase != PermitPhase.ACTIVE and not (
            transfer is not None and candidate.phase == PermitPhase.HANDOVER
        ):
            blockers.append(Blocker('permit_not_dispatchable', permit))
        if route[-1] not in candidate.occupied:
            blockers.append(Blocker('destination_not_occupied', route[-1], permit))
        blockers.extend(self._claims(state, route, permit=permit, transfer=transfer))
        blockers.extend(self._evidence_blockers(state, route, permit))
        return blockers

    def dispatch_blockers(self, permit, route, cutoff=None):
        route = self.topology.route(route)
        return tuple(sorted(set(self._dispatch_blockers(self.snapshot(cutoff), permit, route))))

    def dispatch(self, at, instruction, permit, route, materials):
        route = self.topology.route(route)
        if not instruction or not isinstance(materials, str) or not materials.strip():
            raise ValueError('instruction and materials are required')
        with self._change(at, 'transfer_dispatched', instruction, permit) as state:
            if instruction in state.transfers:
                raise ValueError(f'duplicate instruction {instruction}')
            require_clear(self._dispatch_blockers(state, permit, route))
            state.transfers[instruction] = Transfer(permit, route, materials)
            self._invalidate(state, route)

    def reroute(self, at, instruction, route):
        route = self.topology.route(route)
        with self._change(at, 'transfer_rerouted', instruction) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.DISPATCHED:
                raise Blocked([Blocker('transfer_not_in_transit', instruction)])
            require_clear(self._dispatch_blockers(state, transfer.permit, route, instruction))
            self._invalidate(state, transfer.footprint | set(route))
            transfer.route = route

    def confirm_arrival(self, at, instruction, receipt):
        require_evidence(receipt)
        with self._change(at, 'transfer_arrived', instruction, evidence=receipt) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.DISPATCHED:
                raise Blocked([Blocker('transfer_not_in_transit', instruction)])
            self._invalidate(state, transfer.footprint)
            transfer.receipt = receipt
            transfer.phase = TransferPhase.ARRIVED

    def close_transfer(self, at, instruction, evidence):
        require_evidence(evidence)
        with self._change(at, 'transfer_closed', instruction, evidence=evidence) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.ARRIVED:
                raise Blocked([Blocker('transfer_not_arrived', instruction)])
            self._invalidate(state, transfer.footprint)
            transfer.phase = TransferPhase.CLOSED

    def _handover_blockers(self, state, section):
        blockers = self._claims(state, (section,), reservations=False)
        return [Blocker('crew_still_on_site', b.subject, b.detail)
                if b.code != 'vehicle_channel' else b for b in blockers]

    def _evidence_recording_blockers(self, state, section, permit):
        status = state.sections[section]
        candidate = state.permits[permit]
        blockers = self._handover_blockers(state, section)
        if permit not in status.pending_handover:
            blockers.append(Blocker('handover_not_pending', section, permit))
        if section in candidate.footprint and section not in candidate.occupied:
            blockers.append(Blocker('crew_still_reserved', permit, section))
        return blockers

    def handover_blockers(self, section, permit, cutoff=None):
        return tuple(sorted(set(self._evidence_recording_blockers(
            self.snapshot(cutoff), section, permit))))

    def handover_ready_sections(self, permit, cutoff=None):
        state = self.snapshot(cutoff)
        if permit not in state.permits:
            raise KeyError(permit)
        return frozenset(name for name, status in state.sections.items()
                         if permit in status.pending_handover
                         and not self._evidence_recording_blockers(state, name, permit))

    def handover(self, at, section, permit, evidence):
        require_evidence(evidence)
        with self._change(at, 'section_handed_over', section, permit, evidence=evidence) as state:
            require_clear(self._evidence_recording_blockers(state, section, permit))
            state.sections[section].pending_handover.remove(permit)

    def observe_signal(self, at, section, status, evidence=None):
        status = Signal(status)
        if status != Signal.UNKNOWN:
            require_evidence(evidence)
        with self._change(at, 'signal_observed', section, status.value, evidence=evidence) as state:
            section_state = state.sections[section]
            section_state.signal = status
            if status != Signal.VERIFIED:
                section_state.restored = False

    def _restoration_blockers(self, state, section):
        zone = self.topology.require(section).isolation_zone
        status = state.sections[section]
        blockers = self._handover_blockers(state, section)
        for key, permit in state.permits.items():
            for crew, team in permit.crews.items():
                if team.phase == CrewPhase.RESERVED and self.topology.conflicts((section,), team.sections):
                    blockers.append(Blocker('crew_still_reserved', key, crew))
        blockers.extend(self._evidence_blockers(state, (section,)))
        if status.signal != Signal.VERIFIED:
            blockers.append(Blocker('signal_' + status.signal.value, section))
        if state.isolation[zone] != Isolation.OPEN:
            blockers.append(Blocker('isolation_' + state.isolation[zone].value, zone))
        return blockers

    def restoration_blockers(self, section, cutoff=None):
        return tuple(sorted(set(self._restoration_blockers(self.snapshot(cutoff), section))))

    def restore(self, at, section, evidence):
        require_evidence(evidence)
        with self._change(at, 'section_restored', section, evidence=evidence) as state:
            require_clear(self._restoration_blockers(state, section))
            if state.sections[section].restored:
                raise Blocked([Blocker('already_restored', section)])
            state.sections[section].restored = True
