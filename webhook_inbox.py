"""Durable Razorpay inbox. Acknowledge only after storing a verified event."""
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time

LOG = logging.getLogger(__name__)
COLLECTION = 'mpoxelWebhookInbox'
MAX_BODY = 131072
LEASE_SECONDS = 180
_WAKE = threading.Event()
_LOCK = threading.Lock()
_THREAD = None

def parse(raw, signature, secret, event_id=''):
    if not secret or not isinstance(signature, str) or not re.fullmatch(r'[0-9a-f]{64}', signature):
        return 401, 'invalid signature', None
    if not hmac.compare_digest(hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(), signature):
        return 401, 'invalid signature', None
    try:
        event = json.loads(raw)
        kind = event['event']
        if not isinstance(kind, str):
            raise ValueError()
        if kind.startswith('subscription.'):
            sid = event['payload']['subscription']['entity']['id']
            if not isinstance(sid, str) or not re.fullmatch(r'sub_[A-Za-z0-9]+', sid):
                raise ValueError()
            job = dict(kind='subscription', sid=sid)
        elif kind == 'payment.captured':
            payment = event['payload']['payment']['entity']
            amount, pid, oid = payment['amount'], payment['id'], payment.get('order_id')
            if (payment.get('currency')!='INR' or payment.get('status')!='captured'
                    or payment.get('captured') is not True or payment.get('amount_refunded',0)!=0
                    or not isinstance(oid,str) or not re.fullmatch(r'order_[A-Za-z0-9]+',oid)):
                return 200, 'ignored', None
            if type(amount) is not int or amount<=0 or not isinstance(pid,str) or not re.fullmatch(r'pay_[A-Za-z0-9]+',pid):
                raise ValueError()
            job = dict(kind='payment', pid=pid, orderId=oid, amount=amount)
        else:
            return 200, 'ignored', None
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return 400, 'invalid payload', None
    # Razorpay event IDs are stable across retries. Fall back to a signed-body hash
    # for older deliveries. No raw personal/payment data is stored.
    if event_id and (len(event_id)>256 or not event_id.isascii()):
        return 400, 'invalid event id', None
    key = hashlib.sha256(('event:'+event_id).encode() if event_id else b'body:'+raw).hexdigest()
    return 200, 'valid', (key, job)

def enqueue(db, key, job):
    from google.api_core.exceptions import AlreadyExists
    now = int(time.time())
    try:
        db.collection(COLLECTION).document(key).create(
            dict(job=job, status='pending', attempts=0, receivedAt=now, nextAttemptAt=now),
            retry=None, timeout=3)
    except AlreadyExists:
        return 'duplicate'
    _WAKE.set()
    return 'accepted'

def receive(env, secret, database, enqueue_event=enqueue):
    try:
        size = int(env.get('CONTENT_LENGTH') or 0)
        if not 0 < size <= MAX_BODY:
            return 400, 'invalid length'
        raw = env['wsgi.input'].read(size)
        if len(raw)!=size:
            return 400, 'invalid length'
        code, status, item = parse(raw, env.get('HTTP_X_RAZORPAY_SIGNATURE',''),secret,
                                  env.get('HTTP_X_RAZORPAY_EVENT_ID',''))
        if item is None:
            return code, status
        key, job = item
        # No provider call or fulfilment on this request thread.
        return 200, enqueue_event(database(),key,job)
    except Exception as exc:
        LOG.warning('Webhook inbox unavailable: %s', type(exc).__name__)
        return 503, 'retry'

def process_job(db, job, sync, fulfill, fetch_payment):
    if job['kind']=='subscription':
        return sync(db,job['sid'])
    # Replays must not grant credits for a payment refunded since the event.
    p = fetch_payment('payments/'+job['pid'])
    if (p.get('id')!=job['pid'] or p.get('order_id')!=job['orderId']
            or p.get('amount')!=job['amount'] or p.get('currency')!='INR'
            or p.get('status')!='captured' or p.get('captured') is not True
            or p.get('amount_refunded',0)!=0):
        return 'review'
    paid = int(p['created_at'])
    if paid<=0 or paid>time.time()+300:
        return 'review'
    return fulfill(db,job['orderId'],job['pid'],job['amount'],paid)

def claim(db, ref):
    from firebase_admin import firestore
    token = secrets.token_hex(16)
    @firestore.transactional
    def take(tx):
        row = ref.get(transaction=tx).to_dict()
        now = int(time.time())
        if not row or row.get('nextAttemptAt',now+1)>now:
            return None
        attempts = row['attempts']+1
        tx.update(ref,dict(status='processing',attempts=attempts,lease=token,
                           nextAttemptAt=now+LEASE_SECONDS))
        return row['job'], attempts, token
    return take(db.transaction())

def settle(db,ref,token,attempts,outcome):
    from firebase_admin import firestore
    @firestore.transactional
    def save(tx):
        row = ref.get(transaction=tx).to_dict()
        if not row or row.get('lease')!=token:
            return
        changes = dict(lease=firestore.DELETE_FIELD)
        if outcome is None:
            changes.update(status='pending',nextAttemptAt=int(time.time())+min(3600, 15*2**min(attempts,8)))
        else:
            changes.update(status='done',outcome=outcome,finishedAt=int(time.time()),
                           nextAttemptAt=firestore.DELETE_FIELD)
        tx.update(ref,changes)
    save(db.transaction())

def drain(database, process):
    from google.cloud.firestore_v1.base_query import FieldFilter
    db = database()
    query = db.collection(COLLECTION).where(filter=FieldFilter('nextAttemptAt','<=',int(time.time()))).limit(10)
    for snap in query.stream(timeout=10):
        taken = claim(db,snap.reference)
        if not taken:
            continue
        job, attempts, token = taken
        outcome = None
        try:
            outcome = process(db,job)
        except Exception as exc:
            LOG.warning('Webhook job %s retry %s (%s)',snap.id[:12], attempts, type(exc).__name__)
        settle(db,snap.reference,token,attempts,outcome)
        if outcome in ('review','unmatched'):
            LOG.warning('Webhook job %s needs review (%s)',snap.id[:12],outcome)
        elif outcome is not None:
            print('Webhook job',snap.id[:12],'processed',outcome,flush=True)

def start_worker(database, process):
    global _THREAD
    with _LOCK:
        if _THREAD and _THREAD.is_alive():
            return
        def loop():
            while True:
                try:
                    drain(database,process)
                except Exception as exc:
                    LOG.warning('Webhook worker retry (%s)',type(exc).__name__)
                _WAKE.wait(60)
                _WAKE.clear()
        _THREAD = threading.Thread(target=loop,name='razorpay-inbox',daemon=True)
        _THREAD.start()
