"""Canonical exchange numbers and safe outer refusal diagnostics, offline only."""
import json
import unittest
from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock, patch

from hyperliquid.utils.signing import float_to_wire, recover_agent_or_user_from_l1_action

from test_autoclose import KEY, SIGNER, Exchange
from support import ApplicationFixture, WALLET, OTHER
from walletwatcher.domain.models import Account
from walletwatcher.domain.credentials import Credentials
from walletwatcher.trading.api import TradingAPI, rejection_reason
from walletwatcher.trading.policy import Market
from walletwatcher.trading.worker import AutocloseWorker


class WireTests(unittest.TestCase):
    def test_per_order_refusals_are_classified_and_raw_text_removed(self):
        client = Mock()
        api = TradingAPI(client)
        attempt = dict(order=Market('BTC', '', 0, 3).order('10', '99'), nonce=1, expires=15001)
        for text, expected in (
                ('Order could not immediately match against any resting orders.', 'no immediate match'),
                ('No liquidity available for market order.', 'no liquidity'),
                ('Price must be divisible by tick size.', 'tick size'),
                ('Order must have minimum value of $10.', 'market minimum'),
                ('Insufficient margin to place order.', 'insufficient margin'),
                ('Reduce only order would increase position.', 'reduce-only'),
                ('Order would increase open interest while open interest is capped', 'open-interest'),
                ('Order price too far from oracle', 'oracle'),
                ('Order would cause position to exceed margin tier limit', 'margin-tier'),
                ('<b>unknown</b>', 'unclassified'),
                (None, 'unclassified')):
            raw = text + ' secret ' + KEY if text is not None else None
            client._perform_request.return_value = dict(status='ok', response=dict(data=dict(statuses=[dict(error=raw)])))
            result = api.send(Credentials(OTHER, KEY), None, attempt)
            status = result['response']['data']['statuses'][0]
            self.assertIn(expected, status['rejection_reason'])
            self.assertNotIn('secret', json.dumps(result))
            self.assertNotIn(KEY, json.dumps(result))
            self.assertEqual(status['error'], status['rejection_reason'])

    def test_signed_numbers_match_sdk_and_survive_server_normalization(self):
        client = Mock()
        api = TradingAPI(client)
        for size in ('10.000', '-123.4500', '1000', '0.000001'):
            for price in ('99.000', '0.001230', '1000000', '1.2000'):
                with self.subTest(size=size, price=price):
                    order = Market('PUMP', '', 1, 6).order(size, price)
                    self.assertEqual(order['p'], float_to_wire(float(price)))
                    self.assertEqual(order['s'], float_to_wire(abs(float(size))))
                    order['c'] = '0x' + '1' * 32
                    attempt = dict(order=order, nonce=123456, expires=138456)
                    for vault in (None, OTHER):
                        api.send(Credentials(OTHER, KEY), vault, attempt)
                        payload = client._perform_request.call_args.args[0]
                        parsed = deepcopy(payload['action'])
                        for item in parsed['orders']:
                            for field in ('p', 's'):
                                item[field] = float_to_wire(float(item[field]))
                        signer = recover_agent_or_user_from_l1_action(
                            parsed, payload['signature'], vault, payload['nonce'], payload['expiresAfter'], True)
                        self.assertEqual(signer.lower(), SIGNER)
                        self.assertEqual(Decimal(order['p']), Decimal(price))

    def test_outer_rejection_is_classified_without_exposing_response(self):
        client = Mock()
        api = TradingAPI(client)
        attempt = dict(order=Market('MON', '', 2, 3).order('10.000', '99.000'), nonce=1, expires=15001)
        for text, expected in (
                ('L1 error: User or API Wallet secret does not exist.', 'signer or signature'),
                ('Must deposit before performing actions. User: secret', 'signer or signature'),
                ('Invalid signature secret', 'signer or signature'),
                ('Nonce already used secret', 'nonce'),
                ('Request expired secret', 'signed request expired'),
                ('Too many requests secret', 'action limit'),
                ('<b>unrecognized secret</b>', 'unclassified'),
                ({'secret': KEY}, 'unclassified')):
            client._perform_request.return_value = dict(status='err', response=text)
            result = api.send(Credentials(OTHER, KEY), None, attempt)
            self.assertIn(expected, result['rejection_reason'])
            self.assertNotIn('secret', json.dumps(result))
            self.assertNotIn(KEY, json.dumps(result))


class RefusalJournalTests(ApplicationFixture):
    def test_per_order_reason_is_journaled_notified_and_logged_without_resending(self):
        self.app.accounts[WALLET] = Account()
        self.app.credentials.save(1, OTHER, KEY)
        store = self.app.autoclose_store
        exchange = Exchange(self.clock)
        worker = AutocloseWorker(store, exchange, credentials=self.app.credentials,
                                 access=self.app.autoclose_access, requests=self.app.client,
                                 stop=self.app.stop, clock=self.clock)
        store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        worker.cycle()
        exchange.source = Decimal(0)
        client = Mock()
        api = TradingAPI(client)
        client._perform_request.return_value = dict(status='ok', response=dict(data=dict(statuses=[
            dict(error='Reduce only order would increase position. secret ' + KEY)])))
        result = api.send(Credentials(OTHER, KEY), None, dict(
            order=Market('BTC', '', 0, 3).order('10', '99'), nonce=1, expires=15001))
        reason = result['response']['data']['statuses'][0]['rejection_reason']
        exchange.unknown = True
        with patch.object(exchange, 'send', return_value=result) as send:
            with self.assertLogs('walletwatcher.trading.worker', level='WARNING') as logs:
                worker.cycle()
            self.assertIn('pending', store.active()[0])
            worker.cycle()  # Reconcile the explicit refusal; minimum retry interval still applies.
        self.assertEqual(send.call_count, 1)
        attempt = json.loads(self.queue.db.execute('SELECT data FROM autoclose_attempts').fetchone()[0])
        self.assertTrue(attempt['rejected'])
        self.assertEqual(attempt['error'], reason)
        self.assertNotIn('pending', store.active()[0])
        self.assertTrue(attempt['resolved'])
        notices = '\n'.join(job['text'] for job in self.jobs())
        combined = json.dumps(attempt) + notices + ''.join(logs.output)
        self.assertIn(reason, notices)
        self.assertIn(reason, ''.join(logs.output))
        self.assertNotIn('secret', combined)
        self.assertNotIn(KEY, combined)

    def test_outer_refusal_records_safe_reason_and_stops_without_retry(self):
        self.app.accounts[WALLET] = Account()
        self.app.credentials.save(1, OTHER, KEY)
        store = self.app.autoclose_store
        exchange = Exchange(self.clock)
        worker = AutocloseWorker(store, exchange, credentials=self.app.credentials,
                                 access=self.app.autoclose_access, requests=self.app.client,
                                 stop=self.app.stop, clock=self.clock)
        store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        worker.cycle()
        exchange.source = Decimal(0)
        reason = rejection_reason('L1 error: User or API Wallet secret does not exist.')
        with patch.object(exchange, 'send', return_value=dict(status='err', rejection_reason=reason)) as send:
            with self.assertLogs('walletwatcher.trading.worker', level='WARNING') as logs:
                worker.cycle()
            worker.cycle()
        self.assertEqual(send.call_count, 1)
        self.assertFalse(store.active())
        data = json.loads(self.queue.db.execute('SELECT data FROM autoclose_rules').fetchone()[0])
        attempt = json.loads(self.queue.db.execute('SELECT data FROM autoclose_attempts').fetchone()[0])
        self.assertEqual(data['state'], 'failed')
        self.assertNotIn('pending', data)
        self.assertTrue(attempt['resolved'])
        self.assertEqual(attempt['error'], reason)
        self.assertIn(reason, self.jobs()[-1]['text'])
        self.assertIn(reason, ''.join(logs.output))
        self.assertNotIn('secret', json.dumps(data) + json.dumps(attempt) + ''.join(logs.output))
