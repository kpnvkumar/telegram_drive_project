from django.test import SimpleTestCase

from .db import _doc_to_row, _where


class ChannelLockMappingTests(SimpleTestCase):
    def test_channel_lock_fields_map_to_postgres_columns(self):
        params = []
        where = _where({
            "_id": 5,
            "phone_channel_lock": "lock-token",
            "phone_channel_lock_expires": {"$lt": 100},
        }, params)
        self.assertIn("id = %s", where)
        self.assertIn("channel_lock = %s", where)
        self.assertIn("channel_lock_expires_at < %s", where)
        row = _doc_to_row({"phone_channel_lock": "lock-token", "phone_channel_lock_expires": 100})
        self.assertEqual(row["channel_lock"], "lock-token")
        self.assertIsNotNone(row["channel_lock_expires_at"])
