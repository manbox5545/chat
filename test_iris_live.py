"""Billing and WebRTC session tests; provider requests are mocked."""
import os
import unittest
from unittest.mock import patch

import iris
import iris_live


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.a = {}
        self.now = 10000

    def describe(self, a, now, owner):
        return iris.describe(a, now, owner)

    def transact(self, db, uid, operation, *, owner):
        return operation(self.a, self.describe(self.a, self.now, owner), self.now)

    def handle(self, action, data, owner=False):
        return iris_live.handle(None, 'uid', action, data, owner=owner,
                                transact=self.transact, describe=self.describe)

    def start(self, owner=False):
        with patch.object(iris_live, 'mint',
                          return_value={'interactionId': 'abc', 'authToken': 'temporary'}):
            return self.handle('live-start', {'language': 'English'}, owner=owner)

    def test_normal_free_user_can_start_and_each_turn_costs_one_free_chat(self):
        sid = self.start()['sessionId']
        turn = {'sessionId': sid, 'sequence': 1, 'question': 'hello', 'answer': 'hi'}
        result = self.handle('live-turn', turn)
        self.assertEqual(self.a['freeUsed'], 1)
        self.assertEqual(result['account']['remaining'], 29)
        self.assertNotIn('hour', self.a)

        self.handle('live-turn', turn)  # Duplicate delivery must not charge twice.
        self.assertEqual(self.a['freeUsed'], 1)

    def test_paid_user_each_completed_turn_costs_one_hourly_chat(self):
        self.a.update(plan='student', expiresAt=20000)
        sid = self.start()['sessionId']
        self.handle('live-turn', {'sessionId': sid, 'sequence': 1,
                                  'question': 'one', 'answer': 'answer'})
        self.handle('live-turn', {'sessionId': sid, 'sequence': 2,
                                  'question': 'two', 'answer': 'answer'})
        self.assertEqual(len(self.a['hour']), 2)
        self.assertEqual(self.describe(self.a, self.now, False)['remaining'], 48)
        self.assertNotIn('freeUsed', self.a)

    def test_free_user_cannot_start_at_zero_allowance(self):
        self.a['freeUsed'] = 30
        with patch.object(iris_live, 'mint') as mint:
            with self.assertRaises(iris_live.accounts.Denied):
                self.start()
            mint.assert_not_called()

    def test_paid_user_cannot_start_at_hourly_limit(self):
        self.a.update(plan='student', expiresAt=20000, hour=[self.now] * 50)
        with patch.object(iris_live, 'mint') as mint:
            with self.assertRaises(iris_live.accounts.Denied):
                self.start()
            mint.assert_not_called()

    def test_verified_owner_is_complimentary_and_can_use_live_voice(self):
        self.a.update(plan='pro', hour=[self.now] * 100)
        view = self.describe(self.a, self.now, True)
        self.assertTrue(view['liveVoice'])
        self.assertEqual(view['remaining'], view['limit'])
        sid = self.start(owner=True)['sessionId']
        self.handle('live-turn', {'sessionId': sid, 'sequence': 1,
                                  'question': 'hello', 'answer': 'hi'}, owner=True)
        self.assertEqual(len(self.a['hour']), 100)
        self.assertNotIn('freeUsed', self.a)
        self.assertEqual(self.describe(self.a, self.now, True)['remaining'], 100)

    def test_duplicate_turn_and_memory_epoch(self):
        self.a.update(plan='student', expiresAt=20000)
        sid = self.start()['sessionId']
        turn = {'sessionId': sid, 'sequence': 1, 'question': 'hello', 'answer': 'hi'}
        self.handle('live-turn', turn)
        self.handle('live-turn', turn)
        self.assertEqual(len(self.a['hour']), 1)
        self.assertEqual(len(self.a['memory']), 1)
        self.a['memoryEpoch'] = 1
        self.a['memory'] = []
        self.handle('live-turn', dict(turn, sequence=2))
        self.assertEqual(self.a['memory'], [])
        self.assertEqual(len(self.a['hour']), 2)

    def test_session_lease_expiry_and_stale_end(self):
        sid = self.start()['sessionId']
        with self.assertRaises(iris_live.accounts.Denied):
            self.start()
        self.handle('live-end', {'sessionId': sid})
        self.now += 6
        newer = self.start()['sessionId']
        self.handle('live-end', {'sessionId': sid})
        self.assertEqual(self.a['live']['id'], newer)
        self.now += iris_live.SESSION_SECONDS
        with self.assertRaises(iris_live.accounts.Denied):
            self.handle('live-turn', {'sessionId': newer, 'sequence': 1,
                                      'question': 'q', 'answer': 'a'})

    def test_failed_token_mint_releases_session_lease(self):
        with patch.object(iris_live, 'mint', side_effect=iris_live.Failure('unavailable')):
            with self.assertRaises(iris_live.Failure):
                self.handle('live-start', {'language': 'English'})
        self.assertNotIn('live', self.a)

    def test_live_voice_is_advertised_to_every_plan(self):
        for plan in ('free', 'student', 'pro'):
            with self.subTest(plan=plan):
                self.assertTrue(iris.describe({'plan': plan}, self.now)['liveVoice'])


if __name__ == '__main__':
    unittest.main()
