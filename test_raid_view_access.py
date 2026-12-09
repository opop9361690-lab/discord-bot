"""Offline tests through Store's real JSON parser and object-key construction."""
import io
import json
import unittest
from unittest.mock import Mock, patch

import raid_view_access as access


NOW = 1_900_000_000
MONTH = 30 * 86400
STATE = 'raid/state.json'
HTML = 'raid/html/7.html'
PRIVATE = b'<html>private transcript</html>'


def room(**changes):
    # Pre-viewer row: no viewer metadata or explicit expired flag.
    return dict({'num': 7, 'status': 'closed', 'closed': NOW - 1,
                 'owner': 111, 'members': [222]}, **changes)


def state(row):
    return {'next': 8, 'rooms': {} if row is None else {'7': row}}


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.r2 = Mock(spec_set=['get_object', 'put_object', 'delete_object'])
        self.instances = []

        def connect(store):
            self.instances.append(store)
            store._bucket = 'private'
            return self.r2

        self.enterContext(patch.object(access.Store, '_connect', connect))
        self.clock = self.enterContext(patch.object(access, 'time'))
        self.clock.time.return_value = NOW

    def tearDown(self):
        self.r2.put_object.assert_not_called()
        self.r2.delete_object.assert_not_called()

    def script(self, *results):
        self.r2.reset_mock()
        def responses():
            for item in results:
                if isinstance(item, Exception):
                    yield item
                else:
                    raw = json.dumps(item).encode() if isinstance(item, dict) else item
                    yield {'ETag': '"v"', 'Body': io.BytesIO(raw)}
        self.r2.get_object.side_effect = responses()

    def assert_reads(self, *keys):
        self.assertEqual([c.kwargs for c in self.r2.get_object.call_args_list],
                         [{'Bucket': 'private', 'Key': key} for key in keys])
        self.r2.put_object.assert_not_called()
        self.r2.delete_object.assert_not_called()

    def test_older_rows_owner_and_speaker_each_get_new_store(self):
        record = state(room())
        for uid in (111, 222):
            self.script(record, PRIVATE, record)
            self.assertEqual(access.read_authorized(7, uid), PRIVATE)
            self.assert_reads(STATE, HTML, STATE)
        first, second = self.instances[0], self.instances[3]
        self.assertEqual(self.instances, [first] * 3 + [second] * 3)
        self.assertIsNot(first, second)

    def test_bad_parameters_do_not_connect(self):
        for bad in (False, True, 0, -1, '7', 7.0, None):
            self.assertIsNone(access.read_authorized(bad, 111))
            self.assertIsNone(access.read_authorized(7, bad))
        self.assertIsNone(access.read_authorized(7, 1 << 64))
        self.assertEqual(self.instances, [])

    def test_denial_never_reads_html(self):
        for row in (None, room(status='active'), room(status='closing'),
                    room(expired=True), room(closed=NOW-MONTH), room(closed=NOW-MONTH-1),
                    room(num=8), room(owner=333, members=[222], sent=[111], owner_name='111')):
            with self.subTest(row=row):
                self.script(state(row))
                self.assertIsNone(access.read_authorized(7, 111))
                self.assert_reads(STATE)

    def test_malformed_state_fails_closed_even_for_owner(self):
        for invalid in ({'next': 7, 'rooms': {'7': room()}}, state([]),
                        *(state(room(**change)) for change in (
                            {'num': 7.0}, {'owner': '111'}, {'owner': True},
                            {'members': '111'}, {'members': {'111': True}}, {'members': [111, False]},
                            {'expired': None}, {'expired': 0}, {'expired': 'false'},
                            {'closed': True}, {'closed': 0}, {'closed': 'today'}, {'closed': NOW + 1}))):
            with self.subTest(invalid=invalid):
                self.script(invalid)
                self.assertIsNone(access.read_authorized(7, 111))
                self.assert_reads(STATE)

    def test_revocation_or_deletion_during_html_read_discards_bytes(self):
        for after in (state(room(members=[])), state(room(expired=True)), state(room(status='active')),
                      state(None)):
            with self.subTest(after=after):
                self.script(state(room()), PRIVATE, after)
                self.assertIsNone(access.read_authorized(7, 222))
                self.assert_reads(STATE, HTML, STATE)

    def test_exact_expiration_during_read(self):
        record = state(room(closed=NOW - MONTH))
        self.clock.time.side_effect = [NOW - 0.01, NOW]
        self.script(record, PRIVATE, record)
        self.assertIsNone(access.read_authorized(7, 111))
        self.assert_reads(STATE, HTML, STATE)

    def test_missing_objects_return_none_without_repair(self):
        missing = RuntimeError('private path')
        missing.response = {'Error': {'Code': 'NoSuchKey'}}
        for results, keys in (((missing,), (STATE,)), ((state(room()), missing), (STATE, HTML)),
                              ((state(room()), b''), (STATE, HTML)),
                              ((state(room()), PRIVATE, missing), (STATE, HTML, STATE))):
            self.script(*results)
            self.assertIsNone(access.read_authorized(7, 111))
            self.assert_reads(*keys)

    def test_storage_errors_are_sanitized_including_after_html_read(self):
        bucket = RuntimeError('private bucket name')
        bucket.response = {'Error': {'Code': 'NoSuchBucket'}}
        forbidden = RuntimeError('credential details')
        forbidden.response = {'Error': {'Code': 'AccessDenied'}}
        for results, keys in (
                ((OSError('private endpoint'),), (STATE,)), ((bucket,), (STATE,)),
                ((state(room()), forbidden), (STATE, HTML)),
                ((state(room()), PRIVATE, OSError('private details')), (STATE, HTML, STATE)),
                ((state(room()), PRIVATE, b'not JSON'), (STATE, HTML, STATE)),
                *(( (bad,), (STATE,)) for bad in (b'{', b'[]', {'next': True, 'rooms': {}}, {'rooms': {}}))):
            self.script(*results)
            with self.assertRaisesRegex(RuntimeError, '^storage unavailable$') as caught:
                access.read_authorized(7, 111)
            self.assertIsNone(caught.exception.__cause__)
            self.assertIsNone(caught.exception.__context__)
            self.assert_reads(*keys)


if __name__ == '__main__':
    unittest.main()
