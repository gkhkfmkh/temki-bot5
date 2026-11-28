import os
import tempfile
import unittest
from pathlib import Path

# Configure settings before importing db module.
os.environ.setdefault("APP_SECRET", "test-secret-that-is-long-enough-for-unit-tests-123456")
os.environ.setdefault("ADMIN_API_TOKEN", "test-admin-api-token-long-enough-123456")

from app import config  # noqa: E402
from app import db as dbmod  # noqa: E402


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        object.__setattr__(config.settings, "database_path", str(Path(self.tmp.name) / "test.sqlite3"))
        dbmod.init_db()

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_redeem(self):
        created = dbmod.create_lease(order_id="test-1", buyer="buyer", minutes=60)
        self.assertTrue(created["lease_id"].startswith("lease_"))
        redeemed = dbmod.redeem_code(created["access_code"])
        self.assertIsNotNone(redeemed)
        token, info = redeemed
        self.assertEqual(info["lease_id"], created["lease_id"])
        self.assertIsNotNone(dbmod.get_session(token))

    def test_revoke_blocks_session(self):
        created = dbmod.create_lease(order_id="test-2", buyer="buyer", minutes=60)
        token, _ = dbmod.redeem_code(created["access_code"])
        self.assertTrue(dbmod.revoke_lease(created["lease_id"]))
        self.assertIsNone(dbmod.get_session(token))

    def test_idempotent_order(self):
        first = dbmod.create_lease(order_id="test-3", buyer="buyer", minutes=60)
        second = dbmod.create_lease(order_id="test-3", buyer="buyer", minutes=60)
        self.assertEqual(first["lease_id"], second["lease_id"])
        self.assertEqual(first["access_code"], second["access_code"])


if __name__ == "__main__":
    unittest.main()
