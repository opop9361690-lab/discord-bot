"""Offline tests: no Discord login, Blizzard token issuance or live requests."""
import asyncio
import os
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import unquote

import discord
from discord.ext import commands
import forever_character as f
import guild_applications as g
from test_guild_applications import history, msg, record


class Api(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = f.ForeverAPI()
        env = patch.dict(os.environ, {'BLIZZARD_CLIENT_ID': 'dummy', 'BLIZZARD_CLIENT_SECRET': 'dummy'})
        env.start()
        self.addCleanup(env.stop)
        patcher = patch.object(f.aiohttp, 'ClientSession')
        self.session = patcher.start()
        self.addCleanup(patcher.stop)
        self.http = MagicMock()
        self.session.return_value.__aenter__.return_value = self.http
        self.http.post.return_value = self.reply(200, {'access_token': 'dummy-token', 'expires_in': 3600})

    @staticmethod
    def reply(status, data):
        ctx = MagicMock()
        ctx.__aenter__.return_value = N(status=status, json=AsyncMock(return_value=data))
        return ctx

    def test_slug_order_normalization_and_unsafe_input(self):
        self.assertEqual(f.slug('  Asha  Brightvale '), 'asha-brightvale')
        self.assertEqual(unquote(f.slug('아샤 브라이트베일')), '아샤-브라이트베일')
        self.assertEqual(f.slug('Pröudmoore-WRYNN'), 'pr%C3%B6udmoore-wrynn')
        for raw in ('테스트', '../pro file', '<@1> hi', 'one two three', 'a %20', 'work` around', '-', ''):
            with self.subTest(raw=raw), self.assertRaises(f.LookupProblem):
                f.slug(raw)

    async def test_client_credentials_and_cached_token_kr_paths(self):
        self.http.get.side_effect = [self.reply(200, {'name': '아샤'}), self.reply(200, {'equipped_items': []})]
        await self.api.lookup('아샤 달빛')
        await self.api.lookup('아샤 달빛', equipment=True)
        self.http.post.assert_called_once()
        self.assertEqual(self.http.post.call_args.args, ('https://oauth.battle.net/token',))
        self.assertEqual(self.http.post.call_args.kwargs['data'], {'grant_type': 'client_credentials'})
        self.assertEqual(self.http.post.call_args.kwargs['auth'].login, 'dummy')
        base = 'https://kr.api.blizzard.com/profile/wow/character/%EC%95%84%EC%83%A4-%EB%8B%AC%EB%B9%9B'
        for call, suffix in zip(self.http.get.call_args_list, ('', '/equipment')):
            self.assertEqual(call.args[0], base + suffix)
            self.assertEqual(call.kwargs['params'], {'namespace': 'profile-forever-kr', 'locale': 'ko_KR'})
            self.assertEqual(call.kwargs['headers']['Authorization'], 'Bearer dummy-token')
            self.assertFalse(call.kwargs['allow_redirects'])
        self.assertLess(self.session.call_args.kwargs['timeout'].total, 15)

    async def test_401_refresh_and_rate_limit(self):
        self.http.get.side_effect = [self.reply(401, {}), self.reply(429, {})]
        with self.assertRaisesRegex(f.LookupProblem, '요청이 많습니다'):
            await self.api.lookup('Test Mage')
        self.assertEqual(self.http.post.call_count, 2)

    async def test_statistics_uses_existing_auth_and_no_equipment_fallback(self):
        self.http.get.return_value = self.reply(200, {'health': 2301, 'strength': {'effective': 49}})
        self.assertEqual((await self.api.lookup('Test Mage', statistics=True))['health'], 2301)
        args, kwargs = self.http.get.call_args
        self.assertEqual(args[0], f.API + 'test-mage/statistics')
        self.assertEqual(kwargs['params'], f.PARAMS)
        self.http.get.return_value = self.reply(404, {})
        with self.assertRaisesRegex(f.LookupProblem, '능력치'):
            await self.api.lookup('Test Mage', statistics=True)

    async def test_missing_env_no_http(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(f.LookupProblem, '설정되지'):
            await self.api.lookup('Test Mage')
        self.http.post.assert_not_called()
        self.http.get.assert_not_called()

    async def test_error_paths(self):
        for status, body, expected in [(404, {}, '찾지'), (200, [], '응답'), (503, {}, '정보를 받지')]:
            self.http.get.return_value = self.reply(status, body)
            with self.subTest(status=status), self.assertRaisesRegex(f.LookupProblem, expected):
                await self.api.lookup('Test Mage')
        self.http.get.side_effect = asyncio.TimeoutError
        with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤'):
            await self.api.lookup('Test Mage')


class PrivateFlows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.logs = N(permissions_for=lambda _: N(view_channel=True, read_message_history=True),
                      history=history(record(2, '다른 사람'), record(1, '가짜 기록', bot_id=999),
                                      record(1, '아샤 달빛'), record(1, '옛 기록')))
        guild = N(get_channel=lambda _: self.logs, me=N())
        self.it = N(guild_id=99, guild=guild, channel_id=g.CHANNEL_ID, user=N(id=1, roles=[]),
                    response=AsyncMock(), edit_original_response=AsyncMock(), message=msg(g.DETAILS, 1))
        self.feature = g.GuildApplications(N(user=N(id=1)), 99, 45, 22)
        self.feature.api.lookup = AsyncMock(return_value={'name': '아샤', 'race': {'name': '인간'}, 'faction': {'type': 'ALLIANCE'}})

    async def test_guild_install_no_user_argument(self):
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        g.install(bot, 99, 45, 22)
        guild = discord.Object(id=99)
        bot.tree.copy_global_to(guild=guild)
        cmd = bot.tree.get_command('내캐릭터', guild=guild)
        self.assertTrue(cmd.guild_only)
        self.assertEqual(cmd.parameters, [])
        named = bot.tree.get_command('캐릭터', guild=guild)
        self.assertTrue(named.guild_only)
        self.assertEqual([(p.name, p.required) for p in named.parameters], [('닉네임', True)])
        await bot.close()

    async def test_personal_private_lookup_and_owner_only_button(self):
        await self.feature.mine(self.it)
        self.feature.api.lookup.assert_awaited_once_with('아샤 달빛')
        self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        answer = self.it.edit_original_response.await_args.kwargs
        self.assertNotIn('다른 사람', str(answer['embed'].to_dict()))
        self.assertIn('진영이 다릅니다', str(answer['embed'].to_dict()))
        self.assertEqual(answer['allowed_mentions'].to_dict(), {'parse': []})
        view = answer['view']
        intruder = N(user=N(id=2), response=AsyncMock())
        self.assertFalse(await view.interaction_check(intruder))
        self.assertTrue(intruder.response.send_message.await_args.kwargs['ephemeral'])
        self.assertTrue(await view.interaction_check(self.it))
        self.feature.api.lookup.return_value = {'equipped_items': [{'slot': {'name': '머리'}, 'name': '모자', 'level': {'value': 47}}]}
        self.it.response.defer.reset_mock()
        await view.children[0].callback(self.it)
        self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(self.it.edit_original_response.await_args.kwargs['embed'].fields[0].value, '머리　**모자** · 레벨 47')
        self.feature.api.lookup.assert_awaited_with('아샤 달빛', equipment=True)


    async def prepare_share(self):
        self.it.channel = N(send=AsyncMock())
        self.it.permissions = N(view_channel=True, send_messages=True, send_messages_in_threads=False)
        self.feature.api.lookup.return_value = {'name': 'API캐릭터', 'character_class': {'name':'마법사'}, 'level': 60,
                                                'faction': {'type':'HORDE'}, 'guild':{'name':'비밀길드'},
                                                'equipped_items':[{'name':'비밀장비'}], 'private':'비공개정보'}
        await self.feature.mine(self.it)
        return self.it.edit_original_response.await_args.kwargs['view']

    async def test_named_lookup_only_reads_public_data_and_has_no_share(self):
        self.feature.signup = AsyncMock(side_effect=AssertionError('must not read signup'))
        self.it.channel = N(send=AsyncMock())
        name = '다른 사람'
        self.feature.api.lookup.return_value = {'name':'다른', 'surname':'사람', 'level':10,
                                                'private':'비밀값', 'character_class':{'name':'사제'}}
        await self.feature.by_name(self.it, name)
        self.feature.api.lookup.assert_awaited_once_with(name)
        self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        msg = self.it.edit_original_response.await_args.kwargs
        self.assertIn(name, str(msg['embed'].to_dict()))
        self.assertNotIn('비밀값', str(msg['embed'].to_dict()))
        self.assertNotIn('등업', str(msg['embed'].to_dict()))
        self.assertEqual(msg['allowed_mentions'].to_dict(), {'parse':[]})
        view = msg['view']
        self.assertEqual({b.label for b in view.children}, {'장비 보기','능력치 보기','전투정보실에서 보기'})
        self.assertIn('/character/다른-사람', unquote(next(b.url for b in view.children if b.url)))
        self.assertTrue(await view.interaction_check(self.it))
        stranger = N(user=N(id=2), response=AsyncMock())
        self.assertFalse(await view.interaction_check(stranger))
        self.assertTrue(stranger.response.send_message.await_args.kwargs['ephemeral'])
        self.feature.api.lookup.return_value = {'equipped_items':[{'name':'로브'}]}
        await view.show.callback(self.it)
        self.it.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
        self.feature.api.lookup.assert_awaited_with(name, equipment=True)
        gear = self.it.edit_original_response.await_args.kwargs
        self.assertEqual(gear['embed'].title, name + ' 장비')
        picker = gear['view']
        self.assertFalse(await picker.interaction_check(stranger))
        picker.children[0]._values = ['0']
        await picker.children[0].callback(self.it)
        self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.feature.api.lookup.return_value = {'health':217}
        await view.stats.callback(self.it)
        self.it.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
        self.feature.api.lookup.assert_awaited_with(name, statistics=True)
        self.assertEqual(self.it.edit_original_response.await_args.kwargs['embed'].title, name + ' 능력치')
        self.it.channel.send.assert_not_awaited()
        self.feature.signup.assert_not_awaited()

    async def test_named_lookup_failure_and_wrong_server_stay_private(self):
        self.feature.api.lookup.side_effect = f.LookupProblem('공개 프로필을 찾지 못했습니다.')
        await self.feature.by_name(self.it, '없는 이름')
        self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = self.it.edit_original_response.await_args.kwargs
        self.assertIsNone(result['view'])
        self.assertIn('공개 프로필', result['content'])
        for other in (None, 100):
            self.it.guild_id = other
            await self.feature.by_name(self.it, '다른 이름')
            self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.feature.api.lookup.assert_awaited_once()

    async def test_shared_card_with_first_name_only(self):
        self.it.channel = N(send=AsyncMock())
        self.it.permissions = N(view_channel=True, send_messages=True, send_messages_in_threads=False)
        await self.feature.mine(self.it)
        view = self.it.edit_original_response.await_args.kwargs['view']
        await view.share.callback(self.it)
        card, = self.it.channel.send.await_args.kwargs['embeds']
        self.assertEqual(card.title, '아샤 달빛')
        self.assertEqual(set(card.to_dict()) - {'type', 'flags'}, {'title', 'description'})

    def test_card_name_prefers_api_and_never_appends_unmatched_record(self):
        self.assertEqual(f.card_name({'name':'첫', 'surname':'둘'}, '다른 이름'), '첫 둘')
        self.assertEqual(f.card_name({'name':'첫'}, '다른 이름'), '첫')
        self.assertEqual(f.card_name({'name':'첫 둘'}, '첫 둘'), '첫 둘')
        self.assertEqual(f.card_name({'name':'첫'}, '첫-둘'), '첫 둘')
        self.assertEqual(f.card_name({}, '다른 이름'), '미제공')

    def test_missing_item_levels_omit_only_the_level(self):
        for raw, suffix in [(None, ''), ({}, ''), ({'value': False}, ''), (-1, ''),
                            ({'value': 47}, ' · 레벨 47'), (12, ' · 레벨 12')]:
            with self.subTest(raw=raw):
                item = {'slot': {'name':'손'}, 'name':'장갑', 'level':raw, 'required_level':9}
                self.assertEqual(f.equipment_embed({'equipped_items':[item]}).fields[0].value, '손　**장갑**' + suffix)
                fields = {field.name: field.value for field in f.detail_embed(item).fields}
                self.assertEqual(fields.get('아이템 레벨'), suffix.split()[-1] if suffix else None)

    async def test_public_default_allowlist_and_one_post_across_buttons(self):
        view = await self.prepare_share()
        await view.share.callback(self.it)
        sent = self.it.channel.send.await_args.kwargs
        self.assertEqual(set(sent), {'embeds','silent','allowed_mentions'})
        self.assertTrue(sent['silent'])
        self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse':[]})
        self.assertEqual(len(sent['embeds']),1)
        embed = sent['embeds'][0]
        self.assertEqual((embed.title,embed.description), ('API캐릭터','직업: 마법사 · 레벨: 60'))
        self.assertEqual(set(embed.to_dict()) - {'flags','type'}, {'title','description'})
        self.feature.api.lookup.assert_awaited_once()
        await view.share_gear.callback(self.it)
        self.it.channel.send.assert_awaited_once()
        self.feature.api.lookup.assert_awaited_once()
        self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])

    async def test_explicit_gear_only_and_ephemeral_preview_never_leaks(self):
        view = await self.prepare_share()
        self.feature.api.lookup.return_value = {'equipped_items':[{'slot':{'name':'머리'},'name':'@everyone 모자',
            'level':{'value':42}, 'private':'삭제대상'}], 'guild':'비밀길드'}
        await view.share_gear.callback(self.it)
        parts = self.it.channel.send.await_args.kwargs['embeds']
        self.assertEqual(len(parts), 2)
        self.assertIn('모자', parts[1].fields[0].value)
        for secret in ('@everyone','삭제대상','비밀길드','등업','아샤 달빛','비공개정보'):
            self.assertNotIn(secret, str([e.to_dict() for e in parts]))
        self.feature.api.lookup.assert_awaited_with('아샤 달빛',equipment=True)
        self.it.response.defer.assert_awaited_with(ephemeral=True,thinking=True)

    async def test_shared_gear_viewer_gets_private_allowlisted_item(self):
        view = await self.prepare_share()
        self.feature.api.lookup.return_value = {'equipped_items': [{'name':'모자', 'armor':{'value':32}, 'private':'비밀'}]}
        await view.share_gear.callback(self.it)
        picker = self.it.channel.send.await_args.kwargs['view']
        viewer = N(user=N(id=2), response=AsyncMock(), guild_id=self.it.guild_id, channel_id=self.it.channel_id)
        self.assertTrue(await picker.interaction_check(viewer))
        picker.children[0]._values = ['0']
        await picker.children[0].callback(viewer)
        reply = viewer.response.send_message.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse':[]})
        self.assertEqual(reply['embed'].title, '모자')
        self.assertIn('32', str(reply['embed'].to_dict()))
        self.assertNotIn('비밀', str(reply['embed'].to_dict()))
        self.it.channel.send.assert_awaited_once()
        viewer.channel_id += 1
        self.assertFalse(await picker.interaction_check(viewer))

    async def test_empty_shared_gear_has_no_picker(self):
        view = await self.prepare_share()
        self.feature.api.lookup.return_value = {'equipped_items': []}
        await view.share_gear.callback(self.it)
        self.assertNotIn('view', self.it.channel.send.await_args.kwargs)

    async def test_wrong_actor_wrong_destination_and_readonly_do_not_publish(self):
        view = await self.prepare_share()
        for user, guild, channel, writable in [(2,99,g.CHANNEL_ID,True),(1,10,g.CHANNEL_ID,True),
                                                (1,99,0,True),(1,99,g.CHANNEL_ID,False)]:
            self.it.user.id,self.it.guild_id,self.it.channel_id=user,guild,channel
            self.it.permissions.send_messages=writable
            await view.share.callback(self.it)
            self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.it.channel.send.assert_not_awaited()
        self.feature.api.lookup.assert_awaited_once()


    async def test_threads_respect_thread_specific_permission_and_closed_state(self):
        view = await self.prepare_share()
        self.it.channel = MagicMock(spec=discord.Thread)
        self.it.channel.send = AsyncMock()
        self.it.permissions.send_messages = True
        for allowed, archived, locked in ((False,False,False),(True,True,False),(True,False,True)):
            self.it.permissions.send_messages_in_threads = allowed
            self.it.channel.archived, self.it.channel.locked = archived, locked
            await view.share.callback(self.it)
            self.it.channel.send.assert_not_awaited()
            self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.it.permissions.send_messages = False
        self.it.permissions.send_messages_in_threads = True
        self.it.channel.archived = self.it.channel.locked = False
        await view.share.callback(self.it)
        self.it.channel.send.assert_awaited_once()

    async def test_equipment_fetch_failure_no_partial_post_and_retry(self):
        view = await self.prepare_share()
        self.feature.api.lookup.side_effect = f.LookupProblem('장비를 확인할 수 없습니다.')
        await view.share_gear.callback(self.it)
        self.it.channel.send.assert_not_awaited()
        self.assertIn('공유하지 않았습니다',self.it.edit_original_response.await_args.kwargs['content'])
        await view.share.callback(self.it)
        self.it.channel.send.assert_awaited_once()

    async def test_double_click_during_send_and_uncertain_failure_dont_duplicate(self):
        view = await self.prepare_share()
        started,finish=asyncio.Event(),asyncio.Event()
        async def slow_send(**kwargs):
            started.set(); await finish.wait(); raise asyncio.TimeoutError()
        self.it.channel.send.side_effect=slow_send
        task=asyncio.create_task(view.share.callback(self.it))
        await asyncio.wait_for(started.wait(),1)
        await view.share_gear.callback(self.it)
        finish.set(); await task
        self.assertIn('전송 여부', self.it.edit_original_response.await_args.kwargs['content'])
        await view.share.callback(self.it)
        self.it.channel.send.assert_awaited_once()

    async def test_rejected_post_retry_and_invite_never_gets_share_controls(self):
        view = await self.prepare_share()
        self.it.channel.send.side_effect = discord.Forbidden(N(status=403, reason='Forbidden'),'deny')
        await view.share.callback(self.it)
        self.it.channel.send.side_effect = None
        await view.share.callback(self.it)
        self.assertEqual(self.it.channel.send.await_count,2)
        await self.feature.character_info(self.it,1,invite=True)
        self.assertIsNone(self.it.edit_original_response.await_args.kwargs['view'])

    async def test_dm_or_wrong_guild_denied_before_lookup(self):
        self.feature.signup = AsyncMock()
        for guild_id in (None, 123):
            self.it.guild_id = guild_id
            await self.feature.mine(self.it)
            self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.feature.signup.assert_not_awaited()

    async def test_streamer_private_fallback_and_copy_name_without_prefix(self):
        self.it.user = N(id=42, roles=[N(id=22)])
        self.feature.api.lookup.side_effect = f.LookupProblem('프로필을 찾지 못했습니다.')
        await self.feature.details(self.it)
        result = self.it.edit_original_response.await_args.kwargs
        self.assertIn('```\n아샤 달빛\n```', result['content'])
        self.assertIn('호드', result['content'])
        self.assertIn('직접 초대', result['content'])
        self.assertIsNone(result['view'])
        self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    async def test_role_and_message_validation_precede_log_lookup(self):
        self.logs.history = Mock(side_effect=AssertionError('log access'))
        await self.feature.details(self.it)
        self.it.user.roles = [N(id=22)]
        self.it.message.author.id = 999
        await self.feature.details(self.it)
        self.assertEqual(self.it.response.send_message.await_count, 2)
        self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])
        self.feature.api.lookup.assert_not_awaited()

    async def test_no_record_or_log_permissions_no_api(self):
        self.logs.history = history()
        await self.feature.mine(self.it)
        self.assertIn('등업 기록이 없습니다', self.it.edit_original_response.await_args.kwargs['content'])
        self.logs.permissions_for = lambda _: N(view_channel=False, read_message_history=True)
        await self.feature.mine(self.it)
        self.assertIn('권한', self.it.edit_original_response.await_args.kwargs['content'])
        self.feature.api.lookup.assert_not_awaited()

    def test_official_link_uses_kr_and_only_verified_character_or_search(self):
        from urllib.parse import parse_qs, urlsplit
        base = 'https://worldofwarcraft.blizzard.com/ko-kr/forever/kr/armory'
        label, url = f.armory_link('다른 이름', {'name':'겜', 'surname':'코'})
        self.assertEqual((label,unquote(url)), ('전투정보실에서 보기', base+'/character/겜-코'))
        self.assertEqual(f.armory_link('Asha Moon', {'name':'Asha'})[1], base+'/character/asha-moon')
        for s in ('겜 코','Bad &foo=bar','https://other.invalid/path'):
            label, url = f.armory_link(s)
            self.assertEqual(label, '전투정보실에서 검색')
            self.assertEqual(urlsplit(url).hostname,'worldofwarcraft.blizzard.com')
            self.assertEqual(parse_qs(urlsplit(url).query), {'q':[s]})
        self.assertEqual(f.armory_link('겜 코', {'name':'https://invalid','surname':'x'})[0], '전투정보실에서 검색')

    async def test_owner_stats_only_on_click_and_public_card_remains_small(self):
        view = await self.prepare_share()
        self.feature.api.lookup.assert_awaited_once()
        self.feature.api.lookup.return_value = {'health':2625,'power':0,'power_type':{'name':'분노'},
            'strength':{'base':4,'effective':90},'armor':{'base':999},'stamina':False,'hidden':'노출금지'}
        await view.stats.callback(self.it)
        self.feature.api.lookup.assert_awaited_with('아샤 달빛', statistics=True)
        self.it.response.defer.assert_awaited_with(ephemeral=True,thinking=True)
        fields = {v.name:v.value for v in self.it.edit_original_response.await_args.kwargs['embed'].fields}
        self.assertEqual(fields, {'생명력':'2,625','분노':'0','힘':'90'})
        self.assertIn('없습니다', f.statistics_embed({}).description)
        self.assertEqual(set(view.card.to_dict())-{'type','flags'}, {'title','description'})
        self.it.channel.send.assert_not_awaited()

    def test_mobile_gear_groups_are_ordered_and_keep_unknown_slots(self):
        items = [{'slot':{'type':'HEAD','name':'머리'}, 'name':'투구'},
                 {'slot':{'name':'주장비'}, 'name':'검'}, {'slot':{'name':'새 부위'}, 'name':'장비'},
                 {'slot':{'name':'목'}, 'name':'목걸이'}, {'slot':{'name':'등'}, 'name':'망토'}]
        card = f.equipment_embed({'equipped_items':items})
        self.assertEqual(card.description, '착용 장비 5개')
        self.assertEqual([v.name for v in card.fields], ['무기','방어구','장신구 · 액세서리','망토 · 의복','기타'])
        self.assertTrue(all(not v.inline for v in card.fields))
        self.assertIn('새 부위', card.fields[-1].value)
        card = f.equipment_embed({'equipped_items':[{'slot':{'name':'머리'},'name':'가'*56}]*30})
        self.assertGreater(len(card.fields), 1)
        self.assertTrue(all(len(v.value) <= 1024 for v in card.fields))
        self.assertEqual(sum(v.value.count('가'*56) for v in card.fields), 30)

    def test_profile_layout_separates_private_registration_and_preserves_zero(self):
        p = {'name':'겜', 'surname':'코', 'level':60, 'race':{'name':'언데드'},
             'character_class':{'name':'성기사'}, 'experience':0, 'faction':{'type':'HORDE'}}
        named = f.profile_embed(p, '겜 코')
        self.assertEqual((named.title, named.description), ('겜 코','레벨 60 · 언데드 · 성기사'))
        self.assertFalse(any(v.name == '내 등록 정보' for v in named.fields))
        self.assertNotIn('미제공', str(named.to_dict()))
        self.assertIn('경험치: 0', str(named.to_dict()))
        mine = f.profile_embed(p, '겜 코', ('얼라이언스','겜 코'))
        self.assertIn('\n겜 코\n', next(v.value for v in mine.fields if v.name == '내 등록 정보'))
        self.assertTrue(any(v.name == '진영 확인' for v in mine.fields))

    def test_item_identity_survives_missing_stats_and_quality_is_text(self):
        item = {'name':'투구','slot':{'name':'머리'},'quality':{'name':'희귀','type':'RARE'}}
        card = f.detail_embed(item)
        self.assertEqual(card.description, '희귀 · 머리')
        self.assertFalse(card.fields)
        item.update(armor={'value':534}, binding={'name':'획득 시 귀속'})
        self.assertEqual([v.name for v in f.detail_embed(item).fields], ['방어도','귀속'])

    def test_profile_optional_stats_do_not_make_up_values(self):
        self.assertEqual(f.private_profile_details({'experience':False}), '')
        self.assertEqual(f.private_profile_details({'experience':0,'average_item_level':48}),
                         '평균 아이템 레벨: 48 · 경험치: 0')

    async def test_gear_picker_private_scoped_and_does_not_refetch(self):
        view = await self.prepare_share()
        gear = {'name':'시험 장갑','slot':{'name':'손'},'quality':{'name':'희귀'},'armor':{'value':25},
                'stats':[{'display':{'display_string':'체력 +7'}},{'type':{'name':'힘'},'value':9}],
                'durability':{'value':0,'max':65}, 'enchantments':[{'display_string':'민첩 +5'}],
                'hidden':'절대노출금지'}
        self.feature.api.lookup.return_value = {'equipped_items':[{},gear]}
        await view.show.callback(self.it)
        picker = self.it.edit_original_response.await_args.kwargs['view']
        self.assertTrue(await picker.interaction_check(self.it))
        self.assertFalse(await picker.interaction_check(N(user=N(id=2),response=AsyncMock())))
        select = picker.children[0]
        self.assertEqual(select.options[1].label,'시험 장갑')
        select._values = ['1']  # Discord select interaction fixture
        before = self.feature.api.lookup.await_count
        await select.callback(self.it)
        args = self.it.response.send_message.await_args.kwargs
        self.assertTrue(args['ephemeral'])
        self.assertEqual(args['allowed_mentions'].to_dict(),{'parse':[]})
        rendered = str(args['embed'].to_dict()); self.assertNotIn('절대노출금지', rendered)
        for value in ['희귀','체력 +7','힘 +9','0/65','민첩 +5','25']:
            self.assertIn(value,rendered)
        self.assertEqual(self.feature.api.lookup.await_count,before)
        self.it.channel.send.assert_not_awaited()
        self.assertIn('없습니다',f.detail_embed({}).description)
        self.assertFalse(f.ItemDetails(1,[]).children)
        self.assertLessEqual(len(f.ItemDetails(1,[gear]*40).children[0].options),25)

    async def test_missing_profile_private_search_only(self):
        self.feature.api.lookup.side_effect = f.LookupProblem('프로필을 찾지 못했습니다.')
        await self.feature.mine(self.it)
        out = self.it.edit_original_response.await_args.kwargs
        self.assertEqual([b.label for b in out['view'].children], ['전투정보실에서 검색'])
        self.assertIn('/armory?q=', out['view'].children[0].url)
        self.assertTrue(self.it.response.defer.await_args.kwargs['ephemeral'])

    def test_bad_record_cannot_break_copy_block(self):
        self.assertEqual(f.registered(('호드', '```\n@everyone')).count('```'), 2)
        self.assertNotIn('다릅니다', f.summary({'faction': {'type': 'HORDE'}}, 'Horde'))
        self.assertNotIn('다릅니다', f.summary({}, '호드'))
        self.assertIn('없습니다', f.equipment_embed({}).description)


if __name__ == '__main__':
    unittest.main()
