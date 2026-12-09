import unittest
from unittest.mock import MagicMock, patch

import db


class TestPollingLock(unittest.TestCase):
    def test_acquires_postgres_session_lock(self):
        connection = MagicMock()
        cursor = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor

        with patch.object(db.config, "DATABASE_URL", "postgresql://test"), patch(
            "psycopg2.connect", return_value=connection
        ) as connect:
            result = db.acquire_polling_lock()

        self.assertIs(result, connection)
        self.assertTrue(connection.autocommit)
        connect.assert_called_once()
        cursor.execute.assert_called_once_with(
            "SELECT pg_advisory_lock(%s)", (db._polling_lock_id,)
        )

    def test_closes_connection_when_lock_acquisition_fails(self):
        connection = MagicMock()
        connection.cursor.side_effect = RuntimeError("lock failed")

        with patch.object(db.config, "DATABASE_URL", "postgresql://test"), patch(
            "psycopg2.connect", return_value=connection
        ), self.assertRaises(RuntimeError):
            db.acquire_polling_lock()

        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
