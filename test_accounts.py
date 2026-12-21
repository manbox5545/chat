import unittest,io,json
from unittest.mock import patch
import accounts as a, server
T=1797800400
class Tests(unittest.TestCase):
    def test_refill(self):
        state={}
        # Free Chat reserves 15 credits, then refunds the unused part.
        for _ in range(10):
            state,v,r=a.update(state,'chat',{},T)
            unused = r['regular']-a.message_cost(False,2,2)
            if unused:
                state,v,_=a.update(state,'refund',dict(week=r['week'],regular=unused,
                                                        weeklyDebit=0,extra=0),T)
        self.assertEqual((v['credits'],v['weekly'],v['ready']),(0,99,T+3600))
        self.assertRaises(a.Denied,a.update,state,'chat',{},T+3599)
        self.assertEqual(a.update(state,'account',{},T+3600)[1]['credits'],100)
        new,v,r=a.update(state,'refill',{},T+5)
        self.assertEqual((v['credits'],v['weekly']),(100,89))
        self.assertRaises(a.Denied,a.update,new,'refill',{},T+5)
    def test_boundaries(self):
        state,v,_=a.update({'spent':1000},'account',{},T)
        self.assertRaises(a.Denied,a.update,state,'chat',{},T)
        state['bonus']=50
        state,v,_=a.update(state,'chat',{},T)
        self.assertEqual(v['bonus'],49)
        self.assertEqual(a.datetime.fromtimestamp(v['reset'],a.IST).weekday(),0)
        self.assertEqual(a.datetime.fromtimestamp(v['reset'],a.IST).hour,0)
        v=a.update(state,'account',{},v['reset'])[1]
        self.assertEqual((v['credits'],v['weekly'],v['bonus']),(100,100,0))
    def test_tiers(self):
        req={'plan':'max','work':True,'model':'g-little boy'}
        self.assertRaises(a.Denied,a.update,{},'chat',req,T)
        self.assertRaises(a.Denied,a.update,{},'chat',{'model':'g-little boy'},T)
        state={'plan':'pro','expiresAt':T+60}
        pro=a.update(state,'chat',req,T)[1]
        self.assertEqual((pro['credits'],pro['weekly']),(199,None))
        self.assertRaises(a.Denied,a.update,state,'chat',req,T+60)
        self.assertIsNone(a.update(dict(state,plan='max',spent=10000),'chat',req,T)[1]['weekly'])
    def request(self,path,body={}):
        raw=json.dumps(body).encode()
        env={'REQUEST_METHOD':'POST','PATH_INFO':'/api/'+path,'CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw)}
        codes=[]
        result=b''.join(server.application(env,lambda status,*args:codes.append(status)))
        return int(codes[0][:3]),result
    def test_unauthorized(self):
        for action in [*a.COST,'account','refill']:
            self.assertEqual(self.request(action)[0],401)
    def test_requests(self):
        state={}
        def commit(uid,action,data):
            new,v,r=a.update(state,action,data,T)
            state.update(new)
            return v,r
        with patch.object(a,'identity',return_value='abc'),patch.object(a,'transact',commit),patch.object(server,'GEMINI_API_KEY',''):
            self.assertEqual(self.request('account')[0],200)
            self.assertEqual(self.request('chat',{'work':True,'plan':'pro','model':'g-little boy'})[0],403)
            self.assertEqual(self.request('chat',{'work':True,'plan':'pro'})[0],400)
            self.assertEqual(self.request('chat',{'text':'hi'})[0],500)
            self.assertEqual(state['credits'],100)
            with patch.object(server,'GEMINI_API_KEY','test'),patch.object(server,'open_gemini_stream',return_value=io.BytesIO(b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n')):
                status,body=self.request('chat',{'text':'hi'})
                self.assertEqual(status,200)
                self.assertIn(b'"ok"',body)
                self.assertEqual(state['credits'],90)
    @patch.dict('os.environ',{'MPOXEL_OWNER_EMAIL':'owner@example.org'})
    def test_owner(self):
        claims=dict(email='owner@example.org',email_verified=True,firebase={'sign_in_provider':'google.com'})
        self.assertTrue(a.owner_candidate(claims))
        for patch_data in [dict(email_verified=False),dict(email='other@example.com'),dict(firebase={'sign_in_provider':'password'})]:
            self.assertFalse(a.owner_candidate({**claims,**patch_data}))
        state,v,_=a.update({},'account',{'admin':True},T)
        self.assertFalse(v['admin'])
        _,v,_=a.update(state,'chat',{'work':True},T,admin=True)
        self.assertEqual((v['admin'],v['plan'],v['expiresAt'],v['weekly']),(True,'max',0,None))
