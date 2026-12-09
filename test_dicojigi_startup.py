"""Offline startup smoke test; does not open a web port or connect to Discord."""
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands
from bot import GUILD_ID, LOG_CHANNEL_ID, MyBot, VerifyView, VERIFY_CHANGE, ensure_verify_panel, bot as deployed_bot


class Startup(unittest.IsolatedAsyncioTestCase):
    async def test_existing_buttons_and_character_command_registered(self):
        with patch.dict(os.environ, {}, clear=True):
            bot = MyBot()
            try:
                with patch.object(app_commands.CommandTree, 'sync', new_callable=AsyncMock) as sync:
                    await bot.setup_hook()
                    sync.assert_awaited_once_with(guild=discord.Object(id=GUILD_ID))
                command = bot.tree.get_command('내캐릭터', guild=discord.Object(id=GUILD_ID))
                self.assertIsNotNone(command)
                ids = {c.custom_id for view in bot.persistent_views for c in view.children}
                self.assertIn('verify_btn', ids)
                panel = VerifyView()
                self.assertEqual([(b.custom_id, b.row) for b in panel.children], [('verify_btn', 0), (VERIFY_CHANGE, 0)])
                self.assertIn(VERIFY_CHANGE, ids)
                self.assertIn('persistent_streamer_auth_btn', ids)
                self.assertTrue({'wowguild:apply:v1', 'wowguild:details:v1',
                                 'wowguild:ticket:invite:v1', 'wowguild:ticket:extend:v1'}.issubset(ids))
            finally:
                await bot.close()


class PanelRefresh(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def message(uid, *ids):
        return NS(author=NS(id=uid), edit=AsyncMock(), components=[NS(children=[NS(custom_id=i) for i in ids])])

    @staticmethod
    def channel(*messages):
        async def history(*, limit):
            assert limit is None
            for message in messages:
                yield message
        return NS(history=history, send=AsyncMock())

    async def test_update_only_own_old_verify_panel_in_place(self):
        other, unrelated, old, current = (self.message(2, 'verify_btn'), self.message(1, 'streamer'),
                                          self.message(1, 'verify_btn'), self.message(1, 'verify_btn', VERIFY_CHANGE))
        channel = self.channel(other, unrelated, current, old)
        await ensure_verify_panel(channel, 1)
        old.edit.assert_awaited_once()
        self.assertEqual([c.custom_id for c in old.edit.await_args.kwargs['view'].children], ['verify_btn', VERIFY_CHANGE])
        for msg in (other, unrelated, current):
            msg.edit.assert_not_awaited()
        channel.send.assert_not_awaited()

    async def test_create_panel_if_only_unrelated_buttons_exist(self):
        channel = self.channel(self.message(1, 'streamer'))
        await ensure_verify_panel(channel, 1)
        channel.send.assert_awaited_once()
        self.assertTrue(channel.send.await_args.kwargs['silent'])

    async def test_button_and_guild_command_open_same_scoped_form(self):
        command = deployed_bot.tree.get_command('메인캐릭터변경', guild=discord.Object(id=GUILD_ID))
        self.assertIsNotNone(command)
        self.assertIsNone(deployed_bot.tree.get_command('메인캐릭터변경'))
        interaction = NS()
        with patch('main_character.open_change', new_callable=AsyncMock) as opened:
            await VerifyView().children[1].callback(interaction)
            opened.assert_awaited_once_with(interaction, GUILD_ID, LOG_CHANNEL_ID)
            opened.reset_mock()
            await command.callback(interaction)
            opened.assert_awaited_once_with(interaction, GUILD_ID, LOG_CHANNEL_ID)
