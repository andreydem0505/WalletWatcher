"""Mass source closure with real gateway parsing/signing and simulated HTTP only."""
from decimal import Decimal
from unittest.mock import Mock
import json
from hyperliquid.utils.signing import float_to_wire, recover_agent_or_user_from_l1_action

from support import ApplicationFixture, WALLET, OTHER
from test_autoclose import Exchange, KEY, SIGNER, fill
from walletwatcher.domain.models import Account
from walletwatcher.hyperliquid.client import HyperliquidClient
from walletwatcher.hyperliquid.errors import DataFetchError
from walletwatcher.hyperliquid.rate_limit import RequestBudget
from walletwatcher.storage.autoclose import AutocloseStore
from walletwatcher.trading.api import TradingAPI
from walletwatcher.trading.worker import AutocloseWorker


class MassCloseTests(ApplicationFixture):
    def test_complete_pass_admission_waits_for_enough_weight_without_charging(self):
        budget = RequestBudget(clock=self.clock)
        for _ in range(30):
            budget.reserve('meta')
        self.clock.advance(10)
        for _ in range(5):
            budget.reserve('meta')
        before = list(budget.calls)
        with self.assertRaises(DataFetchError) as caught:
            budget.require_trading_capacity(493)
        self.assertEqual(caught.exception.retry_after, 50)
        self.assertFalse(caught.exception.submitted)
        self.assertEqual(list(budget.calls), before)
        self.clock.advance(50)
        budget.require_trading_capacity(493)
        self.assertEqual(budget.diagnostics()['used'], 100)
        budget.defer(20)
        with self.assertRaises(DataFetchError) as caught:
            budget.require_trading_capacity(493)
        self.assertEqual(caught.exception.reason, 'rate_limit')

    def setUp(self):
        super().setUp()
        self.coins = ['HYPE', 'SOL', 'ENA', 'ETH', 'BTC', 'PUMP', 'NEAR', 'MON',
                      'ZEC', 'XRP', 'LIT', 'CASHCAT', 'PONS', 'PEPE']
        self.app.accounts = {WALLET: Account()}
        self.app.credentials.save(1, OTHER, KEY)
        self.store = self.app.autoclose_store
        self.worker = AutocloseWorker(self.store, Exchange(self.clock), credentials=self.app.credentials,
                                     access=self.app.autoclose_access, requests=self.client,
                                     stop=self.app.stop, clock=self.clock)
        for coin in self.coins:
            self.store.create(1, WALLET, coin, self.app.credentials.version(1))
        self.worker.cycle()
        self.own = dict.fromkeys(self.coins, Decimal('10.000'))
        self.history = [fill(start='0', side='B', stamp=int(self.clock() * 1000) - 1,
                             oid=100 + index, tid=100 + index, coin=coin)
                        for index, coin in enumerate(self.coins)]
        for index, rule in enumerate(self.store.active()):
            rule['market']['asset'] = index
            self.store.save(rule)
        self.sent = {}
        self.session = Mock()
        self.session.post.side_effect = self.respond
        self.http = HyperliquidClient(self.session, clock=self.clock,
                                      personal_session_factory=lambda: self.session)
        self.addCleanup(self.http.close)
        self.worker.requests = self.http
        self.worker.api = TradingAPI(self.http)
        self.addCleanup(self.worker.api.close)

    def respond(self, url, json, **kwargs):
        self.assertLessEqual(self.http.request_status()['used'], 1000)
        kind = json.get('type')
        if url.endswith('/exchange'):
            order = json['action']['orders'][0]
            for field in ('p', 's'):
                self.assertEqual(order[field], float_to_wire(float(order[field])))
            signer = recover_agent_or_user_from_l1_action(
                json['action'], json['signature'], json['vaultAddress'], json['nonce'], json['expiresAfter'], True)
            self.assertEqual(signer.lower(), SIGNER)
            self.assertTrue(order['r'])
            self.assertEqual(order['t'], {'limit': {'tif': 'Ioc'}})
            coin = self.coins[order['a']]
            self.assertNotIn(coin, [value[1] for value in self.sent.values()])
            self.assertEqual(Decimal(order['s']), self.own[coin])
            oid = len(self.sent) + 1
            self.sent[order['c']] = (oid, coin)
            self.clock.advance(.001)
            self.history.append(fill(start=str(self.own[coin]), size=order['s'],
                                     stamp=int(self.clock() * 1000), oid=oid, tid=oid, coin=coin))
            self.own[coin] = Decimal(0)
            data = dict(status='ok', response=dict(data=dict(statuses=[
                dict(filled=dict(oid=oid, totalSz=order['s'], avgPx='100'))])))
        elif kind == 'clearinghouseState':
            sizes = dict.fromkeys(self.coins, 0) if json['user'] == WALLET else self.own
            data = dict(time=int(self.clock() * 1000), assetPositions=[
                dict(position=dict(coin=coin, szi=str(size))) for coin, size in sizes.items()])
        elif kind == 'userRole':
            data = dict(role='agent', data=dict(user=OTHER)) if json['user'] == SIGNER else dict(role='user')
        elif kind == 'allMids':
            data = dict.fromkeys(self.coins, '100')
        elif kind == 'userFills':
            data = list(self.history)
        elif kind == 'userFillsByTime':
            data = [item for item in self.history if json['startTime'] <= item['time'] <= json['endTime']]
        elif kind == 'orderStatus':
            oid, coin = self.sent[json['oid']]
            data = dict(status='order', order=dict(status='filled', order=dict(oid=oid, coin=coin, cloid=json['oid'])))
        else:
            self.fail('Unexpected simulated request')
        result = Mock(status_code=200)
        result.json.return_value = data
        return result

    def drain(self):
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            for _ in range(1000):  # Fresh rules bootstrap history only when triggered.
                if not self.store.active():
                    return
                self.worker.cycle()
                self.assertLessEqual(self.http.request_status()['used'], 1000)
                self.clock.advance(1)
        self.assertFalse(self.store.active(), 'Mass closure did not make sustained progress')

    def test_all_fourteen_positions_close_gradually_without_duplicate_orders(self):
        self.drain()
        self.assertEqual(len(self.sent), 14)
        self.assertTrue(all(size == 0 for size in self.own.values()))
        notices = [job['text'] for job in self.jobs()]
        self.assertEqual(sum('market close confirmed' in text for text in notices), 14)

    def test_budget_wait_survives_restart_and_does_not_repeat_http_checks(self):
        for _ in range(50):
            self.http.budget.reserve('meta')
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            self.worker.cycle()
        count = self.session.post.call_count
        self.worker = AutocloseWorker(AutocloseStore(self.queue, '12345'), self.worker.api,
                                     credentials=self.app.credentials, access=self.app.autoclose_access,
                                     requests=self.http, stop=self.app.stop, clock=self.clock)
        for _ in range(10):
            self.clock.advance(1)
            self.worker.cycle()
        self.assertEqual(self.session.post.call_count, count)
        self.drain()
        self.assertEqual(len(self.sent), 14)

    def test_position_reopened_before_trigger_selection_is_closed(self):
        for _ in range(40):
            self.http.budget.reserve('meta')
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            self.worker.cycle()
        self.history.append(fill(stamp=int(self.clock() * 1000), oid=999, tid=999, coin='HYPE'))
        self.history.append(fill(start='0', size='4', side='B', stamp=int(self.clock() * 1000),
                                 oid=1000, tid=1000, coin='HYPE'))
        self.own['HYPE'] = Decimal(4)
        self.drain()
        self.assertEqual(self.own['HYPE'], 0)
        self.assertIn('HYPE', [value[1] for value in self.sent.values()])
        self.assertEqual(len(self.sent), 14)


class RetryCapacityTests(ApplicationFixture):
    def setUp(self):
        super().setUp()
        self.app.accounts[WALLET] = Account()
        self.app.credentials.save(1, OTHER, KEY)
        self.store = self.app.autoclose_store
        self.exchange = Exchange(self.clock)
        self.worker = AutocloseWorker(self.store, self.exchange, credentials=self.app.credentials,
                                     access=self.app.autoclose_access, requests=self.client,
                                     stop=self.app.stop, clock=self.clock)
        self.store.create(1, WALLET, 'BTC', self.app.credentials.version(1))
        self.worker.cycle()

    def check_retry_capacity(self, *, reject):
        self.exchange.fraction = Decimal('.5')
        self.exchange.reject = reject
        self.exchange.source = Decimal(0)
        self.worker.cycle()
        self.clock.advance(3)
        rule = self.store.active()[0]
        rule['history_anchor'] = dict(time=rule['checkpoint'], coin='BTC', tid='1')
        self.store.save(rule)
        client = HyperliquidClient(Mock(), clock=self.clock)
        self.addCleanup(client.close)
        self.worker.requests = client
        for _ in range(40):
            client.budget.reserve('meta')
        for name, operation in (('position', 'clearinghouseState'), ('fills', 'userFillsByTime'),
                                ('status', 'orderStatus'), ('send', 'exchange')):
            original = getattr(self.exchange, name)
            def wrapped(*args, original=original, operation=operation, **kwargs):
                reservation = client.budget.reserve(operation)
                result = original(*args, **kwargs)
                client.budget.record_response(reservation, operation, result)
                self.assertLessEqual(client.request_status()['used'], 1000)
                return result
            setattr(self.exchange, name, wrapped)
        authority = self.exchange.authority
        def checked_authority(*args):
            client.budget.reserve('userRole')
            client.budget.reserve('userRole')
            return authority(*args)
        self.exchange.authority = Mock(side_effect=checked_authority)
        with self.assertLogs('walletwatcher.trading.worker', level='WARNING'):
            self.worker.cycle()
        rule = self.store.active()[0]
        self.assertEqual(rule['last_check_error']['stage'], 'waiting for complete close-check capacity')
        self.assertNotIn('pending', rule)
        self.assertEqual(rule['attempts'], 1)
        self.assertEqual(rule['filled'], '0' if reject else '5.0')
        self.exchange.authority.assert_not_called()
        self.assertEqual(len(self.exchange.orders), 1)
        self.assertGreater(rule['check_retry_at'], self.clock())
        # Waiting does not start another validation, even after worker restart.
        self.worker = AutocloseWorker(self.store, self.exchange, credentials=self.app.credentials,
                                     access=self.app.autoclose_access, requests=client,
                                     stop=self.app.stop, clock=self.clock)
        self.clock.advance(1)
        self.worker.cycle()
        self.exchange.authority.assert_not_called()
        self.clock.advance(rule['check_retry_at'] - self.clock())
        self.exchange.reject = False
        self.exchange.fraction = Decimal(1)
        self.worker.cycle()
        self.assertEqual(len(self.exchange.orders), 2)
        self.assertEqual(self.exchange.orders[0]['order']['p'], self.exchange.orders[1]['order']['p'])
        self.assertEqual(self.exchange.orders[1]['order']['s'], '10' if reject else '5')
        self.clock.advance(3)
        self.worker.cycle()
        self.assertFalse(self.store.active())
        rule = json.loads(self.queue.db.execute('SELECT data FROM autoclose_rules').fetchone()[0])
        self.assertEqual(rule['state'], 'done')
        self.assertEqual(Decimal(rule['filled']), 10)

    def test_partial_fill_waits_before_permissions_then_closes_remainder(self):
        self.check_retry_capacity(reject=False)

    def test_rejected_ioc_waits_before_permissions_then_retries(self):
        self.check_retry_capacity(reject=True)
