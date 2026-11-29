"""Offline tests: use actual Discord embed serialization, no Discord connection."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
import json
from types import SimpleNamespace as N
import unittest

import discord

from ticket_store import (Ticket, claim, extend, make_embed, new_ticket,
                          read_profile, read_state, ticket_topic)


BOT, GUILD, CATEGORY, CHANNEL, OWNER = range(1, 6)
CREATED = 1780000000
DAY = 86400
PROFILE = ('호드', 'Asha Brightvale')


def envelope(embeds):
    return N(author=N(id=BOT), guild=N(id=GUILD), webhook_id=None,
             channel=N(id=CHANNEL, category_id=CATEGORY, topic=ticket_topic(OWNER)),
             embeds=embeds)


def recover(message):
    return read_state(message, BOT, GUILD, CATEGORY)


class Marker(unittest.TestCase):
    def setUp(self):
        self.t = new_ticket(OWNER, CREATED)
        self.embed = make_embed(CHANNEL, GUILD, self.t, PROFILE)
        self.msg = envelope([self.embed])

    def test_restart_round_trip_preserves_claim_deadline_and_profile(self):
        first = claim(self.t, 42, '첫 담당 "별"')
        later = extend(first, CREATED + 900)
        control = make_embed(CHANNEL, GUILD, later, PROFILE)
        # A new Discord message object, reconstructed only from wire data.
        msg = envelope([discord.Embed.from_dict(json.loads(json.dumps(control.to_dict())))])
        self.assertEqual(recover(msg), Ticket(OWNER, CREATED + 3 * DAY, 42, '첫 담당 "별"', CREATED + 900))
        self.assertEqual(read_profile(msg), PROFILE)
        self.assertIsNone(claim(recover(msg), 43, '다른 담당'))
        self.assertIsNone(extend(recover(msg), CREATED + 901))
        self.assertEqual(read_profile(self.embed), PROFILE)

    def test_foreign_channel_with_exact_topic_and_copied_marker_rejected(self):
        self.msg.channel.id = CHANNEL + 100
        self.assertIsNone(recover(self.msg))

    def test_no_authority_from_topic_alone_or_lookalike_embed(self):
        for embeds in ([], [discord.Embed(title=self.embed.title, description=self.embed.description)],
                       [self.embed, self.embed]):
            with self.subTest(count=len(embeds)):
                self.assertIsNone(recover(envelope(embeds)))

    def test_unfurl_of_a_marker_url_is_not_a_control(self):
        unfurl = discord.Embed(type='link', title=self.embed.title, url=self.embed.url,
                               description=self.embed.description)
        self.assertIsNone(recover(envelope([unfurl])))
        self.embed.description = '신청자: <@99>\n다른 신청자'
        self.assertIsNone(recover(self.msg))

    def test_owner_topic_exact_match_required(self):
        for topic in (None, '', ticket_topic(99), ticket_topic(OWNER) + '\nextra'):
            with self.subTest(topic=topic):
                self.msg.channel.topic = topic
                self.assertIsNone(recover(self.msg))

    def test_scope_including_webhook_and_author(self):
        for target, key, value in ((self.msg.author, 'id', 17), (self.msg.guild, 'id', 18),
                                   (self.msg.channel, 'category_id', None),
                                   (self.msg.channel, 'category_id', 19),
                                   (self.msg, 'webhook_id', 20)):
            with self.subTest(key=key, value=value):
                previous = getattr(target, key)
                setattr(target, key, value)
                self.assertIsNone(recover(self.msg))
                setattr(target, key, previous)
        for values in ((None, GUILD, CATEGORY), (BOT, None, CATEGORY), (BOT, GUILD, None)):
            self.assertIsNone(read_state(self.msg, *values))

    def test_human_card_without_visible_machine_data(self):
        self.assertEqual(self.embed.title, '길드 가입 신청서')
        self.assertEqual(self.embed.fields[0].value, '초대 대기 중')
        claimed = make_embed(CHANNEL, GUILD, claim(self.t, 52, '운영진'), PROFILE)
        self.assertEqual(claimed.fields[0].value, '운영진님이 초대 중입니다.')
        self.assertIsNone(self.embed.footer.text)
        self.assertIn('48시간', self.embed.description)
        self.assertIn('24시간', self.embed.description)

    def test_invalid_link_or_marker_fails_closed(self):
        prefix, fragment = self.embed.url.split('#ticket-v1=')
        row = json.loads(urlsafe_b64decode(fragment))
        for bad in (prefix, prefix + '#ticket-v1=!!!',
                    self.embed.url.replace('discord.com', 'example.org'),
                    self.embed.url.replace('https://', 'http://')):
            self.embed.url = bad
            self.assertIsNone(recover(self.msg))
        malformed = ['null', 'not-json', '{}', '[]', ' '*2049,
                     '[' * 1010 + '0' + ']' * 1010, json.dumps(row + ['extension'])]
        for index, value in ((0, 'other-marker'), (1, GUILD + 1), (2, False),
                             (3, True), (3, -4), (3, '5'), (3, 2**64),
                             (4, -3), (4, 76.5), (5, 123), (6, 'name without id'),
                             (6, {}), (7, row[4]), (7, None)):
            changed = list(row)
            changed[index] = value
            malformed.append(json.dumps(changed))
        for i, raw in enumerate(malformed):
            with self.subTest(i=i):
                self.embed.url = prefix + '#ticket-v1=' + urlsafe_b64encode(raw.encode()).decode()
                self.assertIsNone(recover(self.msg))

    def test_missing_and_malformed_profile_not_restored_as_real_data(self):
        for data in (None, ('호드', ''), ('호드', '@everyone'), ('호드', '[클릭](https://example.org)')):
            with self.subTest(data=data):
                embed = make_embed(CHANNEL, GUILD, self.t, data)
                self.assertIsNone(read_profile(embed))
                self.assertEqual(recover(envelope([embed])), self.t)
        self.embed.add_field(name='진영', value='other')
        self.assertIsNone(read_profile(self.embed))


class Transitions(unittest.TestCase):
    def test_initial_deadline_and_extensions_use_previous_deadline(self):
        original = new_ticket(OWNER, CREATED)
        self.assertEqual(original, Ticket(OWNER, CREATED + 2 * DAY))
        now = CREATED + 10
        first = extend(original, now)
        self.assertEqual(first.expires, CREATED + 3 * DAY)
        for second in (now - 1, now, now + 59):
            self.assertIsNone(extend(first, second))
        self.assertEqual(extend(first, now + 60), Ticket(OWNER, CREATED + 4 * DAY, extended=now + 60))
        self.assertEqual(original.expires, CREATED + 2 * DAY)

    def test_no_extension_at_or_after_expiry(self):
        original = new_ticket(OWNER, CREATED)
        self.assertIsNotNone(extend(original, original.expires - 1))
        for second in (original.expires, original.expires + DAY, None, False):
            self.assertIsNone(extend(original, second))

    def test_first_claim_preserves_exact_name_and_id(self):
        original = new_ticket(OWNER, CREATED)
        for uid, name in ((None, 'A'), (0, 'A'), (True, 'A'), (7, ''), (7, '   '), (7, 'a\nb')):
            self.assertIsNone(claim(original, uid, name))
        claimed = claim(original, 7, 'River')
        self.assertIsNone(claim(claimed, 8, 'Other'))
        self.assertIsNone(claim(claimed, 7, 'Renamed'))
        self.assertEqual(extend(claimed, CREATED), Ticket(OWNER, CREATED + 3 * DAY, 7, 'River', CREATED))


if __name__ == '__main__':
    unittest.main()
