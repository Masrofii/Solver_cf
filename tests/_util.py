"""Shared test fixtures: isolated DB paths, no network."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TempDB:
    """Point db_dump at a throwaway sqlite file for the duration of a test."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="ulp-test-")
        self.path = os.path.join(self.dir, "combo.sqlite")
        import db_dump

        db_dump.reset()
        db_dump.DB_PATH = self.path
        db_dump.init_db(self.path)
        return self.path

    def __exit__(self, *exc):
        import db_dump
        import shutil

        db_dump.reset()
        shutil.rmtree(self.dir, ignore_errors=True)
        return False
