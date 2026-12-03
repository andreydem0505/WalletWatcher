"""Shared IP request accounting, independent of HTTP sessions and API parsing."""
from collections import deque
from email.utils import parsedate_to_datetime
import math
import logging
import threading
import time

from walletwatcher.hyperliquid.errors import DataFetchError

WINDOW_SECONDS = 60
FILL_REQUESTS = frozenset(('userFills', 'userFillsByTime'))
logger = logging.getLogger(__name__)
REQUEST_WEIGHTS = {
    'clearinghouseState': 2,
    'spotClearinghouseState': 2,
    'allMids': 2,
    'orderStatus': 2,
    'userFills': 120,
    'userFillsByTime': 120,
    'userRole': 60,
    'exchange': 1,
}


def retry_delay(value):
    """Parse either Retry-After seconds or an HTTP date, with a safe fallback."""
    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, AttributeError, OverflowError):
            return 30
    return max(1, delay) if math.isfinite(delay) else 30


class RequestBudget:
    """Atomically admit requests and protect pending and scheduled trading demand.

    Reservations remain mutable so response-dependent fill weights can be
    corrected while concurrent HTTP requests share the same rolling window.
    """

    def __init__(self, limit=1000, clock=time.monotonic, *, store=None, wall_clock=time.time):
        self.limit = limit
        self.clock = clock
        self.lock = threading.Lock()
        self.worker = threading.local()
        self.calls = deque()
        self.trading_waiters = {}
        self.scheduled_checks = {}
        self.closing_rules = set()
        self.activation_source = lambda: ()
        self.blocked_until = 0.0
        self.store, self.wall_clock = store, wall_clock
        if store is not None:
            self._restore()

    def _restore(self):
        """Translate persisted wall-clock ages to this process's monotonic clock."""
        now = self.clock()
        try:
            state = self.store.load()
            if state is None:
                # On upgrade or a missing journal, prior traffic is unknown.
                self.calls = deque([[now, self.limit, False]])
                return
            if state['version'] != 1:
                raise ValueError('Unsupported budget state')
            saved_at, blocked_until = float(state['saved_at']), float(state['blocked_until'])
            if not math.isfinite(saved_at) or not math.isfinite(blocked_until):
                raise ValueError('Invalid budget timestamp')
            elapsed = max(0, self.wall_clock() - saved_at)
            restored = []
            for stamp, weight in state['calls']:
                stamp = float(stamp)
                if not math.isfinite(stamp) or stamp > saved_at or type(weight) is not int or weight <= 0:
                    raise ValueError('Invalid budget reservation')
                age = saved_at - stamp + elapsed
                if age < WINDOW_SECONDS:
                    restored.append([now - age, weight, False])
            self.calls = deque(sorted(restored))
            self.blocked_until = now + max(0, blocked_until - saved_at - elapsed)
        except (ValueError, TypeError, KeyError, OverflowError):
            # An unreadable journal cannot justify a fresh full minute of traffic.
            self.calls = deque([[now, self.limit, False]])
            logger.warning('Invalid API budget journal; waiting one full budget window')

    def _persist(self):
        if self.store is None:
            return
        now, wall_now = self.clock(), self.wall_clock()
        self.store.save(dict(version=1, saved_at=wall_now,
                             calls=[[wall_now - max(0, now - stamp), weight]
                                    for stamp, weight, _ in self.calls if stamp > now - WINDOW_SECONDS],
                             blocked_until=wall_now + max(0, self.blocked_until - now)))

    def set_close_priority(self, rule_id, enabled):
        with self.lock:
            if enabled:
                self.closing_rules.add(rule_id)
            else:
                self.closing_rules.discard(rule_id)

    def set_activation_source(self, source):
        """Bind committed queued registrations, without caching a stale flag."""
        with self.lock:
            self.activation_source = source

    def sync_close_priorities(self, rule_ids):
        with self.lock:
            self.closing_rules = set(rule_ids)

    def set_trading_priority(self, enabled, *, release=True):
        self.worker.trading = bool(enabled)
        if not enabled and release:
            with self.lock:
                self.trading_waiters.pop(threading.current_thread(), None)
                self.scheduled_checks.pop(threading.current_thread(), None)

    def polling_interval(self, minimum, ordinary_weight, *, ordinary_peak=0):
        """Pace a shared polling round while retaining fill-reservation headroom.

        The forecast is advisory: reserve() still admits every actual request,
        including portfolio traffic and unexpectedly large history responses.
        """
        with self.lock:
            if self.closing_rules or self.activation_source():
                return minimum  # Reconciliation must not wait for an ordinary sweep.
            scheduled = self.scheduled_checks.get(threading.current_thread())
            _, peak, _, recurring = scheduled or (0, 0, 0, 0)
            # Ordinary alerts also need a fill page. Keep room to reserve its
            # maximum weight, and pace for at least one nonempty page per round.
            if scheduled and ordinary_peak:
                ordinary_weight += 21
            capacity = max(1, self.limit - (peak - recurring) - ordinary_peak)
            return max(minimum, WINDOW_SECONDS * (recurring + ordinary_weight) / capacity)

    def begin_trading_cycle(self):
        self.worker.cycle_calls = []

    def schedule_trading_check(self, weight, delay, *, interval=WINDOW_SECONDS, recurring=0):
        """Forecast recurring checks before admitting ordinary traffic.

        Weight expiring before the check's deadline is available to ordinary
        requests now. This is a forecast, not a charge or a fixed budget split.
        """
        with self.lock:
            owner = threading.current_thread()
            if weight:
                observed = getattr(self.worker, 'last_cycle_weight', 0)
                if delay:
                    observed = sum(call[1] for call in getattr(self.worker, 'cycle_calls', []))
                    self.worker.last_cycle_weight = observed
                expected = max(recurring, observed)
                peak = expected + max(0, weight - recurring)
                self.scheduled_checks[owner] = (self.clock() + delay, peak, max(1, interval), expected)
            else:
                self.scheduled_checks.pop(owner, None)

    def set_trading_rule(self, rule_id):
        self.worker.trading_rule = rule_id

    def satisfy_trading_request(self, operation):
        """A valid shared response can fulfill demand without another reservation."""
        with self.lock:
            if getattr(self.worker, 'trading', False):
                self._clear_trading_demand(operation)

    def _clear_trading_demand(self, operation):
        owner = threading.current_thread()
        pending = self.trading_waiters.get(owner, {})
        pending.pop((getattr(self.worker, 'trading_rule', None), operation), None)
        if not pending:
            self.trading_waiters.pop(owner, None)

    def finish_trading_cycle(self, active_rules):
        # Retry backoff must not release a rule's priority; cancellation must.
        with self.lock:
            owner = threading.current_thread()
            pending = self.trading_waiters.get(owner, {})
            for key in list(pending):
                if key[0] not in active_rules:
                    del pending[key]
            if not pending:
                self.trading_waiters.pop(owner, None)
            self.closing_rules.intersection_update(active_rules)
        self.worker.trading_rule = None

    def reserve_for_trading(self, enabled):
        # The worker declares scheduled demand separately; no fixed split.
        if not enabled:
            with self.lock:
                self.trading_waiters.clear()
                self.scheduled_checks.clear()
                self.closing_rules.clear()

    def reserve(self, operation):
        with self.lock:
            if self.closing_rules and (not getattr(self.worker, 'trading', False)
                                       or getattr(self.worker, 'trading_rule', None) not in self.closing_rules):
                raise DataFetchError('Automatic position closing has priority; ordinary requests are paused',
                                     operation=operation, reason='trading_priority',
                                     retry_after=1, submitted=False)
            queued = self.activation_source()
            if queued and not self.closing_rules and (
                    not getattr(self.worker, 'trading', False)
                    or getattr(self.worker, 'trading_rule', None) not in queued):
                raise DataFetchError('Autoclose registration has priority; ordinary requests are paused',
                                     operation=operation, reason='trading_capacity', retry_after=1, submitted=False)
            if self.clock() < self.blocked_until:
                raise DataFetchError('Hyperliquid rate-limit cooldown is active',
                                     operation=operation, reason='rate_limit',
                                     retry_after=max(1, self.blocked_until - self.clock()),
                                     submitted=False)
            return self._reserve_weight(operation)

    def require_trading_capacity(self, weight):
        """Admit a complete close pass without charging or bypassing request checks.

        The exclusive closing rule executes sequentially; ordinary requests
        cannot consume this headroom while its pass is running.
        """
        with self.lock:
            now = self.clock()
            if now < self.blocked_until:
                raise DataFetchError('Hyperliquid rate-limit cooldown is active', reason='rate_limit',
                                     retry_after=self.blocked_until - now, submitted=False)
            while self.calls and self.calls[0][0] <= now - WINDOW_SECONDS:
                self.calls.popleft()
            total = sum(call[1] for call in self.calls)
            if total + weight > self.limit:
                raise DataFetchError('Waiting for capacity for a complete close validation',
                                     reason='budget', retry_after=self._retry_after(now, total, weight),
                                     submitted=False)

    def _reserve_weight(self, operation):
        now = self.clock()
        while self.calls and self.calls[0][0] <= now - WINDOW_SECONDS:
            self.calls.popleft()
        # Fill requests reserve the 2000-item upper bound before sending.
        weight = REQUEST_WEIGHTS.get(operation, 20)
        priority = getattr(self.worker, 'trading', False)
        total = sum(call[1] for call in self.calls)
        if priority:
            self._update_trading_demand(operation, weight, total)
        else:
            self._protect_scheduled_checks(operation, now, weight)
        # One worker makes sequential requests, so protect its largest pending
        # operation rather than summing all the stages it may retry.
        reserve = 0 if priority else sum(max(pending.values()) for pending in self.trading_waiters.values())
        if total + weight + reserve > self.limit:
            raise DataFetchError('Hyperliquid request weight budget exhausted; retrying later',
                                 operation=operation, reason='budget',
                                 retry_after=self._retry_after(now, total, weight + reserve),
                                 submitted=False)
        reservation = [now, weight, priority]
        self.calls.append(reservation)
        if priority and hasattr(self.worker, 'cycle_calls'):
            self.worker.cycle_calls.append(reservation)
        try:
            self._persist()  # Commit the maximum reservation before HTTP starts.
        except Exception as error:
            raise DataFetchError('API budget journal could not be saved', operation=operation,
                                 reason='budget_storage', retry_after=1, submitted=False) from error
        return reservation

    def _protect_scheduled_checks(self, operation, now, weight):
        for due, peak, interval, recurring in self.scheduled_checks.values():
            deadline = max(now, due)
            prior_checks = 0
            # Protect each deadline until this proposed request expires. Earlier
            # checks consume their observed weight; the current one needs room
            # for its full reservation even when responses are usually small.
            while deadline < now + WINDOW_SECONDS:
                projected = sum(used for stamp, used, _ in self.calls if stamp > deadline - WINDOW_SECONDS)
                if projected + weight + peak + prior_checks * recurring > self.limit:
                    raise DataFetchError('Capacity is needed for scheduled autoclose checks; ordinary requests are paused',
                                         operation=operation, reason='trading_capacity',
                                         retry_after=max(1, due - now), submitted=False)
                prior_checks += 1
                deadline += interval

    def _update_trading_demand(self, operation, weight, total):
        owner = threading.current_thread()
        key = (getattr(self.worker, 'trading_rule', None), operation)
        if total + weight > self.limit and weight <= self.limit:
            self.trading_waiters.setdefault(owner, {})[key] = weight
        else:
            self._clear_trading_demand(operation)

    def _retry_after(self, now, total, required):
        retry_at = now + WINDOW_SECONDS
        for stamp, used, _ in self.calls:
            total -= used
            if total + required <= self.limit:
                retry_at = stamp + WINDOW_SECONDS
                break
        return max(1, retry_at - now)

    def record_response(self, reservation, operation, data):
        if operation in FILL_REQUESTS and isinstance(data, list):
            with self.lock:
                previous = reservation[1]
                reservation[1] = 20 + math.ceil(len(data) / 20)
                try:
                    self._persist()
                except Exception:
                    # The previously committed maximum remains safe after restart.
                    reservation[1] = max(previous, reservation[1])
                    logger.warning('Could not persist API response weight; keeping the full reservation')

    def defer(self, delay):
        """Only the exchange's actual HTTP 429 establishes a global cooldown."""
        with self.lock:
            self.blocked_until = max(self.blocked_until, self.clock() + delay)
            try:
                self._persist()
            except Exception as error:
                raise DataFetchError('API cooldown journal could not be saved',
                                     reason='budget_storage', retry_after=delay) from error

    def cooldown_remaining(self):
        with self.lock:
            return max(0, self.blocked_until - self.clock())

    def diagnostics(self):
        """Read current usage and admission policy without reserving any weight."""
        with self.lock:
            now = self.clock()
            used = sum(weight for stamp, weight, _ in self.calls if stamp > now - WINDOW_SECONDS)
            pending = sum(max(demand.values()) for demand in self.trading_waiters.values() if demand)
            cooldown = max(0, self.blocked_until - now)
            pause = None
            pause_reason = None
            if self.closing_rules:
                pause = 'automatic closing has priority'
                pause_reason = 'trading_priority'
            elif cooldown:
                pause = 'exchange cooldown'
                pause_reason = 'rate_limit'
            elif self.activation_source():
                pause = 'autoclose registration has priority'
                pause_reason = 'trading_capacity'
            else:
                try:
                    self._protect_scheduled_checks('clearinghouseState', now, REQUEST_WEIGHTS['clearinghouseState'])
                except DataFetchError as error:
                    pause = 'capacity reserved for scheduled autoclose checks'
                    pause_reason = error.reason
                if pause is None and used + pending + REQUEST_WEIGHTS['clearinghouseState'] > self.limit:
                    pause = 'request budget is busy'
                    pause_reason = 'budget'
            return dict(used=used, limit=self.limit, cooldown=cooldown, pending=pending,
                        scheduled=bool(self.scheduled_checks), monitor_pause=pause, monitor_pause_reason=pause_reason)
