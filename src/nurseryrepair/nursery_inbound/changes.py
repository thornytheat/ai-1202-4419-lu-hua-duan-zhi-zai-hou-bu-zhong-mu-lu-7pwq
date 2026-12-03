from collections import defaultdict
from dataclasses import asdict

from ..storage import Problem, as_object, key, many, whole
from .contracts import NurseryInboundChange, NurseryInboundEntry
from ..planting_intent.service import token_values


# Conflict codes are stable contracts for operators and downstream tests.
LATE_AFTER_WITHDRAWAL = 'late_registration_after_withdrawal'
STALE_WITHDRAWAL = 'stale_withdrawal_against_newer_record'
STALE_SEQUENCE = 'stale_row_sequence'
DUPLICATE_CONCURRENT = 'duplicate_concurrent_change'
CONCURRENT_BATCH = 'concurrent_batch_conflict'

_CONFLICT_PRIORITY = {
    LATE_AFTER_WITHDRAWAL: 0,
    STALE_WITHDRAWAL: 1,
    STALE_SEQUENCE: 2,
    DUPLICATE_CONCURRENT: 3,
    CONCURRENT_BATCH: 4,
}

# Optional coupling markers accepted on change rows and on the stage document.
_GROUP_FIELDS = ('swap', 'swap_id', 'swap_group', 'swap_batch', 'batch_swap', 'batch_swap_id',
                 'change_group', 'change_set', 'change_set_id', 'batch_group', 'group')
_LINK_FIELDS = ('replaces', 'replacement', 'replaces_identifier', 'replacement_of', 'replacement_batch',
                 'old_identifier', 'old_batch', 'retired_identifier', 'replaced_by', 'successor',
                 'new_identifier', 'new_batch', 'swap_with')


def change_linkage(nursery_register_row):
    """Extract explicit swap coupling without rejecting an otherwise valid row."""
    group = None
    for field in _GROUP_FIELDS:
        value = nursery_register_row.get(field)
        if isinstance(value, str) and value.strip():
            group = value.strip()
            break
    links = []
    for field in _LINK_FIELDS:
        value = nursery_register_row.get(field)
        if isinstance(value, str) and value.strip():
            reference = value.strip()
            if reference and reference not in links:
                links.append(reference)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip() and item.strip() not in links:
                    links.append(item.strip())
    return group, tuple(links)


def change_feed(nursery_register_rows):
    accepted = defaultdict(list)
    supply_sheet_rejects = []
    for line, raw in enumerate(many(nursery_register_rows, 'changes'), 1):
        try:
            nursery_register_row = as_object(raw, 'change')
            seedling_reference = key(nursery_register_row.get('identifier'), 'identifier')
            operation = nursery_register_row.get('operation')
            sequence = whole(nursery_register_row.get('sequence'), 'sequence', 1)
            if operation not in ('upsert', 'withdraw'):
                raise Problem('bad_operation', 'use upsert or withdraw')
            seedling = NurseryInboundEntry.read(nursery_register_row) if operation == 'upsert' else None
            group, links = change_linkage(nursery_register_row)
            accepted[seedling_reference].append(
                NurseryInboundChange(line, seedling_reference, sequence, seedling, group, links))
        except Problem as error:
            supply_sheet_rejects.append({'row': line, 'reason': error.code})
    return accepted, supply_sheet_rejects


def consolidate(nursery_register_rows, nursery_register_previous):
    accepted, supply_sheet_rejects = change_feed(nursery_register_rows)
    merged = {seedling_reference: dict(state) for seedling_reference, state in nursery_register_previous.items()}
    applied = []
    for seedling_reference, changes in sorted(accepted.items()):
        sequence = max(change.sequence for change in changes)
        latest = [change for change in changes if change.sequence == sequence]
        if any(change.entry != latest[0].entry for change in latest[1:]):
            supply_sheet_rejects.extend({'row': change.row, 'reason': 'conflicting_change'} for change in latest)
            continue
        winner = latest[0]
        next_version = {'sequence': sequence, 'entry': asdict(winner.entry) if winner.entry else None}
        old = merged.get(seedling_reference)
        if old and sequence <= old['sequence']:
            same = NurseryInboundEntry.from_snapshot(old['entry']) if old['entry'] is not None else None
            if sequence != old['sequence'] or same != winner.entry:
                supply_sheet_rejects.append({'row': winner.row, 'reason': 'stale_row_sequence'})
            continue
        merged[seedling_reference] = next_version
        applied.append(seedling_reference)
    return merged, sorted(supply_sheet_rejects, key=lambda rejection: rejection['row']), applied


def restore_heads(prior, latest):
    reset = {seedling_ref: {'sequence': nursery_register_row['sequence'], 'entry': None} for seedling_ref, nursery_register_row in latest.items()}
    for seedling_ref, seedling in prior.items():
        seq = max(seedling['sequence'], reset.get(seedling_ref, {}).get('sequence', 0))
        reset[seedling_ref] = {'sequence':seq, 'entry':seedling['entry']}
    return reset


def visible_entries(nursery_register_version):
    source = nursery_register_version.value or {}
    return tuple(NurseryInboundEntry.from_snapshot(item['entry']) for _, item in sorted(source.items()) if item['entry'] is not None)


# ---------------------------------------------------------------------------
# Conflict-aware issuance planning
# ---------------------------------------------------------------------------

class _UnionFind:
    def __init__(self):
        self.parent = {}

    def add(self, node):
        self.parent.setdefault(node, node)

    def find(self, node):
        self.add(node)
        root = node
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[node] != node:
            self.parent[node], node = root, self.parent[node]
        return root

    def union(self, left, right):
        self.add(left)
        self.add(right)
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            # Stable roots keep the persisted unit order deterministic.
            self.parent[max(left_root, right_root)] = min(left_root, right_root)


def _entry_text(entry):
    return set(token_values(' '.join((entry.batch_label, entry.planting_conditions, *entry.species_terms))))


def replacement_affinity(old_entry, new_entry):
    """Heuristic evidence that a withdraw and an upsert are one replacement batch."""
    if old_entry is None or new_entry is None:
        return 0
    score = 0
    if old_entry.batch_label == new_entry.batch_label:
        score += 5
    if old_entry.source == new_entry.source:
        score += 2
    if old_entry.grower_cooperative == new_entry.grower_cooperative:
        score += 2
    if old_entry.delivery_district == new_entry.delivery_district:
        score += 1
    if old_entry.propagation_type == new_entry.propagation_type:
        score += 1
    old_terms, new_terms = _entry_text(old_entry), _entry_text(new_entry)
    if old_terms and new_terms:
        overlap = len(old_terms & new_terms) / max(1, min(len(old_terms), len(new_terms)))
        score += round(3 * overlap, 3)
    return score


REPLACEMENT_AFFINITY = 5


def _document_swap_edges(form, union):
    """Top-level swap declarations such as {"swaps": [{"old": "a", "new": "b"}]}."""
    endpoints = set()
    declarations = []
    if isinstance(form, dict):
        for key in ('swaps', 'replacements', 'batch_swaps'):
            value = form.get(key)
            if isinstance(value, list):
                declarations.extend(value)
        groups = form.get('groups') or form.get('change_groups')
        if isinstance(groups, dict):
            for members in groups.values():
                if isinstance(members, list) and members and isinstance(members[0], str):
                    for member in members[1:]:
                        if isinstance(member, str):
                            union.union(members[0], member)
                            endpoints.update((members[0], member))
        elif isinstance(groups, list):
            for members in groups:
                if isinstance(members, list) and members and isinstance(members[0], str):
                    for member in members[1:]:
                        if isinstance(member, str):
                            union.union(members[0], member)
                            endpoints.update((members[0], member))
    for declaration in declarations:
        if isinstance(declaration, str):
            continue
        if not isinstance(declaration, dict):
            continue
        old = declaration.get('old') or declaration.get('old_identifier') or declaration.get('withdraw') or declaration.get('retired')
        new = declaration.get('new') or declaration.get('new_identifier') or declaration.get('upsert') or declaration.get('replacement') or declaration.get('identifier')
        if isinstance(old, str) and isinstance(new, str) and old.strip() and new.strip():
            old, new = old.strip(), new.strip()
            union.union(old, new)
            endpoints.update((old, new))
    return endpoints


def describe_units(nursery_register_rows, applied, base_value=None, document=None):
    """Group the draft's accepted intents into atomic issuance units.

    A unit is either a standalone batch or a coupled 撤旧补新 swap.  Coupling is
    taken from explicit markers/links/top-level declarations and, absent those,
    from strong content affinity between a retired and a replacement record.
    """
    accepted, _ = change_feed(nursery_register_rows)
    base_value = base_value or {}
    metadata = {}
    union = _UnionFind()
    explicit = set()
    for reference in applied:
        changes = accepted.get(reference, ())
        winner = max(changes, key=lambda change: change.sequence) if changes else None
        if winner is None:
            metadata[reference] = {'operation': 'upsert', 'sequence': 0, 'row': None,
                                    'group': None, 'links': ()}
            union.add(reference)
            continue
        metadata[reference] = {
            'operation': 'withdraw' if winner.entry is None else 'upsert',
            'sequence': winner.sequence, 'row': winner.row,
            'group': winner.group, 'links': tuple(winner.links),
            'entry': winner.entry,
        }
        union.add(reference)
        if winner.group:
            explicit.add(reference)
            for other in applied:
                other_winners = accepted.get(other, ())
                other_winner = max(other_winners, key=lambda change: change.sequence) if other_winners else None
                if other_winner is not None and other_winner.group == winner.group:
                    union.union(reference, other)
                    explicit.add(other)
        for target in winner.links:
            union.union(reference, target)
            explicit.update((reference, target))
    explicit.update(_document_swap_edges(document or {}, union))

    # Conservative implicit pairing: only strongly related retire/replace pairs
    # that carry no explicit coupling at all (an explicit swap is authoritative).
    withdrawals = [ref for ref, meta in metadata.items() if meta['operation'] == 'withdraw']
    upserts = [ref for ref, meta in metadata.items() if meta['operation'] == 'upsert']
    candidates = []
    for old_ref in withdrawals:
        if old_ref in explicit:
            continue
        old_state = base_value.get(old_ref) or {}
        old_entry = NurseryInboundEntry.from_snapshot(old_state['entry']) if old_state.get('entry') is not None else None
        if old_entry is None:
            continue
        for new_ref in upserts:
            if new_ref in explicit:
                continue
            new_entry = metadata[new_ref].get('entry')
            score = replacement_affinity(old_entry, new_entry)
            if score >= REPLACEMENT_AFFINITY:
                candidates.append((score, old_ref, new_ref))
    for score, old_ref, new_ref in sorted(candidates, key=lambda item: (-item[0], item[1], item[2])):
        if union.find(old_ref) != union.find(new_ref):
            union.union(old_ref, new_ref)

    units = []
    seen_roots = set()
    for reference in applied:
        root = union.find(reference)
        if root in seen_roots:
            continue
        seen_roots.add(root)
        legs = [leg for leg in applied if union.find(leg) == root]
        identifiers = sorted(node for node in union.parent if union.find(node) == root)
        group = next((metadata[leg]['group'] for leg in legs if metadata[leg].get('group')), None)
        coupled = len(identifiers) > 1 or bool(group) or any(metadata[leg]['links'] for leg in legs)
        units.append({'group': group, 'kind': 'batch_swap' if coupled else 'batch',
                      'identifiers': identifiers, 'legs': list(legs)})
    return units


def _operation(state):
    return 'withdraw' if state is not None and state.get('entry') is None else 'upsert' if state is not None else 'absent'


def classify_lot(reference, draft_state, base_state, head_state):
    """Return (reason or None, per-lot report) for one draft intent."""
    draft_sequence = whole(draft_state.get('sequence'), 'sequence', 0)
    head_sequence = whole(head_state.get('sequence'), 'sequence', 0) if head_state else 0
    draft_withdrawn = draft_state.get('entry') is None
    head_withdrawn = head_state is not None and head_state.get('entry') is None
    report = {
        'identifier': reference,
        'draft_operation': 'withdraw' if draft_withdrawn else 'upsert',
        'head_operation': _operation(head_state),
        'draft_sequence': draft_sequence,
        'head_sequence': head_sequence,
    }
    if head_state == base_state:
        # No concurrent edition touched this lot: the draft's cursor must still advance.
        if head_state is not None and draft_sequence <= head_sequence:
            report['reason'] = STALE_SEQUENCE
            return STALE_SEQUENCE, report
        report['reason'] = None
        return None, report
    # The current head diverged from the draft's base on this lot.
    if head_withdrawn and not draft_withdrawn and draft_sequence <= head_sequence:
        reason = LATE_AFTER_WITHDRAWAL
    elif draft_withdrawn and not head_withdrawn and draft_sequence <= head_sequence:
        reason = STALE_WITHDRAWAL
    elif draft_state == head_state:
        reason = DUPLICATE_CONCURRENT
    else:
        reason = CONCURRENT_BATCH
    report['reason'] = reason
    return reason, report


def plan_publication(base_value, current_value, body):
    """Rebase a staged draft onto the current catalog head.

    Clean lots are overlaid; a lot touched by a concurrent edition is a
    conflict.  Conflicts are evaluated per atomic unit so a 撤旧补新 swap is
    never split into a half-applied pair that would list one stock twice.
    Returns merged catalog value, committed identifiers, conflict reports and
    per-unit outcome descriptors.
    """
    snapshot = body.get('snapshot') or {}
    touched = tuple(body.get('updates') or ())
    stored_units = body.get('units') or ()

    units = []
    covered = set()
    for unit in stored_units:
        legs = [reference for reference in unit.get('legs', ()) if reference in touched]
        if not legs:
            continue
        identifiers = sorted(set(unit.get('identifiers') or ()) | set(legs))
        units.append({'group': unit.get('group'), 'kind': unit.get('kind') or ('batch_swap' if len(identifiers) > 1 else 'batch'),
                      'identifiers': identifiers, 'legs': legs})
        covered.update(legs)
    for reference in touched:
        if reference not in covered:
            units.append({'group': None, 'kind': 'batch', 'identifiers': [reference], 'legs': [reference]})

    decisions = {}
    for reference in touched:
        decisions[reference] = classify_lot(
            reference, snapshot[reference], (base_value or {}).get(reference), (current_value or {}).get(reference))

    merged = {reference: dict(state) for reference, state in (current_value or {}).items()}
    committed = []
    conflicts = []
    unit_outcomes = []
    for unit in units:
        leg_reports = []
        bad = []
        for reference in unit['legs']:
            reason, report = decisions[reference]
            leg_reports.append(report)
            if reason is not None:
                bad.append((reference, reason))
        identifiers = unit['identifiers']
        if bad:
            primary = next((reference for reference, _ in bad), unit['legs'][0])
            reason = min((reason for _, reason in bad), key=lambda code: _CONFLICT_PRIORITY.get(code, 99))
            conflict = {
                'reason': reason,
                'code': reason,
                'group': unit['group'],
                'kind': unit['kind'],
                'identifier': primary,
                'identifiers': identifiers,
                'affected': identifiers,
                'affected_identifiers': identifiers,
                'batches': identifiers,
                'legs': leg_reports,
                'detail': f'conflict affects {len(identifiers)} nursery batch(es): {", ".join(identifiers)}; '
                          f'the coupled unit was held instead of split',
            }
            conflicts.append(conflict)
            unit_outcomes.append({'group': unit['group'], 'kind': unit['kind'], 'identifiers': identifiers,
                                 'legs': list(unit['legs']), 'status': 'held', 'conflict_reason': reason})
        else:
            for reference in unit['legs']:
                merged[reference] = {key: (list(value) if isinstance(value, list) else value)
                                      for key, value in snapshot[reference].items()}
                committed.append(reference)
            unit_outcomes.append({'group': unit['group'], 'kind': unit['kind'], 'identifiers': identifiers,
                                 'legs': list(unit['legs']), 'status': 'applied'})

    order = {reference: position for position, reference in enumerate(touched)}
    committed = sorted(set(committed), key=lambda reference: order.get(reference, 1 << 30))
    conflicts.sort(key=lambda conflict: (conflict['identifier'], conflict['reason']))
    return merged, committed, conflicts, unit_outcomes


def conflict_impact(conflicts):
    affected = sorted({identifier for conflict in conflicts for identifier in conflict['affected']})
    by_reason = defaultdict(list)
    for conflict in conflicts:
        by_reason[conflict['reason']].extend(conflict['affected'])
    return {'identifiers': affected,
            'by_reason': {reason: sorted(set(identifiers)) for reason, identifiers in sorted(by_reason.items())}}
