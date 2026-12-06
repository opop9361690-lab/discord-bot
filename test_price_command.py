import unittest
from unittest.mock import Mock
from urllib.parse import urlsplit, parse_qs

import discord
from discord.ext import commands
from forever_market import Blizzard
from price_command import install, present, Results, comparison


class Command(unittest.IsolatedAsyncioTestCase):
    async def test_link_and_price_card(self):
        card, url = present(dict(status='ok', item_id=12360, name='아케이나이트 주괴', min_unit_copper=12345, as_of=1700000000), '아케이나이트 주괴')
        self.assertIn('1골 23실 45코', card.description)
        self.assertIn('블리자드', card.footer.text)
        self.assertIn('KST',card.fields[0].value)
        self.assertEqual(url,'https://wowfah.com/kr/pvp/horde/item/arcanite-bar')
        for state in ['missing','unavailable','stale','ambiguous']:
            r=dict(status=state, candidates=[dict(name='최상급 마나 물약',item_id=13444)])
            card,url=present(r,'마나 물약')
            v=Results(None,r,url)
            self.assertEqual(v.children[0].url,url)
            self.assertEqual(v.children[0].label,'wowfah에서 비교')
            self.assertNotIn('최저 즉시 구매가:',card.description)
            if state=='ambiguous': self.assertEqual(v.children[1].options[0].value,'13444')

    async def test_safe_links_and_command(self):
        uri=urlsplit(comparison(11,'물약 &q=다른/물약','x'))
        self.assertEqual((uri.scheme,uri.netloc,uri.path),('https','wowfah.com','/kr/pvp/horde'))
        self.assertEqual(parse_qs(uri.query),{'q':['물약 &q=다른/물약']})
        bot=commands.Bot(command_prefix='!',intents=discord.Intents.none())
        try:
            install(bot,7)
            cmd=bot.tree.get_command('시세')
            self.assertTrue(cmd.guild_only)
            self.assertEqual(cmd.parameters[0].name,'아이템명')
        finally:
            await bot.close()

    def test_blizzard_catalog_query_and_localization(self):
        api=Blizzard('',''); api.get=Mock(return_value=({'pageCount':2,'results':[{'data':{'id':12360,'name':{'en_US':'Arcanite Bar','ko_KR':'아케이나이트 주괴'}}}]},{}))
        rows=api.search_ko('아케이나이트 주괴')
        self.assertTrue(rows.truncated)
        self.assertEqual(rows,[(12360,'아케이나이트 주괴')])
        args,kw=api.get.call_args
        self.assertEqual(args,('/data/wow/search/item','static-forever-kr','ko_KR'))
        self.assertEqual(kw['params']['name.ko_KR'],'아케이나이트 주괴')
