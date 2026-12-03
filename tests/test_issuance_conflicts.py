from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from nurseryrepair.desk import NurseryDesk
from nurseryrepair.fixtures import load_scenario, load_settings, stage_initial
from nurseryrepair.storage import NurseryLedger, Problem
from nurseryrepair.nursery_inbound.service import NurseryInboundCatalog


def row(identifier, sequence=2, **overrides):
    """A valid catalog change row in the style of sample_data/working_register.json."""
    data = {
        'operation': 'upsert',
        'sequence': sequence,
        'identifier': identifier,
        'title': f'绿化补种登记苗-{identifier}',
        'detail': f'{identifier} 的登记详情，供补种编排使用。',
        'source': '登记点9',
        'district': '北区',
        'category': '育苗方式甲',
        'partner': 'compatible-primer',
        'tags': ['绿化补种', '灾后绿化'],
        'audience': ['public'],
        'opens': 1780000000,
        'closes': 2051193600,
        'capacity': 6,
        'units': 4.0,
        'fallback': 4,
        'quality': 0.9,
        'flags': [],
    }
    data.update(overrides)
    return data


def withdrawal(identifier, sequence=2, **overrides):
    data = {'identifier': identifier, 'operation': 'withdraw', 'sequence': sequence}
    data.update(overrides)
    return data


class IssuanceTestBase(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.db_path = Path(self.temporary.name) / 'issuance.sqlite3'
        self.ledger = NurseryLedger(self.db_path)
        self.catalog = NurseryInboundCatalog()

    def run_command(self, op, args, ledger=None, catalog=None):
        ledger = ledger or self.ledger
        catalog = catalog or self.catalog
        with ledger.transaction(writing=True) as tx:
            return getattr(catalog, op)(tx, args)

    def visible(self, at=2_000_000_000, ledger=None, catalog=None):
        ledger = ledger or self.ledger
        catalog = catalog or self.catalog
        with ledger.transaction() as tx:
            marker, entries = catalog.at(tx, at)
            return marker['generation'], sorted(entry.nursery_lot for entry in entries)

    def seed(self, changes=None, effective_at=1780000000):
        changes = changes if changes is not None else [row('lot-old', sequence=1), row('lot-base', sequence=1)]
        self.run_command('stage', {'draft': 'seed', 'expected_generation': 0, 'changes': changes})
        return self.run_command('publish', {'draft': 'seed', 'effective_at': effective_at})

    def ticket_count(self, stream='catalog'):
        with self.ledger.transaction() as tx:
            return tx.sql.execute('SELECT COUNT(*) FROM edition_head WHERE dataset=?', (stream,)).fetchone()[0]


class TestConcurrentDisjointDrafts(IssuanceTestBase):
    # 两份同版草稿各改互不相干的苗批，并发签发后两边改动都要进目录。
    def test_disjoint_same_base_drafts_both_merge_into_catalog(self):
        self.seed()
        first = {'draft': 'draft-a', 'expected_generation': 1,
                 'changes': [row('lot-x', district='南区', source='登记点7')]}
        second = {'draft': 'draft-b', 'expected_generation': 1,
                  'changes': [row('lot-y', district='东区', source='登记点8')]}
        self.assertEqual(self.run_command('stage', first)['updated'], ['lot-x'])
        self.assertEqual(self.run_command('stage', second)['updated'], ['lot-y'])

        published_a = self.run_command('publish', {'draft': 'draft-a', 'effective_at': 1780000100})
        self.assertEqual(published_a['edition']['generation'], 2)
        published_b = self.run_command('publish', {'draft': 'draft-b', 'effective_at': 1780000200})

        self.assertEqual(published_b['edition']['generation'], 3)
        self.assertTrue(published_b['rebased'])
        self.assertEqual(published_b['applied'], ['lot-y'])
        self.assertEqual(published_b['conflicts'], [])
        generation, lots = self.visible()
        self.assertEqual(generation, 3)
        self.assertTrue({'lot-old', 'lot-base', 'lot-x', 'lot-y'} <= set(lots))

    def test_disjoint_drafts_published_in_threads_both_land(self):
        self.seed()
        self.run_command('stage', {'draft': 'thread-a', 'expected_generation': 1,
                                   'changes': [row('thread-x', source='登记点7')]})
        self.run_command('stage', {'draft': 'thread-b', 'expected_generation': 1,
                                   'changes': [row('thread-y', source='登记点8')]})
        forms = [{'draft': 'thread-a', 'effective_at': 1780000100},
                 {'draft': 'thread-b', 'effective_at': 1780000100}]
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda form: self.run_command('publish', form), forms))
        generations = sorted(reply['edition']['generation'] for reply in replies)
        self.assertEqual(generations, [2, 3])
        self.assertEqual(self.visible()[0], 3)
        self.assertEqual(set(self.visible()[1]), {'lot-old', 'lot-base', 'thread-x', 'thread-y'})


class TestWithdrawnBatchAndLateRecords(IssuanceTestBase):
    # 某批已撤回，晚到的旧登记记录不能让它重新出现。
    def test_late_row_staged_against_new_head_is_rejected(self):
        self.seed([row('lot-old', sequence=1)])
        self.run_command('stage', {'draft': 'withdraw-draft', 'expected_generation': 1,
                                   'changes': [withdrawal('lot-old', sequence=2)]})
        self.run_command('publish', {'draft': 'withdraw-draft', 'effective_at': 1780000300})
        staged = self.run_command('stage', {'draft': 'late-feed', 'expected_generation': 2,
                                            'changes': [row('lot-old', sequence=1, capacity=99)]})
        self.assertEqual(staged['rejected'], [{'row': 1, 'reason': 'stale_row_sequence'}])
        self.assertEqual(staged['updated'], [])
        self.assertEqual(self.visible(), (2, []))

    def test_late_registration_racing_with_withdrawal_is_held_not_resurrected(self):
        self.seed([row('lot-old', sequence=1)])
        # Both drafts are prepared from the same edition before either is issued.
        self.run_command('stage', {'draft': 'late-upsert', 'expected_generation': 1, 'changes': [
            row('lot-old', sequence=2, capacity=99, title='绿化补种登记苗-lot-old-old-record')]})
        self.run_command('stage', {'draft': 'withdraw', 'expected_generation': 1,
                                   'changes': [withdrawal('lot-old', sequence=2)]})
        self.run_command('publish', {'draft': 'withdraw', 'effective_at': 1780000300})

        # A late-only draft has no clean lot: the generation fence still fires.
        with self.assertRaisesRegex(Problem, 'catalog head is 2') as raised:
            self.run_command('publish', {'draft': 'late-upsert', 'effective_at': 1780000400})
        self.assertEqual(raised.exception.code, 'stale_generation')
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(self.visible(), (2, []))
        self.assertEqual(self.ticket_count(), 2)

    def test_mixed_late_draft_partially_commits_and_reports_the_withdrawn_lot(self):
        self.seed([row('lot-old', sequence=1)])
        # Both drafts are prepared from edition 1; the withdrawal lands first.
        self.run_command('stage', {'draft': 'withdraw', 'expected_generation': 1,
                                   'changes': [withdrawal('lot-old', sequence=2)]})
        self.run_command('stage', {'draft': 'mixed-late', 'expected_generation': 1, 'changes': [
            row('lot-old', sequence=2, capacity=99),
            row('lot-else', sequence=2, source='登记点8')]})
        self.run_command('publish', {'draft': 'withdraw', 'effective_at': 1780000300})
        reply = self.run_command('publish', {'draft': 'mixed-late', 'effective_at': 1780000400})
        self.assertEqual(reply['edition']['generation'], 3)
        self.assertEqual(reply['applied'], ['lot-else'])
        self.assertTrue(reply['partial'])
        self.assertEqual(len(reply['conflicts']), 1)
        conflict = reply['conflicts'][0]
        self.assertEqual(conflict['identifier'], 'lot-old')
        self.assertEqual(conflict['reason'], 'late_registration_after_withdrawal')
        self.assertEqual(conflict['affected'], ['lot-old'])
        self.assertEqual(reply['affected'], ['lot-old'])
        self.assertEqual(self.visible(), (3, ['lot-else']))


class TestPublishRetryIdempotency(IssuanceTestBase):
    # 签发重试不新增目录版本，仍给出首次答复的生效结果。
    def test_retry_replays_first_reply_without_new_edition(self):
        self.seed()
        self.run_command('stage', {'draft': 'retry-draft', 'expected_generation': 1,
                                   'changes': [row('retry-lot', source='登记点7')]})
        form = {'draft': 'retry-draft', 'effective_at': 1780000500}
        first = self.run_command('publish', form)
        self.assertEqual(first['edition']['generation'], 2)
        tickets_after_first = self.ticket_count()

        second = self.run_command('publish', form)
        self.assertEqual(second, first)
        self.assertEqual(self.ticket_count(), tickets_after_first)
        self.assertEqual(self.visible()[0], 2)

        # A brand-new ledger/catalog against the same database replays too.
        restarted_ledger = NurseryLedger(self.db_path)
        restarted_catalog = NurseryInboundCatalog()
        durable = self.run_command('publish', form, restarted_ledger, restarted_catalog)
        self.assertEqual(durable, first)
        self.assertEqual(self.ticket_count(), tickets_after_first)

    def test_retry_with_different_effective_time_is_conflict(self):
        self.seed()
        self.run_command('stage', {'draft': 'time-draft', 'expected_generation': 1,
                                   'changes': [row('time-lot')]})
        self.run_command('publish', {'draft': 'time-draft', 'effective_at': 1780000500})
        with self.assertRaisesRegex(Problem, 'time-draft') as raised:
            self.run_command('publish', {'draft': 'time-draft', 'effective_at': 1780000999})
        self.assertEqual(raised.exception.code, 'publication_conflict')
        self.assertEqual(self.visible()[0], 2)

    def test_concurrent_identical_publish_retries_mint_one_edition(self):
        self.seed()
        self.run_command('stage', {'draft': 'retry-race', 'expected_generation': 1,
                                   'changes': [row('retry-race-lot', source='登记点7')]})
        form = {'draft': 'retry-race', 'effective_at': 1780000500}
        with ThreadPoolExecutor(max_workers=3) as pool:
            replies = list(pool.map(lambda _: self.run_command('publish', form), range(3)))
        self.assertEqual([reply['edition']['generation'] for reply in replies], [2, 2, 2])
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(replies[0], replies[2])
        self.assertEqual(self.ticket_count(), 2)
        self.assertEqual(self.visible()[1], ['lot-base', 'lot-old', 'retry-race-lot'])


class TestSwapConflictImpact(IssuanceTestBase):
    # 一张草稿含撤旧补新换批与别处可供苗；换批冲突时只提交无关苗，
    # 并判断冲突影响到换批涉及的全部苗，换批整体挂起、不拆开重复挂苗。
    def test_explicit_swap_conflict_holds_whole_unit_and_reports_impact(self):
        self.seed([row('swap-old', sequence=1, title='绿化补种换批老苗', source='登记点1',
                        partner='compatible-primer', district='北区', category='育苗方式甲', capacity=5),
                   row('seed-other', sequence=1)])
        swap_form = {'draft': 'swap-draft', 'expected_generation': 1, 'changes': [
            withdrawal('swap-old', sequence=2, swap='replace-2026'),
            row('swap-new', sequence=2, title='绿化补种换批新苗', source='登记点1',
                partner='compatible-primer', district='北区', category='育苗方式甲', capacity=6,
                swap='replace-2026'),
            row('elsewhere-lot', sequence=2, title='绿化补种别处可供苗', source='登记点9',
                partner='other-coop', district='西区', category='育苗方式乙', capacity=8)]}
        staged = self.run_command('stage', swap_form)
        swap_unit = next(unit for unit in staged['units'] if 'swap-old' in unit['identifiers'])
        self.assertEqual(swap_unit['kind'], 'batch_swap')
        self.assertEqual(set(swap_unit['identifiers']), {'swap-old', 'swap-new'})

        # A concurrent issuance updates the old batch's cursor first.
        self.run_command('stage', {'draft': 'concurrent', 'expected_generation': 1, 'changes': [
            row('swap-old', sequence=3, capacity=12, title='绿化补种换批老苗-核对更新')]})
        self.run_command('publish', {'draft': 'concurrent', 'effective_at': 1780000200})

        reply = self.run_command('publish', {'draft': 'swap-draft', 'effective_at': 1780000600})
        self.assertEqual(reply['edition']['generation'], 3)
        self.assertTrue(reply['partial'])
        self.assertEqual(reply['applied'], ['elsewhere-lot'])
        self.assertEqual(len(reply['conflicts']), 1)
        conflict = reply['conflicts'][0]
        self.assertEqual(conflict['kind'], 'batch_swap')
        self.assertEqual(conflict['identifier'], 'swap-old')
        self.assertEqual(set(conflict['affected']), {'swap-old', 'swap-new'})
        self.assertEqual(set(reply['affected']), {'swap-old', 'swap-new'})
        # The swap legs are never half-applied: replacement is not listed and the
        # old batch stays exactly as the concurrent edition left it.
        generation, lots = self.visible()
        self.assertEqual(generation, 3)
        self.assertIn('elsewhere-lot', lots)
        self.assertIn('seed-other', lots)
        self.assertIn('swap-old', lots)
        self.assertNotIn('swap-new', lots)
        self.assertEqual(len(lots), len(set(lots)))
        old_state = self._state('swap-old')
        self.assertEqual(old_state['sequence'], 3)
        self.assertEqual(old_state['entry']['available_plants'], 12)

        # The first (partial) answer is what every retry replays.
        retry = self.run_command('publish', {'draft': 'swap-draft', 'effective_at': 1780000600})
        self.assertEqual(retry, reply)
        self.assertEqual(self.visible()[0], 3)

    def test_top_level_swap_declaration_couples_legs(self):
        self.seed([row('decl-old', sequence=1, source='登记点1', partner='compatible-primer',
                       district='北区', category='育苗方式甲')])
        form = {'draft': 'decl-swap', 'expected_generation': 1,
                'swaps': [{'old': 'decl-old', 'new': 'decl-new'}],
                'changes': [withdrawal('decl-old', sequence=2),
                            row('decl-new', sequence=2, source='登记点5', partner='specialty-layer',
                                district='南区', category='育苗方式乙'),
                            row('decl-other', sequence=2, source='登记点9', partner='other-coop',
                                district='西区', category='育苗方式丙')]}
        self.run_command('stage', form)
        self.run_command('stage', {'draft': 'decl-conf', 'expected_generation': 1,
                                   'changes': [withdrawal('decl-old', sequence=3)]})
        self.run_command('publish', {'draft': 'decl-conf', 'effective_at': 1780000200})
        reply = self.run_command('publish', {'draft': 'decl-swap', 'effective_at': 1780000600})
        self.assertEqual(reply['applied'], ['decl-other'])
        self.assertEqual(len(reply['conflicts']), 1)
        self.assertEqual(set(reply['conflicts'][0]['affected']), {'decl-old', 'decl-new'})
        self.assertEqual(self.visible(), (3, ['decl-other']))

    def test_implicit_content_swap_is_atomic(self):
        old = row('implicit-old', sequence=1, title='绿化补种常规苗床', detail='常规苗床的固定详情',
                  source='登记点3', partner='specialty-layer', district='北区', category='育苗方式甲', capacity=5)
        self.seed([old])
        replacement = row('implicit-new', sequence=2, title='绿化补种常规苗床', detail='常规苗床的固定详情',
                          source='登记点3', partner='specialty-layer', district='北区',
                          category='育苗方式甲', capacity=7)
        self.run_command('stage', {'draft': 'implicit-swap', 'expected_generation': 1, 'changes': [
            withdrawal('implicit-old', sequence=2), replacement,
            row('implicit-other', sequence=2, source='登记点8', partner='other-coop', district='南区')]})
        self.run_command('stage', {'draft': 'implicit-conf', 'expected_generation': 1,
                                   'changes': [withdrawal('implicit-old', sequence=3)]})
        self.run_command('publish', {'draft': 'implicit-conf', 'effective_at': 1780000200})
        reply = self.run_command('publish', {'draft': 'implicit-swap', 'effective_at': 1780000600})
        self.assertEqual(reply['applied'], ['implicit-other'])
        self.assertEqual(len(reply['conflicts']), 1)
        self.assertEqual(set(reply['conflicts'][0]['affected']), {'implicit-old', 'implicit-new'})
        self.assertEqual(self.visible(), (3, ['implicit-other']))

    def test_clean_swap_applies_both_legs_together(self):
        self.seed([row('clean-old', sequence=1)])
        staged = self.run_command('stage', {'draft': 'clean-swap', 'expected_generation': 1, 'changes': [
            withdrawal('clean-old', sequence=2, swap='clean-group'),
            row('clean-new', sequence=2, swap='clean-group', title='绿化补种干净换批', source='登记点1')]})
        self.assertTrue(any(set(unit['identifiers']) == {'clean-old', 'clean-new'} for unit in staged['units']))
        reply = self.run_command('publish', {'draft': 'clean-swap', 'effective_at': 1780000600})
        self.assertEqual(reply['conflicts'], [])
        self.assertEqual(set(reply['applied']), {'clean-old', 'clean-new'})
        self.assertEqual(self.visible(), (2, ['clean-new']))

    def test_conflict_policy_fail_keeps_generation_fence(self):
        self.seed()
        self.run_command('stage', {'draft': 'fail-draft', 'expected_generation': 1,
                                   'changes': [row('fail-x', source='登记点7')]})
        # Advance the head with a disjoint draft.
        self.run_command('stage', {'draft': 'head-move', 'expected_generation': 1,
                                  'changes': [row('head-y', source='登记点8')]})
        self.run_command('publish', {'draft': 'head-move', 'effective_at': 1780000100})
        with self.assertRaisesRegex(Problem, 'catalog head is 2'):
            self.run_command('publish', {'draft': 'fail-draft', 'effective_at': 1780000600,
                                         'conflict_policy': 'fail'})
        self.assertEqual(self.visible()[0], 2)
        # The default policy rebases the same disjoint draft and both lots land.
        reply = self.run_command('publish', {'draft': 'fail-draft', 'effective_at': 1780000600})
        self.assertEqual(reply['edition']['generation'], 3)
        self.assertIn('fail-x', self.visible()[1])

    def _state(self, identifier):
        with self.ledger.transaction() as tx:
            return tx.edition('catalog').value[identifier]


class TestSearchFollowsIssuedEdition(unittest.TestCase):
    # 签发增量后，苗源检索和召回必须使用新版目录；被拦截的苗批不得进入报价。
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.now = 1780000700
        self.desk = NurseryDesk(Path(self.temporary.name) / 'search.sqlite3', load_settings(), lambda: self.now)
        self.sample = load_scenario()
        self.assertTrue(stage_initial(self.desk, self.sample))

    def manage(self, action, form):
        return self.desk.manage(action, form)

    def test_merged_disjoint_increments_are_recalled(self):
        self.manage('stage', {'draft': 'merge-x', 'expected_generation': 1, 'changes': [
            row('merge-qilin', sequence=2, title='绿化补种麒麟专批', detail='麒麟专属苗床记录。',
                source='登记点7', district='南区')]})
        self.manage('stage', {'draft': 'merge-y', 'expected_generation': 1, 'changes': [
            row('merge-cypress', sequence=2, title='绿化补种翠柏备用苗', detail='别处可供的翠柏苗。',
                source='登记点8', district='东区')]})
        self.assertEqual(self.manage('publish', {'draft': 'merge-x', 'effective_at': 1780000600})
                         ['edition']['generation'], 2)
        published_y = self.manage('publish', {'draft': 'merge-y', 'effective_at': 1780000600})
        self.assertEqual(published_y['edition']['generation'], 3)

        result = self.desk.search(
            {'request_id': 'qilin-look', 'subject': 'sample-reader', 'text': '麒麟',
             'at': self.now, 'amount': 4, 'limit': 4}, 'reader')
        self.assertEqual(result['binding']['query_editions']['catalog']['generation'], 3)
        self.assertEqual([item['identifier'] for item in result['planting_sources']], ['merge-qilin'])
        self.assertEqual(result['outcome'], 'planting_covered')

    def test_blocked_late_batch_never_reaches_quote(self):
        training = dict(self.sample['catalog']['changes'][3])
        self.assertEqual(training['identifier'], 'nursery-training')
        # The late record arrives as a clean-looking re-registration of the withdrawn batch.
        late_training = dict(training, sequence=2, flags=[])
        self.manage('stage', {'draft': 'train-withdraw', 'expected_generation': 1,
                              'changes': [withdrawal('nursery-training', sequence=2)]})
        self.manage('stage', {'draft': 'train-late', 'expected_generation': 1, 'changes': [
            late_training,
            row('race-good', sequence=2, title='绿化补种紫荆可供苗', detail='紫荆苗床记录。', source='登记点9')]})
        self.manage('publish', {'draft': 'train-withdraw', 'effective_at': 1780000600})
        partial = self.manage('publish', {'draft': 'train-late', 'effective_at': 1780000650})
        self.assertEqual(partial['edition']['generation'], 3)
        self.assertEqual(partial['conflicts'][0]['reason'],
                         'late_registration_after_withdrawal')

        blocked = self.desk.search(
            {'request_id': 'quarantine-late-look', 'subject': 'sample-reader',
             'text': '待检疫', 'at': self.now, 'amount': 4, 'limit': 4}, 'reader')
        self.assertEqual(blocked['binding']['query_editions']['catalog']['generation'], 3)
        self.assertEqual(blocked['planting_sources'], [])
        self.assertNotIn('nursery-training',
                         [item['identifier'] for item in blocked['planting_sources']])

        # The unrelated lot from the same partially committed draft is still recallable.
        good = self.desk.search(
            {'request_id': 'zijing-look', 'subject': 'sample-reader', 'text': '紫荆',
             'at': self.now, 'amount': 4, 'limit': 4}, 'reader')
        self.assertEqual([item['identifier'] for item in good['planting_sources']], ['race-good'])


if __name__ == '__main__':
    unittest.main()
