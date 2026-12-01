"""Shared test setup: a throwaway database and no background worker."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402

TMP_DIR = tempfile.mkdtemp(prefix="orchestrator-test-")
db.DB_PATH = os.path.join(TMP_DIR, "bootstrap.db")

import attachments  # noqa: E402
import chat_store  # noqa: E402

attachments.ATTACHMENTS_DIR = os.path.join(TMP_DIR, "attachments")   # never the real folder


class IsolatedDbTestCase(unittest.TestCase):
    """Each test gets its own empty database file."""

    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".db", dir=TMP_DIR)
        os.close(handle)
        db.DB_PATH = self.db_path
        db.init_db()
        chat_store.init()

    def tearDown(self):
        os.remove(self.db_path)
