"""API reservations and cooldowns survive process clock resets and SQLite reopen."""
import json
import sqlite3
from threading import RLock
from unittest.mock import Mock

from support import ApplicationFixture
from walletwatcher.app import Application
from walletwatcher.hyperliquid.client import HyperliquidClient
from walletwatcher.hyperliquid.errors import DataFetchError
from walletwatcher.hyperliquid.rate_limit import RequestBudget
from walletwatcher.storage.request_budget import RequestBudgetStore


class PersistentBudgetTests(ApplicationFixture):
    def setUp(self):
        super().setUp()
        self.store = RequestBudgetStore(self.queue.db, self.queue.lock)
        self.store.save(dict(version=1, saved_at=self.clock(), calls=[], blocked_until=self.clock()))
        self.budget = RequestBudget(clock=self.clock, wall_clock=self.clock, store=self.store)

    def reopen(self, monotonic=0, wall=None):
        connection = sqlite3.connect(self.config.database_file)
        self.addCleanup(connection.close)
        return RequestBudget(clock=lambda: monotonic,
                             wall_clock=lambda: self.clock() if wall is None else wall,
                             store=RequestBudgetStore(connection, RLock()))

    def test_recent_reservations_survive_database_reopen_and_monotonic_reset(self):
        for _ in range(50):
            self.budget.reserve('meta')
        self.clock.advance(1)
        restored = self.reopen()
        self.assertEqual(restored.diagnostics()['used'], 1000)
        with self.assertRaises(DataFetchError) as error:
            restored.reserve('clearinghouseState')
        self.assertEqual(error.exception.reason, 'budget')
        self.assertEqual(error.exception.retry_after, 59)
        self.clock.advance(59)
        restored = self.reopen()
        self.assertEqual(restored.diagnostics()['used'], 0)
        restored.reserve('clearinghouseState')

    def test_missing_journal_waits_one_window_before_first_request(self):
        with self.queue.lock, self.queue.db:
            self.queue.db.execute('DELETE FROM request_budget')
        budget = RequestBudget(clock=self.clock, wall_clock=self.clock, store=self.store)
        with self.assertRaises(DataFetchError):
            budget.reserve('exchange')
        self.clock.advance(60)
        budget.reserve('exchange')
        self.assertEqual(self.reopen().diagnostics()['used'], 1)

    def test_reservation_is_committed_before_http_even_without_response(self):
        session = Mock()

        def post(*args, **kwargs):
            self.assertEqual(self.reopen().diagnostics()['used'], 2)
            raise AssertionError('simulated process interruption')

        session.post.side_effect = post
        client = HyperliquidClient(session, budget=self.budget)
        self.addCleanup(client.close)
        with self.assertRaisesRegex(AssertionError, 'process interruption'):
            client._request({'type': 'clearinghouseState'})
        self.assertEqual(self.reopen().diagnostics()['used'], 2)

    def test_fill_maximum_is_retained_until_response_is_persisted(self):
        reservation = self.budget.reserve('userFills')
        self.assertEqual(self.reopen().diagnostics()['used'], 120)
        self.budget.record_response(reservation, 'userFills', [None])
        self.assertEqual(self.reopen().diagnostics()['used'], 21)

    def test_cooldown_survives_restart_and_expires_by_wall_clock_age(self):
        self.budget.reserve('meta')
        self.budget.defer(90)
        self.clock.advance(20)
        restored = self.reopen(monotonic=500)
        self.assertEqual(restored.cooldown_remaining(), 70)
        with self.assertRaises(DataFetchError) as error:
            restored.reserve('exchange')
        self.assertEqual(error.exception.reason, 'rate_limit')
        self.clock.advance(70)
        self.assertEqual(self.reopen().cooldown_remaining(), 0)

    def test_backward_wall_clock_does_not_free_budget_or_cooldown(self):
        self.budget.reserve('userFills')
        self.budget.defer(90)
        restored = self.reopen(wall=self.clock() - 3600)
        self.assertEqual(restored.diagnostics()['used'], 120)
        self.assertEqual(restored.cooldown_remaining(), 90)

    def test_bot_identity_change_does_not_clear_ip_budget(self):
        self.budget.reserve('meta')
        self.queue.bind_bot('another-bot')
        self.assertEqual(self.reopen().diagnostics()['used'], 20)

    def test_invalid_journal_waits_a_full_window_instead_of_resetting_budget(self):
        invalid = ['bad json', '{}', json.dumps(dict(version=2)),
                   json.dumps(dict(version=1, saved_at=10000, blocked_until=10000,
                                   calls=[[10000, -1]])),
                   json.dumps(dict(version=1, saved_at=10000, blocked_until=10000,
                                   calls=[[10001, 20]]))]
        for data in invalid:
            with self.subTest(data=data):
                with self.queue.lock, self.queue.db:
                    self.queue.db.execute('INSERT OR REPLACE INTO request_budget VALUES (1, ?)', (data,))
                with self.assertLogs('walletwatcher.hyperliquid.rate_limit', level='WARNING'):
                    restored = self.reopen()
                self.assertEqual(restored.diagnostics()['used'], 1000)
                with self.assertRaises(DataFetchError):
                    restored.reserve('exchange')

    def test_journal_failure_prevents_http_and_is_a_known_local_refusal(self):
        store = Mock()
        store.load.return_value = dict(version=1, saved_at=0, calls=[], blocked_until=0)
        store.save.side_effect = OSError('disk full')
        client = HyperliquidClient(Mock(), budget=RequestBudget(store=store))
        self.addCleanup(client.close)
        with self.assertRaises(DataFetchError) as error:
            client._request({'type': 'clearinghouseState'})
        self.assertEqual(error.exception.reason, 'budget_storage')
        self.assertFalse(error.exception.submitted)
        client.session.post.assert_not_called()

    def test_response_save_failure_keeps_the_committed_maximum(self):
        reservation = self.budget.reserve('userFills')
        original = self.store.save
        self.store.save = Mock(side_effect=OSError('disk full'))
        with self.assertLogs('walletwatcher.hyperliquid.rate_limit', level='WARNING'):
            self.budget.record_response(reservation, 'userFills', [None])
        self.assertEqual(self.budget.diagnostics()['used'], 120)
        self.store.save = original
        self.assertEqual(self.reopen().diagnostics()['used'], 120)

    def test_cooldown_save_failure_remains_visible_and_blocks_current_process(self):
        self.store.save = Mock(side_effect=OSError('disk full'))
        with self.assertRaises(DataFetchError) as error:
            self.budget.defer(90)
        self.assertEqual(error.exception.reason, 'budget_storage')
        self.assertIsNone(error.exception.submitted)
        self.assertEqual(self.budget.cooldown_remaining(), 90)

    def test_migration_keeps_existing_outbox_tables_and_diagnostics_are_read_only(self):
        self.queue.enqueue(1, 'retained')
        self.budget.reserve('meta')
        self.assertEqual(self.queue.pending_count(), 1)
        self.store.save = Mock(wraps=self.store.save)
        self.budget.diagnostics()
        self.budget.cooldown_remaining()
        self.store.save.assert_not_called()

    def test_application_default_client_uses_the_persistent_budget(self):
        with self.queue.lock, self.queue.db:
            self.queue.db.execute('DELETE FROM request_budget')
        application = Application(self.config, bot=self.sender, outbox=self.queue)
        self.addCleanup(application.client.close)
        self.assertIsInstance(application.client.budget.store, RequestBudgetStore)
        self.assertEqual(application.client.request_status()['used'], 1000)
