"""Shared-thread scheduling with fake clocks, exchange and HTTP responses."""
from dataclasses import replace
from decimal import Decimal
import os
import threading
from unittest.mock import Mock, patch

from support import ApplicationFixture, WALLET, OTHER
from test_autoclose import Exchange, KEY
from walletwatcher.config import Config
from walletwatcher.domain.models import Account
from walletwatcher.hyperliquid.client import HyperliquidClient
from walletwatcher.hyperliquid.errors import DataFetchError
from walletwatcher.hyperliquid.rate_limit import RequestBudget
from walletwatcher.services.exchange import ExchangeService
from walletwatcher.trading.worker import AutocloseWorker


class ExchangeTests(ApplicationFixture):
    def setUp(self):
        super().setUp()
        self.app.config = replace(self.config, poll_interval=1)
        self.session = Mock()
        self.session.post.return_value.status_code = 200
        self.session.post.return_value.json.return_value = {'assetPositions': []}
        self.http = HyperliquidClient(self.session, clock=self.clock)
        self.addCleanup(self.http.close)
        self.app.client = self.http
        self.api = Exchange(self.clock)
        self.worker = AutocloseWorker(
            self.app.autoclose_store, self.api, credentials=self.app.credentials,
            access=self.app.autoclose_access, requests=self.http,
            stop=self.app.stop, clock=self.clock)
        self.service = ExchangeService(self.app.monitoring, self.worker, self.app.stop,
                                       changed=self.app.exchange_changed)
        self.events = []
        self.session.post.side_effect = self.monitor_response

    def monitor_response(self, *args, **kwargs):
        self.assertFalse(self.http.budget.worker.trading)
        self.assertFalse(self.http.budget.closing_rules)
        self.events.append(('monitor', self.clock(), threading.get_ident()))
        return self.session.post.return_value

    def arm(self):
        self.app.accounts = {WALLET: Account()}
        self.app.credentials.save(1, OTHER, KEY)
        self.worker.store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        self.worker.cycle()
        original_position, original_fills = self.api.position, self.api.fills

        def position(*args, **kwargs):
            self.assertTrue(self.http.budget.worker.trading)
            self.http.budget.reserve('clearinghouseState')
            self.events.append(('trading', self.clock(), threading.get_ident()))
            return original_position(*args, **kwargs)

        def fills(*args, **kwargs):
            if kwargs.get('anchor') is None:
                reservation = self.http.budget.reserve('userFills')
                self.http.budget.record_response(reservation, 'userFills', [])
            reservation = self.http.budget.reserve('userFillsByTime')
            result = original_fills(*args, **kwargs)
            self.http.budget.record_response(reservation, 'userFillsByTime', result)
            return result

        self.api.position, self.api.fills = position, fills

    def run_for(self, duration, on_wait=None):
        deadline = self.clock() + duration
        waits = []

        def wait(delay):
            self.assertGreaterEqual(delay, 0)
            waits.append(delay)
            self.assertLess(len(waits), 10000, 'scheduler did not make progress')
            self.clock.advance(max(delay, .001))
            if on_wait:
                on_wait()
            self.assertLessEqual(self.http.request_status()['used'], 1000)
            if self.clock() >= deadline:
                self.app.stop.set()
            return self.app.stop.is_set()

        with patch('time.monotonic', self.clock), patch('time.time', self.clock), \
                patch.object(self.service.changed, 'wait', side_effect=wait):
            self.service.run(Mock())
        self.api.close.assert_called_once_with()
        return waits

    def test_monitor_and_autoclose_use_one_thread_and_both_make_progress(self):
        self.arm()
        self.app.accounts[OTHER] = Account()
        self.run_for(180)
        self.assertEqual({event[2] for event in self.events}, {threading.get_ident()})
        self.assertGreater(sum(event[0] == 'monitor' for event in self.events), 30)
        self.assertGreater(sum(event[0] == 'trading' for event in self.events), 40)
        self.assertTrue(all(account.last_updated is not None for account in self.app.accounts.values()))
        self.assertFalse(self.api.orders)
        self.assertFalse(self.http.budget.scheduled_checks)

    def test_changed_positions_keep_producing_alerts_with_an_anchored_rule(self):
        self.arm()
        rule = self.worker.store.active()[0]
        rule['history_anchor'] = dict(time=int(self.clock() * 1000), coin='BTC', tid='1')
        self.worker.store.save(rule)
        self.app.accounts[OTHER] = Account()
        polls = {WALLET: 0, OTHER: 0}

        def response(*args, **kwargs):
            self.monitor_response(*args, **kwargs)
            payload = kwargs['json']
            result = Mock(status_code=200)
            if payload['type'] == 'clearinghouseState':
                wallet = payload['user']
                polls[wallet] += 1
                size = 1 + polls[wallet] % 2
                data = dict(assetPositions=[dict(position=dict(
                    coin='BTC', szi=str(size), entryPx='100', positionValue=str(size * 100),
                    unrealizedPnl='0', leverage=dict(type='cross', value=5)))])
            else:
                self.assertEqual(payload['type'], 'userFills')
                data = [dict(coin='BTC', px='100', sz='1', dir='Open Long', time=int(self.clock() * 1000))]
            result.json.return_value = data
            return result

        self.session.post.side_effect = response
        self.run_for(180)
        self.assertTrue(all(count > 10 for count in polls.values()))
        self.assertTrue(all(self.clock() - account.last_updated < 20
                            for account in self.app.accounts.values()))
        self.assertEqual(len([job for job in self.jobs() if job['key'].startswith('wallet:')]), 4)
        self.assertFalse(self.api.orders)

    def test_no_rules_poll_once_per_second_without_old_per_wallet_delays(self):
        self.app.accounts = {WALLET: Account(), OTHER: Account()}
        self.run_for(3)
        times = [event[1] for event in self.events]
        self.assertEqual(len(times), 6)
        self.assertLess(times[1] - times[0], .01)
        self.assertLess(times[2] - times[0], 1.01)

    def test_removing_load_shortens_an_existing_wallet_deadline(self):
        self.app.accounts = {WALLET: Account(), OTHER: Account()}
        removed = []

        def remove():
            if not removed:
                removed.append(self.clock())
                self.app.monitoring.change_wallet('remove', OTHER)

        with patch.object(self.http, 'polling_interval',
                          side_effect=lambda minimum, weight, **kwargs: 120 if weight > 2 else 1):
            self.run_for(4, on_wait=remove)
        polls = [call.kwargs['json']['user'] for call in self.session.post.call_args_list]
        self.assertGreaterEqual(polls.count(WALLET), 3)

    def test_multiple_rules_slow_down_together_without_starving_wallets(self):
        self.arm()
        for ticker in ('ETH', 'SOL'):
            self.worker.store.create(1, WALLET, ticker, self.app.credentials.version(1))
        started = self.clock()
        self.run_for(180)
        self.assertGreater(sum(event[0] == 'monitor' for event in self.events), 10)
        self.assertTrue(all('original_size' not in rule for rule in self.worker.store.active()))
        self.assertTrue(any(event[0] == 'trading' and event[1] > started + 120 for event in self.events))
        self.assertFalse(self.api.orders)

    def test_slow_wallet_yields_to_trading_before_the_rest_of_the_sweep(self):
        self.arm()
        self.app.accounts[OTHER] = Account()
        original = self.session.post.side_effect

        def slow(*args, **kwargs):
            result = original(*args, **kwargs)
            self.clock.advance(10)
            return result

        self.session.post.side_effect = slow
        self.run_for(25)
        kinds = [event[0] for event in self.events]
        first = kinds.index('monitor')
        self.assertEqual(kinds[first + 1], 'trading')
        # Oldest deadlines ensure that a slow first wallet cannot monopolize polls.
        self.assertTrue(all(account.last_updated is not None for account in self.app.accounts.values()))

    def test_trigger_suppresses_monitoring_until_close_is_confirmed(self):
        self.arm()
        start = self.clock()
        send = self.api.send
        sent_at = []

        def submit(*args):
            sent_at.append(self.clock())
            self.assertEqual(self.http.request_status()['monitor_pause_reason'], 'trading_priority')
            return send(*args)

        self.api.send = submit
        self.run_for(20, on_wait=lambda: setattr(self.api, 'source', Decimal(0))
                     if self.clock() >= start + 5 else None)
        self.assertEqual(len(self.api.orders), 1)
        self.assertFalse(self.worker.store.active())
        self.assertTrue(any(event[0] == 'monitor' and event[1] > sent_at[0] for event in self.events))

    def test_budget_and_cooldown_pause_without_wallet_failures_or_busy_wait(self):
        for reason in ('budget', 'rate_limit', 'trading_priority', 'trading_capacity'):
            with self.subTest(reason=reason):
                self.app.stop.clear()
                self.app.accounts = {WALLET: Account()}
                with patch.object(self.http, 'fetch_open_positions', side_effect=DataFetchError(
                        'paused', reason=reason, retry_after=30)) as fetch:
                    self.run_for(1)
                fetch.assert_called_once()
                self.assertEqual(self.app.accounts[WALLET].failures, 0)
                self.api.close.reset_mock()

    def test_scheduler_exception_closes_api_and_keeps_existing_close_priority(self):
        self.arm()
        rule = self.worker.store.active()[0]
        self.worker.set_close_priority(rule, True)
        with patch.object(self.worker, 'cycle'), \
                patch.object(self.app.monitoring, 'poll_next', side_effect=RuntimeError('scheduler failed')):
            with self.assertRaisesRegex(RuntimeError, 'scheduler failed'):
                self.service.run(Mock())
        self.api.close.assert_called_once_with()
        self.assertEqual(self.http.request_status()['monitor_pause_reason'], 'trading_priority')
        self.assertIn('worker was interrupted', self.jobs()[-1]['text'])

    def test_application_registers_four_workers_with_a_single_exchange_worker(self):
        with patch('walletwatcher.app.WorkerSupervisor') as supervisor, \
                patch.dict(os.environ, WALLETWATCHER_PARENT_PID=str(os.getppid() + 1)), \
                patch.object(self.app.stop, 'wait', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'Supervisor disappeared'):
                self.app.run()
        names = [call.args[0] for call in supervisor.return_value.add.call_args_list]
        self.assertEqual(names, ['exchange', 'delivery', 'polling', 'personal'])

    def test_new_config_default_is_one_second(self):
        self.assertEqual(Config('12345:test', (1,), 1, 'PROD').poll_interval, 1)

    def test_new_rule_wakes_a_long_polling_round(self):
        self.app.accounts = {WALLET: Account()}
        self.app.credentials.save(1, OTHER, KEY)
        started, created, checked = self.clock(), [], []
        authority = self.api.authority

        def check(credentials):
            checked.append(self.clock())
            return authority(credentials)

        def create():
            if not created:
                created.append(self.clock())
                self.worker.store.create(1, WALLET, 'BTC', self.app.credentials.version(1))

        self.api.authority = check
        with patch.object(self.http, 'polling_interval', return_value=120):
            self.run_for(4, on_wait=create)
        self.assertEqual(len(checked), 1)
        self.assertLess(checked[0] - started, 2)
        self.assertEqual(self.worker.store.active()[0]['state'], 'armed')

    def test_cancellation_wakes_a_long_polling_round(self):
        self.arm()
        cancelled = []

        def cancel():
            if not cancelled:
                cancelled.append(self.clock())
                self.worker.store.cancel(1)

        with patch.object(self.http, 'polling_interval', return_value=120):
            self.run_for(4, on_wait=cancel)
        self.assertFalse(self.worker.store.active())
        self.assertFalse(self.api.orders)

    def test_wallet_and_settings_changes_signal_only_committed_updates(self):
        changed = self.service.changed
        changed.clear()
        with patch('walletwatcher.services.monitoring.save_wallets', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.app.monitoring.change_wallet('add', WALLET)
        self.assertFalse(changed.is_set())
        self.app.monitoring.change_wallet('add', WALLET)
        self.assertTrue(changed.is_set())
        changed.clear()
        self.app.monitoring.change_wallet('remove', WALLET)
        self.assertTrue(changed.is_set())
        changed.clear()
        self.app.config = replace(self.app.config, poll_interval=2)
        self.assertTrue(changed.is_set())

    def test_failed_rule_creation_does_not_signal_a_committed_change(self):
        self.arm()
        self.service.changed.clear()
        with self.assertRaises(ValueError):
            self.worker.store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        self.assertFalse(self.service.changed.is_set())


class SharedBudgetTests(ApplicationFixture):
    def test_shorter_interval_rebases_previously_scheduled_success(self):
        self.app.accounts = {WALLET: Account(positions=[])}
        self.client.fetch_open_positions.return_value = []
        with patch('time.monotonic', self.clock):
            self.app.monitoring.poll_next(interval=120)
            self.clock.advance(1)
            self.app.config = replace(self.config, poll_interval=1)
            self.app.monitoring.poll_next(interval=1)
        self.assertEqual(self.client.fetch_open_positions.call_count, 2)
        self.assertEqual(self.app.accounts[WALLET].next_poll, self.clock() + 1)

    def test_shorter_interval_keeps_network_error_backoff(self):
        self.app.accounts = {WALLET: Account(positions=[])}
        self.client.fetch_open_positions.return_value = []
        with patch('time.monotonic', self.clock):
            self.app.monitoring.poll_next(interval=120)
            self.clock.advance(120)
            self.client.fetch_open_positions.side_effect = RuntimeError('offline')
            with self.assertLogs('walletwatcher.services.monitoring', level='WARNING'):
                self.app.monitoring.poll_next(interval=120)
            deadline = self.app.accounts[WALLET].next_poll
            self.clock.advance(1)
            self.assertEqual(self.app.monitoring.poll_next(interval=1), 1)
        self.assertEqual(self.app.accounts[WALLET].next_poll, deadline)
        self.assertEqual(self.client.fetch_open_positions.call_count, 2)

    def test_shorter_interval_keeps_budget_deferral(self):
        self.app.accounts = {WALLET: Account(positions=[])}
        self.client.fetch_open_positions.return_value = []
        with patch('time.monotonic', self.clock):
            self.app.monitoring.poll_next(interval=120)
            self.clock.advance(120)
            self.client.fetch_open_positions.side_effect = DataFetchError(
                'busy', reason='budget', retry_after=30)
            self.app.monitoring.poll_next(interval=120)
            self.clock.advance(1)
            self.assertEqual(self.app.monitoring.poll_next(interval=1), 29)
        self.assertEqual(self.client.fetch_open_positions.call_count, 2)

    def test_longer_interval_respects_the_new_minimum(self):
        self.app.accounts = {WALLET: Account(positions=[])}
        self.client.fetch_open_positions.return_value = []
        with patch('time.monotonic', self.clock):
            self.app.monitoring.poll_next(interval=1)
            self.clock.advance(1)
            self.assertEqual(self.app.monitoring.poll_next(interval=120), 119)
        self.assertEqual(self.client.fetch_open_positions.call_count, 1)

    def test_monitor_fills_and_trading_both_progress_for_many_minutes(self):
        budget = RequestBudget(clock=self.clock)
        completed = 0
        for _ in range(200):
            budget.set_trading_priority(True)
            budget.begin_trading_cycle()
            budget.reserve('clearinghouseState')
            budget.reserve('clearinghouseState')
            page = budget.reserve('userFillsByTime')
            budget.record_response(page, 'userFillsByTime', [None])
            budget.schedule_trading_check(124, 1, interval=1, recurring=25)
            interval = budget.polling_interval(1, 2, ordinary_peak=120)
            budget.schedule_trading_check(124, interval, interval=interval, recurring=25)
            budget.set_trading_priority(False, release=False)
            budget.reserve('clearinghouseState')
            page = budget.reserve('userFills')
            budget.record_response(page, 'userFills', [None])
            completed += 1
            self.assertLessEqual(budget.diagnostics()['used'], 1000)
            self.clock.advance(interval)
        self.assertEqual(completed, 200)

    def test_wallet_waiting_for_fill_budget_does_not_block_another_wallet(self):
        self.app.accounts = {WALLET: Account(), OTHER: Account()}
        self.client.fetch_open_positions.side_effect = [
            DataFetchError('waiting for fills', reason='trading_capacity', retry_after=5), []]
        with patch('time.monotonic', self.clock):
            self.app.monitoring.poll_next()
            self.app.monitoring.poll_next()
        self.assertEqual(self.client.fetch_open_positions.call_args.args, (OTHER,))
        self.assertIsNotNone(self.app.accounts[OTHER].last_updated)
        self.assertEqual(self.app.accounts[WALLET].next_poll, 0)
        self.assertEqual(self.app.accounts[WALLET].failures, 0)

    def test_dynamic_interval_includes_history_headroom_and_wallet_workload(self):
        budget = RequestBudget(clock=self.clock)
        self.assertEqual(budget.polling_interval(1, 2), 1)
        self.assertEqual(budget.polling_interval(1, 100), 6)
        budget.schedule_trading_check(124, 1, interval=1, recurring=25)
        self.assertAlmostEqual(budget.polling_interval(1, 2), 60 * 27 / 901)
        self.assertAlmostEqual(budget.polling_interval(1, 2, ordinary_peak=120), 60 * 48 / 781)
        self.assertEqual(budget.polling_interval(5, 2), 5)
        budget.schedule_trading_check(149, 1, interval=1, recurring=50)
        self.assertAlmostEqual(budget.polling_interval(1, 2), 60 * 52 / 901)
        budget.set_close_priority('urgent', True)
        self.assertEqual(budget.polling_interval(1, 100), 1)

    def test_ordinary_phase_keeps_forecast_and_pending_demand_without_trading_rights(self):
        budget = RequestBudget(clock=self.clock)
        budget.set_trading_priority(True)
        for _ in range(48):
            budget.reserve('meta')
        with self.assertRaises(DataFetchError):
            budget.reserve('userFills')
        budget.schedule_trading_check(124, 5, recurring=25, interval=5)
        budget.set_trading_priority(False, release=False)
        self.assertTrue(budget.trading_waiters)
        self.assertTrue(budget.scheduled_checks)
        with self.assertRaises(DataFetchError) as error:
            budget.reserve('clearinghouseState')
        self.assertIn(error.exception.reason, ('trading_capacity', 'budget'))
        budget.set_trading_priority(False)
        self.assertFalse(budget.trading_waiters)
        self.assertFalse(budget.scheduled_checks)
