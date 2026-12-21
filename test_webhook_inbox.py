import hashlib
import hmac
import io
import json
import sys
import time
import types
import unittest
from unittest.mock import Mock, patch
import webhook_inbox as w

SECRET='local-test-only'
def signed(body, event_id='evt_test'):
    raw=json.dumps(body,separators=(',',':')).encode()
    return {'CONTENT_LENGTH':str(len(raw)), 'wsgi.input':io.BytesIO(raw),
            'HTTP_X_RAZORPAY_SIGNATURE':hmac.new(SECRET.encode(),raw,hashlib.sha256).hexdigest(),
            'HTTP_X_RAZORPAY_EVENT_ID':event_id}

def subscription():
    return {'event':'subscription.charged','payload':{'subscription':{'entity':{'id':'sub_ABC'}}}}

def payment():
    return {'event':'payment.captured','payload':{'payment':{'entity':{
        'id':'pay_ABC','order_id':'order_ABC','currency':'INR','status':'captured',
        'captured':True,'amount':4900,'amount_refunded':0,'created_at':int(time.time())}}}}

class InboxTests(unittest.TestCase):
    def test_invalid_signatures_never_access_db(self):
        db=Mock()
        env=signed(subscription())
        env['HTTP_X_RAZORPAY_SIGNATURE']='0'*64
        self.assertEqual(w.receive(env,SECRET,db),(401,'invalid signature'))
        db.assert_not_called()
        env=signed(subscription()); env['HTTP_X_RAZORPAY_SIGNATURE']='é'*64
        self.assertEqual(w.receive(env,SECRET,db),(401,'invalid signature'))
        db.assert_not_called()

    def test_tampered_raw_body(self):
        db=Mock()
        env=signed(subscription())
        raw=env['wsgi.input'].read().replace(b'sub_ABC',b'sub_XYZ')
        env['wsgi.input']=io.BytesIO(raw)
        self.assertEqual(w.receive(env,SECRET,db),(401,'invalid signature'))
        db.assert_not_called()

    def test_ack_is_independent_of_provider(self):
        db=Mock(); enqueue=Mock(return_value='accepted')
        start=time.monotonic()
        self.assertEqual(w.receive(signed(subscription()),SECRET,db,enqueue),(200,'accepted'))
        self.assertLess(time.monotonic()-start,0.5)
        self.assertEqual(enqueue.call_args.args[2],{'kind':'subscription','sid':'sub_ABC'})

    def test_retry_on_storage_failure(self):
        self.assertEqual(w.receive(signed(subscription()),SECRET,Mock(),
                                   Mock(side_effect=TimeoutError)),(503,'retry'))

    def test_ignore_unknown_event(self):
        db=Mock()
        self.assertEqual(w.receive(signed({'event':'order.paid'}),SECRET,db),(200,'ignored'))
        db.assert_not_called()

    def test_duplicate_durable_create(self):
        class AlreadyExists(Exception): pass
        module=types.ModuleType('google.api_core.exceptions'); module.AlreadyExists=AlreadyExists
        db=Mock(); ref=db.collection.return_value.document.return_value
        ref.create.side_effect=[None,AlreadyExists()]
        with patch.dict(sys.modules,{'google.api_core.exceptions':module}):
            self.assertEqual(w.receive(signed(subscription()),SECRET,lambda:db),(200,'accepted'))
            self.assertEqual(w.receive(signed(subscription()),SECRET,lambda:db),(200,'duplicate'))
        ids=[c.args[0] for c in db.collection.return_value.document.call_args_list]
        self.assertEqual(ids[0],ids[1])
        self.assertEqual(ref.create.call_args.kwargs['timeout'],3)

    def test_payment_reconcile_checks_current_provider_state(self):
        env=signed(payment())
        _,_,(_,job)=w.parse(env['wsgi.input'].read(),env['HTTP_X_RAZORPAY_SIGNATURE'],SECRET)
        p=payment()['payload']['payment']['entity']
        db=Mock(); sync=Mock(); fulfill=Mock(return_value='paid'); fetch=Mock(return_value=p)
        self.assertEqual(w.process_job(db,job,sync,fulfill,fetch),'paid')
        fulfill.assert_called_once_with(db,'order_ABC','pay_ABC',4900,p['created_at'])
        fetch.assert_called_once_with('payments/pay_ABC')
        fulfill.reset_mock()
        fetch.return_value=dict(p,amount_refunded=4900)
        self.assertEqual(w.process_job(db,job,sync,fulfill,fetch),'review')
        fulfill.assert_not_called()

    def test_subscription_sync(self):
        db=Mock(); sync=Mock(return_value='active'); fulfill=Mock(); fetch=Mock()
        self.assertEqual(w.process_job(db,{'kind':'subscription','sid':'sub_ABC'},sync,fulfill,fetch),'active')
        sync.assert_called_once_with(db,'sub_ABC')
        fulfill.assert_not_called(); fetch.assert_not_called()

if __name__=='__main__':
    unittest.main()
