"""Brand-isolated recall regressions for the 厂牌/孔距 workflow.

Covers the requirements in the task brief:

* rare codes of small brands stay rank-stable and are never dropped;
* adding/removing other brands' stock leaves the target brand's recall
  ranking and list unchanged;
* with complete mounting facts, a bare pitch or short code is recovered by
  the character path;
* publish/withdraw invalidates only the touched brand's weights;
* publish receipts and query receipts never carry other brands' counts/keys.
"""
from beamfit.bay_measure.service import prepare
from beamfit.hold_ledger.contracts import LiveView
from beamfit.http_api import dispatch
from beamfit.load_postings.service import brand_weight_status, invalidate_all_weights, retrieve
from beamfit.primitives import RequestFrame
from beamfit.rack_editions.service import head
from beamfit.domain import ROUTE
from tests import Workspace

AT = 1796176800
LARK_FACTS = {'step_mm': 50, 'holes': 3, 'clearance_mm': 78,
              'load_kg': 720.0, 'maker': 'lark', 'min_condition': 85}
MEGA_FACTS = {**LARK_FACTS, 'maker': 'mega'}


def beam(key, maker, *, step=50, holes=3, label, body, tags, pairing,
         revision=1, condition=90, height=75, rating=900.0, group='dock',
         audience=('reader', 'reviewer')):
    return {
        'key': key, 'revision': revision, 'label': label, 'body': body,
        'market': 'salvage', 'group': group,
        'opens': AT - 3600, 'closes': AT + 200000,
        'audience': list(audience), 'tags': list(tags),
        'fields': {'step_mm': step, 'holes': holes, 'height_mm': height,
                   'rating_kg': rating, 'condition': condition,
                   'maker': maker, 'pairing': pairing},
    }


def lark_catalog():
    return [
        beam('lk-01', 'lark', label='云雀三孔横梁',
             body='云雀牌三孔横梁，孔距以毫米标称，库里有一枚稀有代号 XQ-9 的件。',
             tags=['云雀', 'XQ-9'], pairing='lk-a1', rating=960.0, condition=93),
        beam('lk-02', 'lark', label='云雀三孔修补横梁',
             body='云雀修补横梁，同孔距规格，样本不多。',
             tags=['云雀'], pairing='lk-a1', rating=880.0, condition=88),
    ]


def mega_catalog(prefix='mg', count=12, revision=1):
    return [
        beam(f'{prefix}-{index:02d}', 'mega',
             label=f'巨衡三孔横梁{index}',
             body=f'巨衡大厂通用横梁批次 {index}，孔距50，常见代号 MG-50。',
             tags=['巨衡', '通用'], pairing='mg-pair',
             rating=1000.0, condition=95, revision=revision)
        for index in range(count)
    ]


class TestBrandRecall(Workspace):
    def setUp(self):
        super().setUp()
        invalidate_all_weights()
        self.lark_batch = self.desk.stage({'batch': 'lark-ship', 'rows': lark_catalog()})
        self.lark_release = self.desk.release(
            {'batch': 'lark-ship', 'expected': 0, 'aliases': [], 'at': AT})
        self.mega_batch = self.desk.stage({'batch': 'mega-ship', 'rows': mega_catalog()})
        self.mega_release = self.desk.release(
            {'batch': 'mega-ship', 'expected': 1, 'aliases': [], 'at': AT + 10})

    def tearDown(self):
        invalidate_all_weights()
        super().tearDown()

    def lookup(self, query, request, facts=None, at=AT, role=None):
        message = {'at': at, 'request': request, 'query': query,
                   'facts': facts or LARK_FACTS, 'limit': 6}
        return self.desk.lookup(message, role or self.reader)

    def recall(self, query, facts=None, at=AT):
        with self.desk.store.transaction() as tx:
            current = head(tx)
        frame = RequestFrame.read({'at': at, 'request': 'brand-probe', 'query': query,
                                   'facts': facts or LARK_FACTS, 'limit': 6}, self.reader)
        terms = prepare(frame, current)
        return retrieve(terms, current, frame, LiveView(current.number, 1, {})), current

    def test_fixture_is_two_independent_brands(self):
        self.assertEqual(self.lark_release['edition'], 1)
        self.assertEqual(self.mega_release['edition'], 2)
        with self.desk.store.transaction() as tx:
            catalog = head(tx).rows
        makers = {row['fields']['maker'] for row in catalog.values()}
        self.assertEqual(makers, {'lark', 'mega'})

    def test_rare_code_of_small_brand_is_recalled_and_ranked_first(self):
        retrieval, _ = self.recall('XQ-9')
        keys = [hit.row['key'] for hit in retrieval.hits]
        self.assertEqual(keys, ['lk-01'])
        self.assertEqual(retrieval.route_counts['character'], 1)
        self.assertIn('character', retrieval.hits[0].routes)
        result = self.lookup('XQ-9', 'rare-code-lookup')
        self.assertEqual(result['status'], 'matched')
        self.assertEqual([row['key'] for row in result['rows']], ['lk-01'])
        self.assertEqual(result['rows'][0]['reason'], 'BEAM_FITS')
        self.assertIn('character', result['rows'][0]['sources'])
        self.assertEqual(result['metrics']['considered'], 1)

    def test_bare_pitch_and_short_code_are_recovered_by_character_path(self):
        for query in ('50', 'lk-a1'):
            with self.subTest(query=query):
                retrieval, _ = self.recall(query)
                self.assertEqual(retrieval.route_counts['character'], 2)
                self.assertEqual([hit.row['key'] for hit in retrieval.hits],
                                 ['lk-01', 'lk-02'])
                result = self.lookup(query, f'bare-{query}')
                self.assertEqual(result['status'], 'matched')
                self.assertEqual([row['key'] for row in result['rows']],
                                 ['lk-01', 'lk-02'])
                self.assertTrue(all('character' in row['sources'] for row in result['rows']))
                self.assertEqual(result['metrics']['query_coverage'], 1.0)
                self.assertEqual(result['metrics']['indexed'], 2)

        # The same guarantee is reachable through the existing HTTP interface.
        status, answer = dispatch(self.desk, 'POST', ROUTE,
                                  {'at': AT, 'request': 'http-bare-pitch', 'query': '50',
                                   'facts': LARK_FACTS, 'limit': 6})
        self.assertEqual(status, 200)
        self.assertEqual([row['key'] for row in answer['rows']], ['lk-01', 'lk-02'])
        self.assertIn('character', answer['rows'][0]['sources'])

    def test_target_brand_recall_is_invariant_to_other_brand_stock_changes(self):
        before, _ = self.recall('横梁')
        before_recall = [(hit.row['key'], hit.score, hit.routes) for hit in before.hits]
        self.assertTrue(all(key.startswith('lk-') for key, _, _ in before_recall))
        before_receipt = self.lookup('横梁', 'iso-before')
        before_rows = [(row['key'], row['rank'], row['score'], row['reason'])
                       for row in before_receipt['rows']]
        self.assertEqual([key for key, _, _, _ in before_rows], ['lk-01', 'lk-02'])

        # Other brand adds a fresh shipment ...
        self.desk.stage({'batch': 'mega-more', 'rows': mega_catalog(prefix='mgx', count=10)})
        self.desk.release({'batch': 'mega-more', 'expected': 2, 'aliases': [], 'at': AT + 20})
        # ... then withdraws one of its own beams.
        self.desk.stage({'batch': 'mega-cut',
                         'rows': [{'key': 'mg-00', 'revision': 2, 'withdraw': True}]})
        self.desk.release({'batch': 'mega-cut', 'expected': 3, 'aliases': [], 'at': AT + 30})

        after, _ = self.recall('横梁')
        after_recall = [(hit.row['key'], hit.score, hit.routes) for hit in after.hits]
        self.assertEqual(after_recall, before_recall)

        after_receipt = self.lookup('横梁', 'iso-after')
        after_rows = [(row['key'], row['rank'], row['score'], row['reason'])
                      for row in after_receipt['rows']]
        self.assertEqual(after_rows, before_rows)
        # The target receipt never names the other brand's stock.
        blob = json_dumps(after_receipt)
        self.assertNotIn('mega', blob)
        self.assertNotIn('mg-0', blob)

    def test_publish_receipt_and_cache_are_scoped_to_touched_brand(self):
        # Populate both brand weight slots.
        self.recall('50')
        self.recall('MG-50', facts=MEGA_FACTS)
        self.assertEqual(set(brand_weight_status()['brands']), {'lark', 'mega'})

        # A lark-only revision publishes; the receipt must describe lark only.
        lark_update = beam('lk-01', 'lark', revision=2,
                           label='云雀三孔横梁复核',
                           body='云雀牌三孔横梁，孔距以毫米标称，库里有一枚稀有代号 XQ-9 的件。',
                           tags=['云雀', 'XQ-9', '复核'], pairing='lk-a1')
        self.desk.stage({'batch': 'lark-v2', 'rows': [lark_update]})
        note = self.desk.release({'batch': 'lark-v2', 'expected': 2,
                                  'aliases': [], 'at': AT + 40})
        self.assertEqual(note['brand_scope'], ['lark'])
        makers = {g['maker'] for g in note['impact']['gauge_classes']}
        self.assertEqual(makers, {'lark'})
        impact_keys = {option['beam'] for g in note['impact']['gauge_classes']
                       for option in g['beam_options']}
        self.assertTrue(impact_keys & {'lk-01', 'lk-02'})
        self.assertFalse(impact_keys & {f'mg-{i:02d}' for i in range(12)})
        note_blob = json_dumps(note)
        self.assertNotIn('mega', note_blob)
        self.assertNotIn('mg-0', note_blob)
        # Only lark's old weights were invalidated; mega's slot survives.
        self.assertEqual(brand_weight_status()['brands'], ('mega',))

        # A mega withdrawal invalidates only mega.
        self.desk.stage({'batch': 'mega-cut2',
                         'rows': [{'key': 'mg-00', 'revision': 2, 'withdraw': True}]})
        cut = self.desk.release({'batch': 'mega-cut2', 'expected': 3,
                                 'aliases': [], 'at': AT + 50})
        self.assertEqual(cut['brand_scope'], ['mega'])
        self.assertEqual({g['maker'] for g in cut['impact']['gauge_classes']}, {'mega'})
        self.assertEqual(brand_weight_status()['brands'], ())

        # Re-querying lark rebuilds from the new revision; no stale weights leak.
        refreshed = self.lookup('50', 'lark-refreshed')
        self.assertEqual([row['key'] for row in refreshed['rows']], ['lk-01', 'lk-02'])
        lk01 = next(row for row in refreshed['rows'] if row['key'] == 'lk-01')
        self.assertIn('复核', lk01['label'])
        self.assertEqual(brand_weight_status()['brands'], ('lark',))

    def test_query_receipt_reports_only_target_brand_inventory(self):
        result = self.lookup('50', 'privacy-receipt')
        blob = json_dumps(result)
        self.assertNotIn('mega', blob)
        self.assertNotIn('mg-00', blob)
        self.assertEqual(result['metrics']['indexed'], 2)
        review = result['business_checks']['beam_installation']
        self.assertEqual(review['pair_inventory']['verified_manufacturers'], ['lark'])
        self.assertEqual(set(review['pair_inventory']['per_pair']), {'lk-a1'})

    def test_rollback_receipt_is_scoped_to_restored_brand(self):
        note = self.desk.restore({'expected': 2, 'target': 1, 'at': AT + 60})
        self.assertEqual(note['edition'], 3)
        self.assertEqual(note['brand_scope'], ['lark'])
        self.assertEqual({g['maker'] for g in note['impact']['gauge_classes']}, {'lark'})
        self.assertNotIn('mega', json_dumps(note))


def json_dumps(value):
    import json
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
