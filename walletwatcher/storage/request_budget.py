"""Persist numeric API accounting independently of bot identity and trading data."""
import json


class RequestBudgetStore:
    def __init__(self, database, lock):
        self.db, self.lock = database, lock
        with self.lock, self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS request_budget (
                id INTEGER PRIMARY KEY CHECK (id=1), data TEXT NOT NULL
            )''')

    def load(self):
        with self.lock:
            row = self.db.execute('SELECT data FROM request_budget WHERE id=1').fetchone()
            return json.loads(row[0]) if row is not None else None

    def save(self, state):
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO request_budget VALUES (1, ?)',
                            (json.dumps(state, allow_nan=False),))
