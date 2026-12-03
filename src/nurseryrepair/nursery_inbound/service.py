import json

from ..storage import Problem, encoded, key, whole
from .changes import (conflict_impact, consolidate, describe_units, plan_publication,
                      restore_heads, visible_entries)
from ..read_catalog import SnapshotReaders


class NurseryInboundCatalog:
    def __init__(self):
        self.snapshots = SnapshotReaders(visible_entries)

    def stage(self, nursery_register_transaction, supply_sheet_form):
        batch = key(supply_sheet_form.get('draft'),'draft')
        cursor = whole(supply_sheet_form.get('expected_generation'),'expected_generation')
        live = nursery_register_transaction.edition('catalog')
        base = live if live.generation == cursor else nursery_register_transaction.edition('catalog',generation=cursor)
        if cursor and not base.generation:
            raise Problem('unknown_generation',str(cursor),404)
        if live.generation != cursor:
            exists = nursery_register_transaction.sql.execute('SELECT 1 FROM drafts WHERE draft_id=?',(batch,)).fetchone()
            if not exists:
                raise Problem('stale_generation',f'catalog head is {live.generation}',409)
        amended, refused, good = consolidate(supply_sheet_form.get('changes'),base.value or {})
        units = describe_units(supply_sheet_form.get('changes'), good, base.value or {}, supply_sheet_form)
        nursery_register_transaction.draft(batch,cursor,{
            'snapshot':amended,'updates':good,'refused':refused,'units':units})
        return {'draft':batch,'base':cursor,'updated':good,'rejected':refused,'units':units}

    def publish(self, nursery_register_transaction, supply_sheet_form):
        seedling_reference = key(supply_sheet_form.get('draft'), 'draft')
        effective = whole(supply_sheet_form.get('effective_at'), 'effective_at')
        base, draft, published, stored_reply = nursery_register_transaction.prepared(seedling_reference)
        if published is not None:
            # Retries replay the first answer verbatim and never mint a edition.
            if stored_reply is not None:
                first_reply = stored_reply
                if effective != first_reply['edition']['starts']:
                    raise Problem('publication_conflict', seedling_reference, 409)
                return first_reply
            nursery_register_edition = nursery_register_transaction.edition('catalog', generation=published)
            if effective != nursery_register_edition.starts:
                raise Problem('publication_conflict', seedling_reference, 409)
            return {'draft': seedling_reference, 'edition': nursery_register_edition.marker}
        if not draft['updates']:
            raise Problem('no_catalog_changes', 'the draft has no publishable changes', 409)

        head = nursery_register_transaction.edition('catalog')
        conflict_policy = key(supply_sheet_form.get('conflict_policy', 'partial'), 'conflict_policy')
        if conflict_policy not in ('partial', 'fail'):
            raise Problem('invalid_conflict_policy', conflict_policy, 400)

        if head.generation == base:
            # No concurrent edition moved the head past the draft's base.
            merged = draft['snapshot']
            committed = list(draft['updates'])
            conflicts = []
            unit_outcomes = [{'group': unit.get('group'), 'kind': unit.get('kind', 'batch'),
                              'identifiers': unit.get('identifiers') or unit.get('legs', []),
                              'legs': list(unit.get('legs', ())), 'status': 'applied'}
                             for unit in draft.get('units', ())]
            rebased = False
        else:
            if conflict_policy == 'fail':
                # Operator opted into the strict optimistic-concurrency fence.
                raise Problem('stale_generation', f'catalog head is {head.generation}', 409)
            base_edition = nursery_register_transaction.edition('catalog', generation=base)
            merged, committed, conflicts, unit_outcomes = plan_publication(
                base_edition.value or {}, head.value or {}, draft)
            rebased = True
            if not committed:
                # Every intended batch collided with a newer edition: keep the
                # strict generation fence of the original TRAP-26 behaviour.
                raise Problem('stale_generation', f'catalog head is {head.generation}', 409)

        grower_result = nursery_register_transaction.append('catalog', head.generation, effective, merged)
        impact = conflict_impact(conflicts)
        reply = {
            'draft': seedling_reference,
            'edition': grower_result.marker,
            'generation': grower_result.generation,
            'base': base,
            'rebased': rebased,
            'applied': committed,
            'updated': committed,
            'committed': committed,
            'rejected': list(draft.get('refused', ())),
            'conflicts': conflicts,
            'units': unit_outcomes,
            'impact': impact,
            'affected': impact['identifiers'],
            'affected_identifiers': impact['identifiers'],
            'blocked': impact['identifiers'],
            'blocked_identifiers': impact['identifiers'],
            'partial': bool(conflicts),
        }
        nursery_register_transaction.mark_promoted(seedling_reference, grower_result.generation, reply)
        return json.loads(encoded(reply))

    def restore(self, nursery_register_transaction, supply_sheet_form):
        desired = whole(supply_sheet_form.get('target_generation'), 'target_generation', 1)
        baseline = nursery_register_transaction.edition('catalog', generation=desired)
        if baseline.generation == 0:
            raise Problem('unknown_generation', str(desired), 404)
        latest = nursery_register_transaction.edition('catalog')
        head = restore_heads(baseline.value, latest.value)
        nursery_register_edition = nursery_register_transaction.append('catalog', supply_sheet_form.get('expected_generation'), supply_sheet_form.get('effective_at'), head)
        return {'restored_from': desired, 'edition': nursery_register_edition.marker}

    def at(self, nursery_register_transaction, at):
        nursery_register_version = nursery_register_transaction.edition('catalog', at=at)
        return nursery_register_version.marker, self.snapshots.load(nursery_register_version)
