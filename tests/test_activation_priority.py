"""Committed registrations preempt ordinary API traffic, without real HTTP."""
from unittest.mock import Mock

from support import ApplicationFixture, WALLET, OTHER
from test_autoclose import KEY, SIGNER
from walletwatcher.domain.models import Account
from walletwatcher.hyperliquid.client import HyperliquidClient
from walletwatcher.hyperliquid.errors import DataFetchError
from walletwatcher.storage.autoclose import AutocloseStore
from walletwatcher.trading.api import TradingAPI
from walletwatcher.trading.worker import AutocloseWorker


class ActivationPriorityTests(ApplicationFixture):
    def setUp(self):
        super().setUp()
        self.app.accounts[WALLET] = Account()
        self.app.credentials.save(1, OTHER, KEY)
        self.store = self.app.autoclose_store
        self.session = Mock()
        self.session.post.side_effect = self.respond
        self.http = HyperliquidClient(self.session, clock=self.clock,
                                      personal_session_factory=lambda: self.session)
        self.addCleanup(self.http.close)
        self.app.client = self.http
        self.api = TradingAPI(self.http)
        self.addCleanup(self.api.close)
        self.worker = self.new_worker()

    def new_worker(self):
        return AutocloseWorker(self.store, self.api, credentials=self.app.credentials,
                               access=self.app.autoclose_access, requests=self.http,
                               stop=self.app.stop, clock=self.clock)

    def respond(self, url, json, **kwargs):
        kind = json['type']
        if kind == 'userRole':
            data = dict(role='agent', data=dict(user=OTHER)) if json['user'] == SIGNER else dict(role='user')
        elif kind == 'meta':
            data = dict(universe=[dict(name=coin, szDecimals=3) for coin in ('BTC', 'ETH', 'xyz:EWZ')])
        elif kind == 'perpDexs':
            data = [None, dict(name='xyz')]
        elif kind == 'clearinghouseState':
            data = dict(time=int(self.clock() * 1000), assetPositions=[
                dict(position=dict(coin=coin, szi='100')) for coin in ('BTC', 'ETH', 'xyz:EWZ')])
        else:
            self.fail('Unexpected simulated activation request')
        response = Mock(status_code=200)
        response.json.return_value = data
        return response

    def create(self, ticker='BTC'):
        return self.store.create(1, WALLET, ticker, self.app.credentials.version(1))

    def ordinary(self):
        self.http.set_trading_priority(False, release=False)
        return self.http._request(dict(type='clearinghouseState', user=WALLET))

    def assert_paused(self):
        count = self.session.post.call_count
        used = self.http.request_status()['used']
        with self.assertRaises(DataFetchError) as caught:
            self.ordinary()
        self.assertEqual(caught.exception.reason, 'trading_capacity')
        self.assertFalse(caught.exception.submitted)
        self.assertEqual(self.session.post.call_count, count)
        self.assertEqual(self.http.request_status()['used'], used)

    def test_committed_registration_pauses_before_worker_cycle_and_cancel_releases(self):
        rule = self.create()
        self.assert_paused()
        self.assertEqual(self.http.request_status()['monitor_pause_reason'], 'trading_capacity')
        self.store.cancel(1, WALLET, 'BTC')
        self.assertFalse(self.store.queued_ids())
        self.ordinary()
        self.assertEqual(self.session.post.call_count, 1)
        self.assertEqual(rule['state'], 'queued')  # Cancellation works before worker cleanup.

    def test_budget_wait_does_not_repeat_partial_validation_or_feed_monitoring(self):
        for _ in range(45):
            self.http.budget.reserve('meta')  # Only 100 remain; registration needs 142.
        self.create()
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            self.worker.cycle()
        self.session.post.assert_not_called()
        self.assertEqual(self.http.request_status()['used'], 900)
        self.assertEqual(self.store.active()[0]['activation_stage'], 'waiting for complete registration capacity')
        for _ in range(3):
            self.clock.advance(5)
            self.assert_paused()
            self.worker.cycle()
        self.session.post.assert_not_called()
        self.worker = self.new_worker()
        self.assert_paused()
        self.clock.advance(45)
        self.worker.cycle()
        self.assertEqual(self.store.active()[0]['state'], 'armed')
        self.assertFalse(self.store.queued_ids())
        self.assertEqual(self.http.request_status()['used'], 142)
        self.assertEqual(self.session.post.call_count, 4)
        self.worker.cycle()  # Replace the one-time registration forecast with cheap source polling.
        self.ordinary()

    def test_hip3_waits_for_full_registration_including_dex_lookup(self):
        for _ in range(42):
            self.http.budget.reserve('meta')  # 160 remain, but HIP-3 needs 162.
        self.create('xyz:EWZ')
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            self.worker.cycle()
        self.session.post.assert_not_called()
        self.clock.advance(60)
        self.worker.cycle()
        self.assertEqual(self.http.request_status()['used'], 162)
        self.assertEqual(self.store.active()[0]['state'], 'armed')

    def test_known_closing_rule_preempts_registration_and_ordinary_traffic(self):
        rule = self.create()
        self.http.set_close_priority('closing', True)
        self.http.set_trading_priority(True)
        self.http.set_trading_rule('closing')
        self.http.budget.reserve('exchange')
        self.http.set_trading_rule(rule['id'])
        with self.assertRaises(DataFetchError) as caught:
            self.http.budget.reserve('userRole')
        self.assertEqual(caught.exception.reason, 'trading_priority')
        self.http.set_close_priority('closing', False)
        self.assert_paused()

    def test_failed_registration_releases_priority_and_remains_in_journal(self):
        self.create('UNKNOWN')
        self.worker.cycle()
        self.assertFalse(self.store.active())
        self.assertFalse(self.store.queued_ids())
        self.http.budget.schedule_trading_check(0, 0)
        self.ordinary()
        self.assertEqual(self.queue.db.execute('SELECT COUNT(*) FROM autoclose_rules').fetchone()[0], 1)

    def test_request_already_admitted_finishes_but_its_followup_yields(self):
        def respond(*args, **kwargs):
            self.create()
            return self.respond(*args, **kwargs)
        self.session.post.side_effect = respond
        self.ordinary()
        self.assert_paused()
        self.assertEqual(self.session.post.call_count, 1)

    def test_other_bot_queued_rules_do_not_block_this_bot(self):
        AutocloseStore(self.queue, 'another-bot').create(1, WALLET, 'BTC', 'version')
        self.ordinary()
        self.assertEqual(self.session.post.call_count, 1)

    def test_expired_registration_releases_priority_without_http(self):
        rule = self.create()
        rule['activation_deadline'] = self.clock() - 1
        self.store.save(rule)
        self.assert_paused()
        self.worker.cycle()
        self.session.post.assert_not_called()
        self.assertFalse(self.store.queued_ids())
        self.ordinary()

    def test_registration_committed_during_idle_check_yields_without_error_notice(self):
        self.create()
        self.worker.cycle()
        rule = self.store.active()[0]
        rule.pop('target_at_trigger')  # Existing pre-upgrade rule reads own then source.
        rule.update(own_size='100', original_size='100', checkpoint=int(self.clock() * 1000), boundary=[])
        self.store.save(rule)
        before = len(self.jobs())
        def respond(*args, **kwargs):
            self.create('ETH')
            return self.respond(*args, **kwargs)
        self.session.post.side_effect = respond
        count = self.session.post.call_count
        self.worker.cycle()
        self.assertEqual(self.session.post.call_count, count + 1)
        self.assertEqual(len(self.jobs()), before)
        self.assertNotIn('last_check_error', self.store.active()[0])
        self.assert_paused()
