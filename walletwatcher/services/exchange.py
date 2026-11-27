"""Run autoclose checks and ordinary wallet polls on one supervised thread."""
import time
from threading import Event

from walletwatcher.hyperliquid.rate_limit import REQUEST_WEIGHTS


class ExchangeService:
    def __init__(self, monitoring, autoclose, stop, *, changed=None):
        self.monitoring, self.autoclose, self.stop = monitoring, autoclose, stop
        self.changed = changed if changed is not None else Event()

    def run(self, heartbeat):
        # Autoclose owns interruption reporting, priority recovery and cleanup.
        self.autoclose.run(heartbeat, between_cycles=self.poll_wallets)

    def poll_wallets(self, heartbeat):
        if self.changed.is_set():
            self.changed.clear()
            return  # Re-read rules before waiting or using an obsolete forecast.
        monitoring = self.monitoring
        with monitoring.lock:
            weight = 2 * len(monitoring.accounts) * len(monitoring.config.perp_dexs)
        interval = monitoring.client.polling_interval(
            monitoring.config.poll_interval, weight,
            ordinary_peak=REQUEST_WEIGHTS['userFills'] if weight else 0)
        self.autoclose.schedule_next_check(self.autoclose.store.active(), interval, interval=interval)
        deadline = time.monotonic() + interval
        ready_at = time.monotonic()
        while not self.stop.is_set() and time.monotonic() < deadline:
            if self.changed.is_set():
                self.changed.clear()
                return
            heartbeat()
            if time.monotonic() >= ready_at:
                delay = monitoring.poll_next(interval)
                ready_at = time.monotonic() + delay
            # Revisit autoclose after each wallet, even if a full sweep is slow.
            now = time.monotonic()
            self.changed.wait(min(1, max(0, ready_at - now), max(0, deadline - now)))
