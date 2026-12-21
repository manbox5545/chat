"""Provider and accounting tests; no external calls or credentials."""
import os
import sys
import types
import unittest
from unittest.mock import patch

# Test the Live module independently from Firebase and payment SDKs.
if 'accounts' not in sys.modules:
    try:
        import accounts
    except ImportError:
        sys.modules['accounts'] = types.SimpleNamespace(Denied=type('Denied',(Exception,),{}))
import iris_live


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.a = {}
        self.now = 10000

    def describe(self, a, now, owner):
        return {'remaining': max(0, 100-len(a.get('hour', []))),
                'languages': list(iris_live.LANGUAGES), 'memory': True}

    def transact(self, db, uid, operation, *, owner):
        return operation(self.a, self.describe(self.a,self.now,owner),self.now)

    def handle(self, action, data, owner=True):
        return iris_live.handle(None,'uid',action,data,owner=owner,
                                transact=self.transact,describe=self.describe)

    def start(self):
        with patch.object(iris_live,'mint',return_value={'interactionId':'abc','authToken':'temporary'}):
            return self.handle('live-start',{'language':'Hinglish'})

    def test_no_public_token_minting(self):
        with patch.object(iris_live,'mint') as mint:
            with self.assertRaises(iris_live.accounts.Denied):
                self.handle('live-start',{'language':'Hindi'},owner=False)
            mint.assert_not_called()

    def test_mint_protocol(self):
        with patch.dict(os.environ,{'GEMINI_API_KEY':'example'}), patch.object(
                iris_live,'google_post',side_effect=[{'id':'id-1'},{'auth_token':'session-token'}]) as post:
            result=iris_live.mint('Hinglish', [['hi','hello']],[])
        self.assertEqual(result,{'interactionId':'id-1','authToken':'session-token'})
        self.assertEqual(post.call_args_list[0].args[0],'interactions')
        cfg=post.call_args_list[0].args[1]
        self.assertFalse(cfg['store'])
        self.assertEqual(cfg['generation_config']['speech_config'],[{'voice':'Orus','language':'hi-IN'}])
        self.assertEqual(post.call_args_list[1].args[0],'interactions/id-1/auth_tokens')

    def test_duplicate_turn_and_memory_epoch(self):
        sid=self.start()['sessionId']
        turn={'sessionId':sid,'sequence':1,'question':'hello','answer':'hi'}
        self.handle('live-turn',turn)
        self.handle('live-turn',turn)
        self.assertEqual(len(self.a['hour']),1)
        self.assertEqual(len(self.a['memory']),1)
        self.a['memoryEpoch']=1;self.a['memory']=[]
        self.handle('live-turn',dict(turn,sequence=2))
        self.assertEqual(self.a['memory'],[])
        self.assertEqual(len(self.a['hour']),2)

    def test_session_lease_and_expiry(self):
        sid=self.start()['sessionId']
        with self.assertRaises(iris_live.accounts.Denied):
            self.start()
        self.handle('live-end',{'sessionId':sid})
        self.now+=6
        newer=self.start()['sessionId']
        self.handle('live-end',{'sessionId':sid})
        self.assertEqual(self.a['live']['id'],newer)
        self.now+=iris_live.SESSION_SECONDS
        with self.assertRaises(iris_live.accounts.Denied):
            self.handle('live-turn',{'sessionId':newer,'sequence':1,'question':'q','answer':'a'})

    def test_failure_releases_lease(self):
        with patch.object(iris_live,'mint',side_effect=iris_live.Failure('unavailable')):
            with self.assertRaises(iris_live.Failure):
                self.handle('live-start',{'language':'Hindi'})
        self.assertNotIn('live',self.a)

    def test_quota_enforced(self):
        self.a['hour']=[self.now]*100
        with self.assertRaises(iris_live.accounts.Denied):
            self.start()


if __name__ == '__main__':
    unittest.main()
