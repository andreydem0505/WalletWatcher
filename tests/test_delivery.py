"""Additional delivery error paths and persistence guarantees."""
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import patch

from telebot import apihelper

from support import ApplicationFixture, WALLET


class DeliveryBehaviorTests(ApplicationFixture):
    def error(self, code, description='test error'):
        return apihelper.ApiTelegramException('test', None,
            dict(error_code=code, description=description, parameters={}))

    def test_bad_request_retries_after_one_hour(self):
        self.sender.send_message.side_effect = self.error(400)
        self.queue.enqueue(1, 'alert')
        with self.assertLogs('walletwatcher.storage.delivery', level='WARNING'):
            self.assertTrue(self.queue.deliver_once())
        self.assertEqual(self.jobs()[0]['due'], self.clock() + 3600)

    def test_invalid_token_defers_all_recipients_for_five_minutes(self):
        self.sender.send_message.side_effect = self.error(401)
        self.queue.enqueue(1, 'alert')
        with self.assertLogs('walletwatcher.storage.delivery', level='ERROR'):
            self.assertTrue(self.queue.deliver_once())
        self.assertEqual(self.jobs()[0]['due'], self.clock() + 300)
        self.queue.enqueue(2, 'another chat')
        self.assertFalse(self.queue.deliver_once())

    def test_network_backoff_is_capped_and_preserved_when_text_changes(self):
        self.sender.send_message.side_effect = ConnectionError('offline')
        self.queue.enqueue(1, 'alert', key='persistent')
        for attempt in range(1, 11):
            with self.assertLogs('walletwatcher.storage.delivery', level='WARNING'):
                self.assertTrue(self.queue.deliver_once())
            job = self.queue.db.execute('SELECT * FROM outbox').fetchone()
            delay = min(300, 2 ** attempt)
            self.assertEqual(job['due'], self.clock() + delay)
            self.queue.enqueue(1, f'updated {attempt}', key='persistent')
            self.assertFalse(self.queue.deliver_once())
            self.clock.advance(max(delay, self.config.chat_interval))
        self.sender.send_message.side_effect = None
        self.assertTrue(self.queue.deliver_once())
        self.assertEqual(self.queue.pending_count(), 0)

    def test_deleted_wallet_during_send_does_not_leave_receipt(self):
        key = f'wallet:{WALLET}:1'
        self.queue.enqueue(1, 'alert', key=key, generation='one')
        def remove(**kwargs):
            self.queue.forget_wallet(WALLET)
            return SimpleNamespace(message_id=7)
        self.sender.send_message.side_effect = remove
        self.assertTrue(self.queue.deliver_once())
        self.assertEqual(self.queue.pending_count(), 0)
        self.assertEqual(self.queue.db.execute('SELECT count(*) FROM receipts').fetchone()[0], 0)

    def test_pruning_removed_chats_drops_pending_command_replies(self):
        self.queue.enqueue(99, 'old reply')
        self.queue.enqueue(1, 'allowed reply')
        self.queue.prune([], [1], [1, 2])
        self.assertEqual([job['chat'] for job in self.jobs()], [1])

    def test_empty_messages_do_not_consume_outbox_capacity(self):
        self.queue.enqueue(1, '')
        self.assertEqual(self.queue.pending_count(), 0)
        self.assertFalse(self.queue.deliver_once())
        self.sender.send_message.assert_not_called()

    def test_access_revocation_removes_pending_personal_and_trade_messages(self):
        self.queue.enqueue(2, 'private portfolio')
        self.queue.enqueue(2, 'private trade notice', key='autoclose:rule')
        self.queue.enqueue(1, 'allowed reply')
        self.app.config = replace(self.config, chat_ids=(1,))
        self.assertEqual([job['chat'] for job in self.jobs()], [1])
        self.deliver_pending()
        self.assertEqual(self.sender.send_message.call_args.kwargs['chat_id'], 1)
        self.assertEqual(self.sender.send_message.call_count, 1)

    def test_late_enqueue_to_revoked_chat_is_discarded_at_delivery(self):
        self.app.config = replace(self.config, chat_ids=(1,))
        self.queue.enqueue(2, 'late portfolio result')
        self.assertTrue(self.queue.deliver_once())
        self.sender.send_message.assert_not_called()
        self.assertEqual(self.queue.pending_count(), 0)

    def test_access_is_rechecked_after_job_selection(self):
        self.queue.enqueue(2, 'private portfolio')
        update = self.queue._set_metadata

        def revoke(key, value):
            update(key, value)
            # Simulate a concurrent change after selection, before transport.
            self.app.settings.config = replace(self.config, chat_ids=(1,))

        with patch.object(self.queue, '_set_metadata', side_effect=revoke):
            self.assertTrue(self.queue.deliver_once())
        self.sender.send_message.assert_not_called()
        self.assertEqual(self.queue.pending_count(), 0)

    def test_revocation_prevents_editing_an_existing_private_notice(self):
        self.queue.enqueue(2, 'first', key='autoclose:rule')
        self.queue.deliver_once()
        self.clock.advance(20)
        self.queue.enqueue(2, 'updated', key='autoclose:rule')
        self.app.config = replace(self.config, chat_ids=(1,))
        self.queue.deliver_once()
        self.sender.edit_message_text.assert_not_called()

    def test_test_admin_receives_broadcasts_but_not_revoked_personal_replies(self):
        self.app.config = replace(self.config, mode='TEST', admin_id=99)
        self.app.broadcast('public bot status')
        self.queue.enqueue(99, 'private portfolio')
        self.queue.enqueue(99, 'private trade notice', key='autoclose:rule')
        self.deliver_pending()
        self.assertEqual(self.sender.send_message.call_count, 1)
        self.assertEqual(self.sender.send_message.call_args.kwargs['chat_id'], 99)
        self.assertEqual(self.queue.db.execute('SELECT count(*) FROM receipts').fetchone()[0], 0)

    def test_mode_change_discards_old_wallet_alerts_but_keeps_command_replies(self):
        self.queue.enqueue(2, 'old alert', key=f'wallet:{WALLET}:2')
        self.queue.enqueue(2, 'requested portfolio')
        self.app.config = replace(self.config, mode='TEST', admin_id=1)
        self.deliver_pending()
        self.assertEqual(self.sender.send_message.call_count, 1)
        self.assertEqual(self.sender.send_message.call_args.kwargs['text'], 'requested portfolio')

    def test_failed_queue_cleanup_still_updates_access_and_wakes_scheduler(self):
        self.app.exchange_changed.clear()
        with patch.object(self.queue, 'prune', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                self.app.config = replace(self.config, chat_ids=(1,))
        self.assertTrue(self.app.exchange_changed.is_set())
        self.queue.enqueue(2, 'late private result')
        self.queue.deliver_once()
        self.sender.send_message.assert_not_called()
