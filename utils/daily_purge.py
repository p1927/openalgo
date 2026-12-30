"""Run a log store's retention purge once a day, on the thread that writes it.

A process that stays up for weeks would never reach the startup purge again.
Each store has one writer thread, so no lock and no timer of its own.
"""

import time

DAY_SECONDS = 86400


class DailyPurge:
    def __init__(self, purge):
        self._purge = purge
        self.due_at = time.monotonic() + DAY_SECONDS

    def run_if_due(self):
        if time.monotonic() >= self.due_at:
            self.due_at = time.monotonic() + DAY_SECONDS
            self._purge()
