"""Integration checks for keyword gating and the real watcher notification path."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import config
import discord
import httpx
from cogs.hoyolab_watcher import HoyolabWatcher
from utils.api import HoyolabPost
from utils.db import Database
from utils.raffle_dates import RaffleDates
from utils.reminders import ReminderWorker
from backfill_raffle_reminders import backfill


def post(id='new', title='Giveaway', snippet='Comment to enter. Winners announced September 25.'):
    return HoyolabPost(id, 2, title, snippet, f'https://www.hoyolab.com/article/{id}',
                       'Official', True, datetime.now(timezone.utc), None, None, 1)


class WatcherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.watcher = HoyolabWatcher(Mock())
        self.watcher.db = Database(Path(self.tmp.name) / 'db.sqlite')
        await self.watcher.db.init()
        await self.watcher.db.mark_seen(post('seed'), False)
        self.watcher.client.get_post_full = AsyncMock(side_effect=lambda p: p)
        self.watcher._notify = AsyncMock(return_value=True)
        self.watcher.analyzer.analyze = AsyncMock()
        self.watcher.reminders = ReminderWorker(self.watcher.db, self.watcher.analyzer, self.watcher._send_reminder)

    async def asyncTearDown(self):
        await self.watcher.cog_unload()
        self.tmp.cleanup()

    async def test_keyword_first_then_queue_only_matched_post(self):
        self.watcher._fetch_all_posts = AsyncMock(return_value=(
            [post(), post('other', 'Version update', 'Update details')], []))
        await self.watcher.run_scan(notify=True)
        await self.watcher.run_scan(notify=True)
        self.watcher._notify.assert_awaited_once()
        self.watcher.analyzer.analyze.assert_not_awaited()
        rows = await self.watcher.db.reminder_query('SELECT * FROM raffle_reminders')
        self.assertEqual([r['post_id'] for r in rows], ['new'])
        self.assertEqual(rows[0]['status'], 'analysis_pending')

    async def test_failed_original_alert_stays_retryable(self):
        self.watcher._fetch_all_posts = AsyncMock(return_value=([post()], []))
        self.watcher._notify.return_value = False
        await self.watcher.run_scan(notify=True)
        self.assertFalse(await self.watcher.db.is_seen('new'))
        self.assertFalse(await self.watcher.db.reminder_exists('new'))

    async def test_dry_scan_does_not_queue(self):
        self.watcher._fetch_all_posts = AsyncMock(return_value=([post()], []))
        await self.watcher.run_scan(notify=False)
        self.assertFalse(await self.watcher.db.reminder_exists('new'))
        self.watcher._notify.assert_not_awaited()

    async def test_disabled_reminders_keep_original_alerts(self):
        self.watcher._fetch_all_posts = AsyncMock(return_value=([post()], []))
        with patch.object(config, 'REMINDERS_ENABLED', False):
            await self.watcher.run_scan(notify=True)
        self.watcher._notify.assert_awaited_once()
        self.assertTrue(await self.watcher.db.is_seen('new'))
        self.assertFalse(await self.watcher.db.reminder_exists('new'))

    async def test_disabled_workers_preserve_pending_work_and_resume(self):
        now = datetime.now(timezone.utc)
        await self.watcher.db.enqueue_raffle(post())
        self.watcher.analyzer.analyze.return_value = RaffleDates(None, now, 'Date')
        self.watcher.reminders.sender = AsyncMock(return_value=True)
        with patch.object(config, 'REMINDERS_ENABLED', False):
            self.assertIsNone(await self.watcher.reminders.analyze_one(now))
            self.watcher.analyzer.analyze.assert_not_awaited()
        with patch.object(config, 'REMINDERS_ENABLED', True):
            await self.watcher.reminders.analyze_one(now)
        before = await self.watcher.db.reminder_query('SELECT * FROM raffle_reminders')
        with patch.object(config, 'REMINDERS_ENABLED', False):
            self.assertIsNone(await self.watcher.reminders.send_one(now))
        self.watcher.reminders.sender.assert_not_awaited()
        self.assertEqual(before, await self.watcher.db.reminder_query('SELECT * FROM raffle_reminders'))
        with patch.object(config, 'REMINDERS_ENABLED', True):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'sent')

    async def test_disabled_backfill_does_not_fetch_or_analyze(self):
        await self.watcher.db.mark_seen(post(), True)
        with patch.object(config, 'REMINDERS_ENABLED', False):
            result = await backfill(self.watcher.db, self.watcher.client, self.watcher.reminders)
        self.assertEqual(dict(result), {})
        self.watcher.client.get_post_full.assert_not_awaited()
        self.watcher.analyzer.analyze.assert_not_awaited()

    async def test_disabled_startup_keeps_workers_available_for_discord_toggle(self):
        self.watcher._watch_loop = AsyncMock()
        self.watcher._reminder_loop = AsyncMock()
        with patch.object(config, 'REMINDERS_ENABLED', False):
            await self.watcher.cog_load()
            await self.watcher._task
            await asyncio.gather(*self.watcher._reminder_tasks)
        self.watcher._watch_loop.assert_awaited_once()
        self.assertEqual(self.watcher._reminder_loop.await_count, 2)
        self.watcher.analyzer.analyze.assert_not_awaited()

    async def test_discord_toggle_persists_and_overrides_environment(self):
        interaction = Mock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch.object(config, 'REMINDERS_ENABLED', False):
            await self.watcher.toggle_reminders.callback(self.watcher, interaction, True)
            restarted_db = Database(self.watcher.db.path)
            self.assertTrue(await restarted_db.reminders_enabled(False))
        await self.watcher.toggle_reminders.callback(self.watcher, interaction, False)
        self.assertFalse(await restarted_db.reminders_enabled(True))
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])

    async def test_discord_toggle_requires_manage_server(self):
        interaction = Mock()
        interaction.permissions = discord.Permissions.none()
        with self.assertRaises(discord.app_commands.MissingPermissions):
            await self.watcher.toggle_reminders.checks[0](interaction)
        self.assertIsNone(await self.watcher.db.get_setting('reminders_enabled'))

    async def test_saved_disable_blocks_backfill_and_workers(self):
        await self.watcher.db.set_setting('reminders_enabled', 'false')
        await self.watcher.db.mark_seen(post(), True)
        with patch.object(config, 'REMINDERS_ENABLED', True):
            await backfill(self.watcher.db, self.watcher.client, self.watcher.reminders)
            self.assertIsNone(await self.watcher.reminders.analyze_one())
            self.assertIsNone(await self.watcher.reminders.send_one())
        self.watcher.client.get_post_full.assert_not_awaited()
        self.watcher.analyzer.analyze.assert_not_awaited()

    async def test_status_shows_saved_override(self):
        await self.watcher.db.set_setting('reminders_enabled', 'false')
        interaction = Mock()
        interaction.response.send_message = AsyncMock()
        with patch.object(config, 'REMINDERS_ENABLED', True):
            await self.watcher.status.callback(self.watcher, interaction)
        embed = interaction.response.send_message.await_args.kwargs['embed']
        fields = {field.name: field.value for field in embed.fields}
        self.assertEqual(fields['Result reminders'], 'Disabled')

    def test_boolean_toggle_configuration(self):
        for value in ('false', '0', 'no', 'off', ' FALSE '):
            with self.subTest(value=value), patch.dict(os.environ, REMINDERS_ENABLED=value):
                self.assertFalse(config._bool_env('REMINDERS_ENABLED', True))
        for value in ('true', '1', 'yes', 'on', ''):
            with self.subTest(value=value), patch.dict(os.environ, REMINDERS_ENABLED=value):
                self.assertTrue(config._bool_env('REMINDERS_ENABLED', True))
        with patch.dict(os.environ, REMINDERS_ENABLED='typo'), self.assertRaises(ValueError):
            config._bool_env('REMINDERS_ENABLED', True)

    async def test_failed_channel_retries_without_resending_successful_webhook(self):
        now = datetime.now(timezone.utc)
        self.watcher.analyzer.analyze.return_value = RaffleDates(None, now, 'Date')
        await self.watcher.db.enqueue_raffle(post())
        await self.watcher.reminders.analyze_one(now)
        self.watcher.get_alert_channel_id = AsyncMock(return_value=123)
        self.watcher._send_channel = AsyncMock(side_effect=[False, True])
        self.watcher._send_webhook = AsyncMock(return_value=True)
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'failed')
            self.watcher.get_alert_channel_id.return_value = 456
            self.assertEqual(await self.watcher.reminders.send_one(now + timedelta(minutes=6)), 'sent')
        self.assertEqual(self.watcher._send_channel.await_args.kwargs['channel_id'], 123)
        self.watcher._send_webhook.assert_awaited_once()

    async def prepare_delivery(self):
        now = datetime.now(timezone.utc)
        self.watcher.analyzer.analyze.return_value = RaffleDates(None, now, 'Date')
        await self.watcher.db.enqueue_raffle(post())
        await self.watcher.reminders.analyze_one(now)
        self.watcher.get_alert_channel_id = AsyncMock(return_value=123)
        self.watcher._send_channel = AsyncMock(return_value=True)
        self.watcher._send_webhook = AsyncMock(return_value=True)
        return now

    async def test_reminder_sends_to_both_destinations_once(self):
        now = await self.prepare_delivery()
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'sent')
            self.assertIsNone(await self.watcher.reminders.send_one(now + timedelta(minutes=6)))
        self.watcher._send_channel.assert_awaited_once()
        self.watcher._send_webhook.assert_awaited_once()
        deliveries = await self.watcher.db.reminder_query('SELECT * FROM raffle_reminder_deliveries')
        self.assertEqual(len(deliveries), 2)
        self.assertTrue(all(row['sent_at'] is not None for row in deliveries))
        self.assertNotIn('/test', str(deliveries))

    async def test_webhook_retry_after_restart_does_not_repeat_channel(self):
        now = await self.prepare_delivery()
        self.watcher._send_webhook.side_effect = [False, True]
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'failed')
            self.watcher.db = Database(self.watcher.db.path)
            await self.watcher.db.init()
            restarted = ReminderWorker(self.watcher.db, self.watcher.analyzer, self.watcher._send_reminder)
            self.assertEqual(await restarted.send_one(now + timedelta(minutes=6)), 'sent')
        self.watcher._send_channel.assert_awaited_once()
        self.assertEqual(self.watcher._send_webhook.await_count, 2)

    async def test_webhook_only_reminder(self):
        now = await self.prepare_delivery()
        self.watcher.get_alert_channel_id.return_value = None
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'sent')
        self.watcher._send_channel.assert_not_awaited()
        self.watcher._send_webhook.assert_awaited_once()

    async def test_channel_only_reminder(self):
        now = await self.prepare_delivery()
        with patch.object(config, 'DISCORD_WEBHOOK_URL', None):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'sent')
        self.watcher._send_channel.assert_awaited_once()
        self.watcher._send_webhook.assert_not_awaited()

    async def test_changed_webhook_does_not_redirect_pending_delivery(self):
        now = await self.prepare_delivery()
        self.watcher._send_webhook.return_value = False
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            await self.watcher.reminders.send_one(now)
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/2/other'):
            self.assertEqual(await self.watcher.reminders.send_one(now + timedelta(minutes=6)), 'failed')
        self.watcher._send_webhook.assert_awaited_once()
        self.watcher._send_channel.assert_awaited_once()

    async def test_channel_exception_does_not_block_webhook(self):
        now = await self.prepare_delivery()
        self.watcher._send_channel.side_effect = RuntimeError('Unavailable')
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'):
            self.assertEqual(await self.watcher.reminders.send_one(now), 'failed')
        self.watcher._send_webhook.assert_awaited_once()

    async def test_webhook_requests_confirmation_and_preserves_thread_parameter(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={'id': '42'})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test?thread_id=7'), \
             patch('cogs.hoyolab_watcher.httpx.AsyncClient', return_value=client):
            self.assertTrue(await self.watcher._send_webhook(discord.Embed(title='Test')))
        self.assertEqual(requests[0].url.params['wait'], 'true')
        self.assertEqual(requests[0].url.params['thread_id'], '7')

    async def test_webhook_without_confirmation_is_not_success(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
        with patch.object(config, 'DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/1/test'), \
             patch('cogs.hoyolab_watcher.httpx.AsyncClient', return_value=client):
            self.assertFalse(await self.watcher._send_webhook(discord.Embed(title='Test')))

    async def test_database_failure_before_claim_cannot_send(self):
        self.watcher.db.claim_reminder = AsyncMock(side_effect=sqlite3.OperationalError('locked'))
        self.watcher.reminders.sender = AsyncMock()
        with self.assertRaises(sqlite3.OperationalError):
            await self.watcher.reminders.send_one()
        self.watcher.reminders.sender.assert_not_awaited()

    async def test_database_failure_after_send_keeps_claim_until_expiry(self):
        now = datetime.now(timezone.utc)
        self.watcher.analyzer.analyze.return_value = RaffleDates(None, now, 'Date')
        await self.watcher.db.enqueue_raffle(post())
        await self.watcher.reminders.analyze_one(now)
        self.watcher.reminders.sender = AsyncMock(return_value=True)
        with patch.object(self.watcher.db, 'finish_reminder', AsyncMock(side_effect=sqlite3.OperationalError('locked'))):
            with self.assertRaises(sqlite3.OperationalError):
                await self.watcher.reminders.send_one(now)
        self.assertIsNone(await self.watcher.reminders.send_one(now))
        # A send accepted before failed persistence is an explicitly documented
        # at-least-once window, rather than falsely claiming exact-once delivery.
        row = (await self.watcher.db.reminder_query('SELECT * FROM raffle_reminders'))[0]
        self.assertEqual(row['status'], 'pending')
        self.assertGreater(row['lease_until'], now.timestamp())

    async def test_backfill_limit_still_analyzes_queued_work(self):
        for id in ('1', '2'):
            await self.watcher.db.mark_seen(post(id), True)
        self.watcher.client.get_post_full = AsyncMock(side_effect=lambda p, **kw: post(p.post_id))
        self.watcher.analyzer.analyze.return_value = RaffleDates(None, None, 'No date')
        result = await backfill(self.watcher.db, self.watcher.client, self.watcher.reminders, limit=1)
        self.assertEqual(result['created'], 1)
        self.assertEqual(result['no_date'], 1)
        self.watcher.client.get_post_full.assert_awaited_once()
