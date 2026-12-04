"""In-memory shift coordination for a standalone maintenance exercise."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import RLock

from .ledger import Ledger, SectionStatus, Signal, Snapshot
from .permits import CrewPhase, Permit, PermitPhase, inventory
from .topology import Isolation
from .transfers import Transfer, TransferPhase


class ProposalStatus(str, Enum):
    PENDING = 'pending'
    EFFECTED = 'effected'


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


@dataclass(frozen=True)
class DutyConfirmation:
    """One party's signature over the exact final-scope fingerprint."""
    officer: str
    at: datetime
    fingerprint: tuple
    evidence: str


@dataclass
class HandoverProposal:
    """A duty-handover proposal shared by the outgoing and incoming officers.

    The three declared lists are the proposal document: the crews actually
    handed over, the still-open material instructions and the sections still
    awaiting a field hand-back.  ``declared_keys`` resolves those lists to the
    live responsibility keys used by the entanglement graph.
    """
    id: str
    permit: str
    initiator: str
    outgoing: str
    incoming: str
    crews: tuple[str, ...]
    instructions: tuple[str, ...]
    sections: tuple[str, ...]
    declared_keys: tuple[str, ...]
    created_at: datetime
    evidence: str | None = None
    status: ProposalStatus = ProposalStatus.PENDING
    confirmations: dict[str, DutyConfirmation] = field(default_factory=dict)
    effected_at: datetime | None = None
    effect_fingerprint: tuple | None = None
    effect_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class DutyResponsibility:
    """One live field responsibility and the officer currently answerable."""
    key: str
    kind: str
    subject: str
    permit: str | None
    officer: str | None
    scope: tuple[str, ...]


class Shift:
    def __init__(self, topology, duty_handover=False):
        self.topology = topology
        self._duty = bool(duty_handover)
        self._lock = RLock()
        self._ledger = Ledger(Snapshot(
            isolation=dict.fromkeys(topology.zones, Isolation.UNKNOWN),
            sections={name: SectionStatus() for name in topology.names},
        ))

    # -- responsibility keys -------------------------------------------------
    @staticmethod
    def crew_key(permit, crew):
        return f'crew:{permit}:{crew}'

    @staticmethod
    def handback_key(permit, section):
        return f'handback:{permit}:{section}'

    @staticmethod
    def vehicle_key(instruction):
        return f'vehicle:{instruction}'

    def _parse_key(self, key):
        if key.startswith('vehicle:'):
            return 'vehicle', key[len('vehicle:'):], None
        kind, permit, subject = key.split(':', 2)
        return kind, subject, permit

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

    # -- duty responsibility model -----------------------------------------
    # A live responsibility item is one of:
    #   crew:<permit>:<crew>      sections of a crew not yet cleared
    #   handback:<permit>:<sec>  a section whose field hand-over is unsigned
    #   vehicle:<instruction>    current footprint of an open material transfer
    # Two items are entangled when their scopes share a section, an isolation
    # zone or a protection boundary; entanglement is transitive.  Every
    # connected component must answer to a single duty officer.

    def _responsibility_items(self, state):
        items = {}
        for permit_id, permit in state.permits.items():
            for crew_name, crew in permit.crews.items():
                if crew.phase != CrewPhase.CLEARED:
                    items[self.crew_key(permit_id, crew_name)] = crew.sections
        for section_name, status in state.sections.items():
            for permit_id in status.pending_handover:
                items[self.handback_key(permit_id, section_name)] = frozenset((section_name,))
        for instruction, transfer in state.transfers.items():
            if transfer.phase != TransferPhase.CLOSED:
                items[self.vehicle_key(instruction)] = transfer.footprint
        return items

    def _entanglement_graph(self, items):
        keys = tuple(items)
        adjacency = {key: set() for key in keys}
        for index, left in enumerate(keys):
            for right in keys[index + 1:]:
                if self.topology.conflicts(items[left], items[right]):
                    adjacency[left].add(right)
                    adjacency[right].add(left)
        return adjacency

    @staticmethod
    def _closure(adjacency, seeds):
        seen = set()
        stack = list(seeds)
        while stack:
            key = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            stack.extend(adjacency.get(key, ()))
        return frozenset(seen)

    @staticmethod
    def _scope_fingerprint(keys, items):
        return tuple(sorted((key, tuple(sorted(items[key]))) for key in keys))

    def _resolve_owner(self, state, key):
        owner = state.duty.get(key)
        if owner:
            return owner
        kind, subject, permit = self._parse_key(key)
        if kind == 'vehicle':
            transfer = state.transfers.get(subject)
            if transfer is not None:
                return state.permit_duty.get(transfer.permit)
        return state.permit_duty.get(permit) if permit else None

    def _duty_presence_blockers(self, officer, subject):
        if not self._duty:
            return []
        if not isinstance(officer, str) or not officer.strip():
            return [Blocker('duty_officer_required', subject,
                            'duty handover is enabled and every field action must name the duty officer')]
        return []

    def _duty_scope_scan(self, state, officer, scope, ignore=frozenset()):
        """Require every live responsibility entangled with ``scope`` to belong to ``officer``.

        The scope passed in is the *resulting* scope of the action (for a
        reroute this is the new route's actual occupancy), so a route that
        would create a shared field responsibility under another officer is
        caught even though the old permit-claim check excludes the permit's
        own permit.
        """
        blockers = []
        ignored = set(ignore)
        for key, item_scope in sorted(self._responsibility_items(state).items()):
            if key in ignored:
                continue
            reasons = self.topology.conflicts(scope, item_scope)
            if not reasons:
                continue
            owner = self._resolve_owner(state, key)
            if owner != officer:
                detail = '; '.join(f'{code} {name}' for code, name in reasons)
                blockers.append(Blocker(
                    'duty_scope_entangled', key,
                    f'{detail}; duty officer is {owner or "unassigned"} while acting as {officer}'))
        return blockers

    def _duty_known_officers(self, state):
        officers = set(state.duty.values()) | set(state.permit_duty.values())
        for proposal in state.proposals.values():
            officers.add(proposal.outgoing)
            officers.add(proposal.incoming)
        return {officer for officer in officers if officer}

    def _duty_action_blockers(self, state, officer, subject, *, item_key=None,
                              scope=None, ignore=frozenset(), require_known=False):
        blockers = self._duty_presence_blockers(officer, subject)
        if blockers or not self._duty:
            return blockers
        officer = officer.strip()
        if require_known and officer not in self._duty_known_officers(state):
            blockers.append(Blocker('duty_officer_unknown', officer,
                                    'officer is not a registered duty officer for this exercise'))
        if item_key is not None:
            owner = self._resolve_owner(state, item_key)
            if owner != officer:
                blockers.append(Blocker(
                    'duty_not_responsible', item_key,
                    f'current duty officer is {owner or "unassigned"}; acting as {officer}'))
        if scope is not None:
            blockers.extend(self._duty_scope_scan(state, officer, scope, ignore))
        return blockers

    def duty_responsibilities(self, cutoff=None):
        """Current effective duty ownership for every live field responsibility."""
        with self._lock:
            state = self._ledger.snapshot(cutoff)
            items = self._responsibility_items(state)
            result = []
            for key in sorted(items):
                kind, subject, permit = self._parse_key(key)
                result.append(DutyResponsibility(
                    key=key,
                    kind=kind,
                    subject=subject,
                    permit=permit,
                    officer=self._resolve_owner(state, key),
                    scope=tuple(sorted(items[key])),
                ))
            return tuple(result)

    def duty_owners(self, cutoff=None):
        """Mapping of responsibility key -> duty officer at ``cutoff``."""
        return {item.key: item.officer for item in self.duty_responsibilities(cutoff)}

    def pending_section_handovers(self, cutoff=None):
        """Sections still waiting for a signed field hand-over."""
        state = self.snapshot(cutoff)
        return tuple(sorted((name, frozenset(status.pending_handover))
                            for name, status in state.sections.items()
                            if status.pending_handover))

    # -- duty handover proposals --------------------------------------------
    def proposals(self, cutoff=None):
        with self._lock:
            state = self._ledger.snapshot(cutoff)
            return tuple(state.proposals.values())

    def proposal(self, proposal_id, cutoff=None):
        with self._lock:
            state = self._ledger.snapshot(cutoff)
            if proposal_id not in state.proposals:
                raise KeyError(proposal_id)
            return state.proposals[proposal_id]

    def pending_proposals(self, cutoff=None):
        return tuple(proposal for proposal in self.proposals(cutoff)
                     if proposal.status == ProposalStatus.PENDING)

    def _proposal_evaluation(self, state, proposal):
        items = self._responsibility_items(state)
        declared = tuple(proposal.declared_keys)
        declared_set = set(declared)
        missing = [key for key in declared if key not in items]
        adjacency = self._entanglement_graph(items)
        closure = self._closure(adjacency, (key for key in declared if key in items))
        unmet = tuple(sorted(closure - declared_set))
        return {
            'items': items,
            'closure': closure,
            'unmet': unmet,
            'missing': missing,
            'fingerprint': self._scope_fingerprint(closure, items),
        }

    def _proposal_blockers(self, state, proposal):
        blockers = []
        evaluation = self._proposal_evaluation(state, proposal)
        for key in evaluation['missing']:
            blockers.append(Blocker('proposal_scope_changed', key,
                                    'listed responsibility is no longer live; open a new proposal'))
        for key in evaluation['unmet']:
            kind, subject, permit = self._parse_key(key)
            blockers.append(Blocker(
                'duty_entanglement', key,
                f'{kind} {subject} of permit {permit} is entangled with the declared scope '
                'through a shared section, isolation zone or protection boundary and must '
                'be handed over by the same proposal'))
        for party in (proposal.outgoing, proposal.incoming):
            confirmation = proposal.confirmations.get(party)
            if confirmation is None:
                blockers.append(Blocker('proposal_confirmation_missing', proposal.id, party))
            elif confirmation.fingerprint != evaluation['fingerprint']:
                blockers.append(Blocker('proposal_confirmation_stale', proposal.id,
                                       f'{party} signed an earlier scope; re-confirm the current scope'))
        for key in evaluation['closure']:
            owner = self._resolve_owner(state, key)
            if owner != proposal.outgoing:
                blockers.append(Blocker('duty_outgoing_mismatch', key,
                                       f'owner {owner or "unassigned"} is not the outgoing officer '
                                       f'{proposal.outgoing}'))
        return blockers

    def proposal_blockers(self, proposal_id, cutoff=None):
        with self._lock:
            state = self._ledger.snapshot(cutoff)
            proposal = state.proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(proposal_id)
            return tuple(sorted(set(self._proposal_blockers(state, proposal))))

    def propose_handover(self, at, proposal_id, permit, initiator, crews,
                         outgoing, incoming, instructions=None, sections=None,
                         evidence=None):
        if not self._duty:
            raise ValueError('duty handover is not enabled for this Shift')
        if not proposal_id or not isinstance(proposal_id, str):
            raise ValueError('proposal id is required')
        if not permit or not isinstance(permit, str):
            raise ValueError('permit is required')
        if not initiator or not isinstance(initiator, str):
            raise ValueError('an on-site initiating crew is required')
        crews = tuple(crews or ())
        if not crews or any(not isinstance(name, str) or not name for name in crews):
            raise ValueError('at least one named crew is required')
        if initiator not in crews:
            raise ValueError('the initiating crew must be among the transferred crews')
        if not isinstance(outgoing, str) or not outgoing.strip() \
                or not isinstance(incoming, str) or not incoming.strip():
            raise ValueError('both outgoing and incoming duty officers are required')
        if outgoing.strip() == incoming.strip():
            raise ValueError('outgoing and incoming duty officers must differ')
        if evidence is not None and not isinstance(evidence, str):
            raise ValueError('evidence must be a string')

        with self._change(at, 'duty_proposal_created', proposal_id, permit, initiator,
                          evidence=evidence) as state:
            if proposal_id in state.proposals:
                raise ValueError(f'duplicate proposal {proposal_id}')
            if permit not in state.permits:
                raise KeyError(permit)
            ticket = state.permits[permit]
            if initiator not in ticket.crews:
                raise KeyError(initiator)
            if ticket.crews[initiator].phase != CrewPhase.ON_SITE:
                raise Blocked([Blocker('initiator_not_on_site', initiator, permit)])

            crew_names = []
            crew_scopes = []
            for crew_name in crews:
                if crew_name not in ticket.crews:
                    raise KeyError(crew_name)
                team = ticket.crews[crew_name]
                if team.phase == CrewPhase.CLEARED:
                    raise Blocked([Blocker('crew_cleared', crew_name, permit)])
                crew_names.append(crew_name)
                crew_scopes.append(team.sections)
            selected_crew_scope = frozenset().union(*crew_scopes)

            if instructions is None:
                instruction_names = tuple(sorted(
                    instruction for instruction, transfer in state.transfers.items()
                    if transfer.permit == permit and transfer.phase != TransferPhase.CLOSED
                    and self.topology.conflicts(transfer.footprint, selected_crew_scope)))
            else:
                instruction_names = tuple(instructions)
            instruction_keys = []
            for instruction in instruction_names:
                transfer = state.transfers.get(instruction)
                if transfer is None or transfer.permit != permit:
                    raise KeyError(instruction)
                if transfer.phase == TransferPhase.CLOSED:
                    raise Blocked([Blocker('transfer_closed', instruction, permit)])
                instruction_keys.append(self.vehicle_key(instruction))

            if sections is None:
                section_names = tuple(sorted(
                    name for name in selected_crew_scope
                    if permit in state.sections[name].pending_handover))
            else:
                section_names = tuple(sections)
            section_keys = []
            for name in section_names:
                if name not in state.sections:
                    raise KeyError(name)
                if permit not in state.sections[name].pending_handover:
                    raise Blocked([Blocker('handover_not_pending', name, permit)])
                section_keys.append(self.handback_key(permit, name))

            proposal = HandoverProposal(
                id=proposal_id,
                permit=permit,
                initiator=initiator,
                outgoing=outgoing.strip(),
                incoming=incoming.strip(),
                crews=tuple(crew_names),
                instructions=instruction_names,
                sections=tuple(section_names),
                declared_keys=tuple(
                    [self.crew_key(permit, name) for name in crew_names]
                    + section_keys + instruction_keys),
                created_at=at,
                evidence=evidence,
            )
            state.proposals[proposal_id] = proposal
        return self.proposal(proposal_id)

    def confirm_handover(self, at, proposal_id, officer, evidence):
        require_evidence(evidence)
        if not isinstance(officer, str) or not officer.strip():
            raise ValueError('duty officer is required')
        with self._change(at, 'duty_proposal_confirmed', proposal_id, officer.strip(),
                          evidence=evidence) as state:
            proposal = state.proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(proposal_id)
            if proposal.status != ProposalStatus.PENDING:
                raise Blocked([Blocker('proposal_not_pending', proposal_id, proposal.status.value)])
            officer = officer.strip()
            if officer not in (proposal.outgoing, proposal.incoming):
                raise Blocked([Blocker('proposal_party_mismatch', proposal_id, officer)])
            evaluation = self._proposal_evaluation(state, proposal)
            proposal.confirmations[officer] = DutyConfirmation(
                officer=officer,
                at=at,
                fingerprint=evaluation['fingerprint'],
                evidence=evidence,
            )
        return self.proposal(proposal_id)

    def effect_handover(self, at, proposal_id):
        with self._change(at, 'duty_handover_effected', proposal_id) as state:
            proposal = state.proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(proposal_id)
            if proposal.status != ProposalStatus.PENDING:
                raise Blocked([Blocker('proposal_not_pending', proposal_id, proposal.status.value)])
            blockers = self._proposal_blockers(state, proposal)
            require_clear(blockers)
            evaluation = self._proposal_evaluation(state, proposal)
            for key in evaluation['closure']:
                state.duty[key] = proposal.incoming
            proposal.status = ProposalStatus.EFFECTED
            proposal.effected_at = at
            proposal.effect_fingerprint = evaluation['fingerprint']
            proposal.effect_keys = tuple(sorted(evaluation['closure']))
        return self.proposal(proposal_id)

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

    def grant(self, at, permit, crews, duty_officer=None):
        crews = deepcopy(dict(crews))
        if not permit or not crews or any(not name for name in crews):
            raise ValueError('permit and named crews are required')
        if any(crew.phase != CrewPhase.RESERVED for crew in crews.values()):
            raise ValueError('new crews must be reserved')
        if self._duty and not (isinstance(duty_officer, str) and duty_officer.strip()):
            raise Blocked([Blocker('duty_officer_required', permit,
                                  'duty handover is enabled; register the initial duty officer')])
        candidate = Permit(crews)
        with self._change(at, 'permit_granted', permit) as state:
            if permit in state.permits:
                raise ValueError(f'duplicate permit {permit}')
            require_clear(self._isolation_blockers(state, candidate.footprint)
                          + self._claims(state, candidate.footprint))
            state.permits[permit] = candidate
            if self._duty:
                officer = duty_officer.strip()
                state.permit_duty[permit] = officer
                for crew_name in crews:
                    state.duty[self.crew_key(permit, crew_name)] = officer

    def _entry_blockers(self, state, permit, crew, officer=None):
        candidate = state.permits[permit]
        team = candidate.crews[crew]
        blockers = []
        if candidate.handing_over:
            blockers.append(Blocker('permit_in_handover', permit))
        if team.phase != CrewPhase.RESERVED:
            blockers.append(Blocker('crew_' + team.phase.value, crew))
        blockers += self._isolation_blockers(state, team.sections)
        blockers += self._claims(state, team.sections, permit=permit)
        blockers += self._evidence_blockers(state, team.sections, permit)
        blockers += self._duty_action_blockers(
            state, officer, self.crew_key(permit, crew),
            item_key=self.crew_key(permit, crew))
        return blockers

    def entry_blockers(self, permit, crew, cutoff=None, officer=None):
        return tuple(sorted(set(self._entry_blockers(
            self.snapshot(cutoff), permit, crew, officer))))

    def enter(self, at, permit, crew, officer=None):
        with self._change(at, 'crew_entered', permit, crew) as state:
            require_clear(self._entry_blockers(state, permit, crew, officer))
            team = state.permits[permit].crews[crew]
            team.phase = CrewPhase.ON_SITE
            self._invalidate(state, team.sections)
            for name in team.sections:
                state.sections[name].pending_handover.add(permit)
                if self._duty:
                    state.duty[self.handback_key(permit, name)] = officer.strip()

    def begin_handover(self, at, permit, officer=None):
        with self._change(at, 'handover_started', permit) as state:
            candidate = state.permits[permit]
            if candidate.phase != PermitPhase.ACTIVE:
                raise Blocked([Blocker('permit_not_active', permit)])
            # The ticket-wide clearance flag changes workflow gates for every
            # crew under the permit, so in duty mode it may only be raised by
            # an officer who answers for the permit's whole live footprint;
            # a split permit must be cleared component by component instead.
            require_clear(self._duty_action_blockers(
                state, officer, f'begin_handover:{permit}', scope=candidate.footprint))
            candidate.handing_over = True

    def clear_crew(self, at, permit, crew, returned_tools, evidence, officer=None):
        require_evidence(evidence)
        returned_tools = inventory(returned_tools)
        with self._change(at, 'crew_cleared', permit, crew, evidence=evidence) as state:
            candidate = state.permits[permit]
            team = candidate.crews[crew]
            require_clear(self._duty_action_blockers(
                state, officer, self.crew_key(permit, crew),
                item_key=self.crew_key(permit, crew)))
            if team.phase != CrewPhase.ON_SITE:
                raise Blocked([Blocker('crew_not_on_site', crew)])
            if returned_tools != team.tools:
                raise Blocked([Blocker('tool_inventory_mismatch', crew)])
            team.phase = CrewPhase.CLEARED
            self._invalidate(state, team.sections)

    def withdraw_reservation(self, at, permit, crew, evidence, officer=None):
        require_evidence(evidence)
        with self._change(at, 'reservation_withdrawn', permit, crew, evidence=evidence) as state:
            team = state.permits[permit].crews[crew]
            require_clear(self._duty_action_blockers(
                state, officer, self.crew_key(permit, crew),
                item_key=self.crew_key(permit, crew)))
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

    def dispatch_blockers(self, permit, route, cutoff=None, officer=None):
        route = self.topology.route(route)
        state = self.snapshot(cutoff)
        blockers = self._dispatch_blockers(state, permit, route)
        blockers += self._duty_action_blockers(
            state, officer, f'dispatch_preflight:{permit}', scope=route)
        return tuple(sorted(set(blockers)))

    def dispatch(self, at, instruction, permit, route, materials, officer=None):
        route = self.topology.route(route)
        if not instruction or not isinstance(materials, str) or not materials.strip():
            raise ValueError('instruction and materials are required')
        with self._change(at, 'transfer_dispatched', instruction, permit) as state:
            if instruction in state.transfers:
                raise ValueError(f'duplicate instruction {instruction}')
            blockers = self._dispatch_blockers(state, permit, route)
            blockers += self._duty_action_blockers(
                state, officer, f'dispatch:{instruction}', scope=route)
            require_clear(blockers)
            state.transfers[instruction] = Transfer(permit, route, materials)
            self._invalidate(state, route)
            if self._duty:
                state.duty[self.vehicle_key(instruction)] = officer.strip()

    def reroute(self, at, instruction, route, officer=None):
        route = self.topology.route(route)
        with self._change(at, 'transfer_rerouted', instruction) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.DISPATCHED:
                raise Blocked([Blocker('transfer_not_in_transit', instruction)])
            blockers = self._dispatch_blockers(state, transfer.permit, route, instruction)
            vehicle_key = self.vehicle_key(instruction)
            # Ownership of the instruction is checked explicitly, and the
            # route is judged by its POST-reroute actual occupancy against
            # every live responsibility (including same-permit crews and
            # unsigned section hand-backs that _claims excludes).
            blockers += self._duty_action_blockers(
                state, officer, f'reroute:{instruction}',
                item_key=vehicle_key, scope=route, ignore=frozenset((vehicle_key,)))
            require_clear(blockers)
            self._invalidate(state, transfer.footprint | set(route))
            transfer.route = route

    def confirm_arrival(self, at, instruction, receipt, officer=None):
        require_evidence(receipt)
        with self._change(at, 'transfer_arrived', instruction, evidence=receipt) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.DISPATCHED:
                raise Blocked([Blocker('transfer_not_in_transit', instruction)])
            vehicle_key = self.vehicle_key(instruction)
            require_clear(self._duty_action_blockers(
                state, officer, vehicle_key, item_key=vehicle_key))
            self._invalidate(state, transfer.footprint)
            transfer.receipt = receipt
            transfer.phase = TransferPhase.ARRIVED

    def close_transfer(self, at, instruction, evidence, officer=None):
        require_evidence(evidence)
        with self._change(at, 'transfer_closed', instruction, evidence=evidence) as state:
            transfer = state.transfers[instruction]
            if transfer.phase != TransferPhase.ARRIVED:
                raise Blocked([Blocker('transfer_not_arrived', instruction)])
            vehicle_key = self.vehicle_key(instruction)
            require_clear(self._duty_action_blockers(
                state, officer, vehicle_key, item_key=vehicle_key))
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

    def handover_blockers(self, section, permit, cutoff=None, officer=None):
        state = self.snapshot(cutoff)
        blockers = self._evidence_recording_blockers(state, section, permit)
        handback_key = self.handback_key(permit, section)
        blockers += self._duty_action_blockers(
            state, officer, handback_key, item_key=handback_key)
        return tuple(sorted(set(blockers)))

    def handover_ready_sections(self, permit, cutoff=None):
        state = self.snapshot(cutoff)
        if permit not in state.permits:
            raise KeyError(permit)
        return frozenset(name for name, status in state.sections.items()
                         if permit in status.pending_handover
                         and not self._evidence_recording_blockers(state, name, permit))

    def handover(self, at, section, permit, evidence, officer=None):
        require_evidence(evidence)
        with self._change(at, 'section_handed_over', section, permit, evidence=evidence) as state:
            duty_blockers = self._duty_action_blockers(
                state, officer, self.handback_key(permit, section),
                item_key=self.handback_key(permit, section))
            require_clear(self._evidence_recording_blockers(state, section, permit)
                          + duty_blockers)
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

    def restoration_blockers(self, section, cutoff=None, officer=None):
        state = self.snapshot(cutoff)
        blockers = self._restoration_blockers(state, section)
        blockers += self._duty_action_blockers(
            state, officer, f'restore:{section}', scope=(section,), require_known=True)
        return tuple(sorted(set(blockers)))

    def restore(self, at, section, evidence, officer=None):
        require_evidence(evidence)
        with self._change(at, 'section_restored', section, evidence=evidence) as state:
            blockers = self._restoration_blockers(state, section)
            blockers += self._duty_action_blockers(
                state, officer, f'restore:{section}', scope=(section,),
                require_known=True)
            require_clear(blockers)
            if state.sections[section].restored:
                raise Blocked([Blocker('already_restored', section)])
            state.sections[section].restored = True
