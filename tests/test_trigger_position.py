"""Select the user's current position at the source trigger, never at registration."""
from decimal import Decimal
from unittest.mock import patch

from support import ApplicationFixture, WALLET, OTHER
from test_autoclose import Exchange, KEY
from walletwatcher.domain.models import Account
from walletwatcher.hyperliquid.errors import DataFetchError
from walletwatcher.trading.worker import AutocloseWorker


class TriggerPositionTests(ApplicationFixture):
    def setUp(self):
        super().setUp()
        self.app.accounts[WALLET] = Account()
        self.app.credentials.save(1, OTHER, KEY)
        self.store = self.app.autoclose_store
        self.exchange = Exchange(self.clock)
        self.worker = self.new_worker()

    def new_worker(self):
        return AutocloseWorker(self.store, self.exchange, credentials=self.app.credentials,
                               access=self.app.autoclose_access, requests=self.client,
                               stop=self.app.stop, clock=self.clock)

    def arm(self):
        self.store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        self.worker.cycle()
        self.assertTrue(self.store.active()[0]['target_at_trigger'])

    def trigger(self):
        self.exchange.source = Decimal(0)
        self.clock.advance(1)
        self.worker.cycle()

    def test_registration_and_idle_polls_do_not_read_own_position_or_fills(self):
        self.exchange.own = Decimal(0)
        with patch.object(self.exchange, 'position', wraps=self.exchange.position) as positions, \
                patch.object(self.exchange, 'fills', side_effect=AssertionError('No user history before trigger')):
            self.arm()
            for _ in range(3):
                self.clock.advance(5)
                self.worker.cycle()
        self.assertTrue(all(call.args[0] == WALLET for call in positions.call_args_list))
        rule = self.store.active()[0]
        for field in ('original_size', 'own_size', 'checkpoint', 'boundary'):
            self.assertNotIn(field, rule)
        self.client.schedule_trading_check.assert_called_with(2, 5, interval=5, recurring=2)
        self.assertFalse(self.exchange.orders)

    def test_position_opened_after_registration_closes_in_either_direction(self):
        for own in (Decimal(12), Decimal(-7)):
            with self.subTest(own=own):
                self.exchange.source = Decimal(100)
                self.exchange.own = Decimal(0)
                self.arm()
                self.clock.advance(1)
                self.exchange.trade(abs(own), 'B' if own > 0 else 'A')
                self.trigger()
                self.assertEqual(self.exchange.orders[-1]['order']['s'], str(abs(own)))
                self.assertEqual(self.exchange.orders[-1]['order']['b'], own < 0)
                self.clock.advance(3)
                self.worker.cycle()
                self.assertFalse(self.store.active())
                self.assertIn('market close confirmed', self.jobs()[-1]['text'])

    def test_manual_close_and_reopen_before_trigger_does_not_cancel_rule(self):
        self.arm()
        self.clock.advance(1)
        self.exchange.trade(10)
        self.worker.cycle()
        self.assertTrue(self.store.active())
        self.exchange.trade(4, 'B')
        self.worker = self.new_worker()
        self.trigger()
        self.assertEqual(self.exchange.orders[-1]['order']['s'], '4')

    def test_no_position_at_trigger_finishes_once_without_waiting_for_a_future_open(self):
        self.arm()
        self.exchange.own = Decimal(0)
        with patch.object(self.exchange, 'fills', side_effect=AssertionError('No history for an empty position')):
            self.trigger()
        self.assertFalse(self.store.active())
        self.assertFalse(self.exchange.orders)
        self.assertIn('no open position at the trigger', self.jobs()[-1]['text'])
        self.exchange.trade(10, 'B')
        self.worker.cycle()
        self.assertFalse(self.exchange.orders)

    def test_own_history_failure_at_trigger_retries_and_survives_restart(self):
        self.arm()
        with patch.object(self.exchange, 'fills', side_effect=DataFetchError('offline')):
            self.trigger()
        self.assertNotIn('original_size', self.store.active()[0])
        self.assertFalse(self.exchange.orders)
        self.worker = self.new_worker()
        self.clock.advance(1)
        self.worker.cycle()
        self.assertEqual(len(self.exchange.orders), 1)

    def test_manual_close_reopen_after_first_send_never_gets_a_second_order(self):
        self.arm()
        self.exchange.fraction = Decimal('.5')
        self.trigger()
        self.clock.advance(1)
        self.exchange.trade(5)
        self.exchange.trade(10, 'B')
        self.worker = self.new_worker()
        self.clock.advance(3)
        self.worker.cycle()
        self.assertFalse(self.store.active())
        self.assertEqual(len(self.exchange.orders), 1)
        self.assertEqual(self.exchange.own, 10)

    def test_manual_reopen_during_final_validation_does_not_get_closed(self):
        self.arm()
        original = self.exchange.position
        own_reads = []
        def position(address, market, fresh=False):
            if address == OTHER:
                own_reads.append(fresh)
                if len(own_reads) == 3:  # Trigger selection, cached read, final fresh read.
                    self.exchange.trade(10)
                    self.exchange.trade(6, 'B')
            return original(address, market, fresh)
        with patch.object(self.exchange, 'position', side_effect=position):
            self.trigger()
        self.assertFalse(self.exchange.orders)
        self.assertFalse(self.store.active())
        self.assertEqual(self.exchange.own, 6)

    def test_cancelled_unselected_rule_never_reads_user_data(self):
        self.arm()
        self.store.cancel(1)
        with patch.object(self.exchange, 'position', side_effect=AssertionError('Cancelled')):
            self.worker.cycle()
        self.assertFalse(self.store.active())
