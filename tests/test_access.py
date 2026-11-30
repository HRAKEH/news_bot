"""Offline security regression checks: no real mail or Telegram calls."""
import os
import tempfile
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import requests

with patch.dict(os.environ, {"BOT_TOKEN": "offline-token", "WEBHOOK_SECRET": "offline-webhook",
                             "INGEST_SECRET": "offline-ingest", "ALLOWED_IDS": "101,102"}):
    import bot


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stack = patch.multiple(bot, DB_PATH=Path(self.temp.name) / "test.sqlite",
                                    ALLOWED_IDS={101, 102})
        self.stack.start()
        self.addCleanup(self.stack.stop)
        bot.init_db()
        self.assertTrue(bot.register_user(101, 101))
        self.assertTrue(bot.register_user(102, 102))
        self.client = bot.app.test_client()
        self.sender = patch.object(bot, "send_long")
        self.send = self.sender.start()
        self.addCleanup(self.sender.stop)

    def ingest(self, source="one", test=False):
        return self.client.post("/ingest", headers={"X-Ingest-Secret": bot.INGEST_SECRET},
                                json={"source_id": source, "subject": "НОВОСТИ",
                                      "body": "Synthetic message", "test": test})

    def recipients(self):
        return [c.args[0] for c in self.send.call_args_list]

    def test_revoked_subscriber_not_in_new_or_test_delivery(self):
        bot.ALLOWED_IDS.remove(102)
        self.assertEqual(self.ingest().status_code, 200)
        self.assertEqual(self.recipients(), [101])
        self.send.reset_mock()
        self.assertEqual(self.ingest(test=True).status_code, 200)
        self.assertEqual(self.recipients(), [101])

    def test_revoked_subscriber_not_in_pending_retry(self):
        self.send.side_effect = RuntimeError("synthetic failure")
        self.assertEqual(self.ingest().status_code, 503)
        self.send.side_effect = None
        self.send.reset_mock()
        bot.ALLOWED_IDS.remove(102)
        self.assertEqual(self.ingest().status_code, 200)
        self.assertEqual(self.recipients(), [101])
        with closing(bot.db()) as con:
            statuses = dict(con.execute("SELECT chat_id,status FROM deliveries").fetchall())
        self.assertEqual(statuses, {101: "delivered", 102: "skipped"})
        self.send.reset_mock()
        self.assertEqual(self.ingest().status_code, 200)
        self.send.assert_not_called()

    def test_overlapping_ingest_does_not_duplicate_delivery(self):
        entered, release = Event(), Event()

        def send_once(*args, **kwargs):
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test timeout")

        self.send.side_effect = send_once
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.ingest)
            try:
                self.assertTrue(entered.wait(timeout=5))
                other = bot.app.test_client().post(
                    "/ingest", headers={"X-Ingest-Secret": bot.INGEST_SECRET},
                    json={"source_id": "one", "subject": "НОВОСТИ", "body": "Synthetic"})
                self.assertEqual(other.status_code, 503)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=5).status_code, 200)
        self.assertCountEqual(self.recipients(), [101, 102])
        self.send.reset_mock()
        self.assertEqual(self.ingest().status_code, 200)
        self.send.assert_not_called()

    def test_pending_delivery_respects_disabled_notifications_and_topics(self):
        self.send.side_effect = RuntimeError("synthetic failure")
        self.assertEqual(self.ingest().status_code, 503)
        self.send.reset_mock()
        self.send.side_effect = None
        with closing(bot.db()) as con:
            con.execute("UPDATE subscribers SET enabled=0 WHERE chat_id=101")
            con.execute("UPDATE subscribers SET news=0 WHERE chat_id=102")
            con.commit()
        self.assertEqual(self.ingest().status_code, 200)
        self.send.assert_not_called()
        with closing(bot.db()) as con:
            statuses = dict(con.execute("SELECT chat_id,status FROM deliveries").fetchall())
        self.assertEqual(statuses, {101: "skipped", 102: "skipped"})

    def webhook(self, data):
        return self.client.post("/webhook", headers={
            "X-Telegram-Bot-Api-Secret-Token": bot.WEBHOOK_SECRET}, json=data)

    def test_webhook_failure_can_retry_and_success_deduplicates(self):
        with patch.object(bot, "process_update", side_effect=[RuntimeError("offline"), None]) as process:
            update = {"update_id": 17}
            self.assertEqual(self.webhook(update).status_code, 500)
            self.assertEqual(self.webhook(update).status_code, 200)
            self.assertTrue(self.webhook(update).get_json()["duplicate"])
            self.assertEqual(process.call_count, 2)

    def test_retry_after_toggle_does_not_reverse_setting(self):
        update = {"update_id": 18, "callback_query": {
            "id": "synthetic", "data": "notify", "from": {"id": 101},
            "message": {"chat": {"id": 101, "type": "private"}}}}
        def enabled():
            with closing(bot.db()) as con:
                return con.execute("SELECT enabled FROM subscribers WHERE chat_id=101").fetchone()[0]
        with patch.object(bot, "api", side_effect=RuntimeError("expired callback")), \
             patch.object(bot, "clear_ui"), \
             patch.object(bot, "answer_panel", side_effect=[RuntimeError("send failed"), None]) as answer:
            self.assertEqual(self.webhook(update).status_code, 500)
            self.assertEqual(enabled(), 0)
            self.assertEqual(self.webhook(update).status_code, 200)
            self.assertEqual(enabled(), 0)
            self.assertTrue(self.webhook(update).get_json()["duplicate"])
            self.assertEqual(answer.call_count, 2)
        with closing(bot.db()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM update_effects").fetchone()[0], 0)

    def test_invalid_chat_user_pair_is_not_delivered(self):
        with closing(bot.db()) as con:
            con.execute("UPDATE subscribers SET user_id=101 WHERE chat_id=102")
            con.commit()
        self.assertEqual(self.ingest().status_code, 200)
        self.assertEqual(self.recipients(), [101])

    def test_invalid_ingest_secret_rejected(self):
        result = self.client.post("/ingest", json={"source_id": "one", "subject": "НОВОСТИ"})
        self.assertEqual(result.status_code, 403)
        self.send.assert_not_called()

    def test_network_exception_does_not_expose_token_in_traceback(self):
        with patch.object(bot.requests, "post", side_effect=requests.RequestException(
                "https://api.telegram.org/bot" + bot.BOT_TOKEN + "/sendMessage")):
            try:
                bot.api("sendMessage")
            except RuntimeError:
                self.assertNotIn(bot.BOT_TOKEN, traceback.format_exc())
            else:
                self.fail("Expected RuntimeError")


if __name__ == "__main__":
    unittest.main()
