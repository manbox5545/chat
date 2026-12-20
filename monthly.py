"""Monthly Razorpay mandates. Only server-created subscriptions can grant access."""
import base64, json, os, re, time, urllib.request, secrets
import accounts

PRICES = {'pro':49900, 'max':89900}
ENDED = {'cancelled','expired','completed'}


def api(path, data=None):
    key = os.environ['RAZORPAY_KEY_ID'].strip()
    token = base64.b64encode((key + ':' + os.environ['RAZORPAY_KEY_SECRET'].strip()).encode()).decode()
    req = urllib.request.Request('https://api.razorpay.com/v1/' + path,
        data=None if data is None else json.dumps(data).encode(),
        headers={'Authorization':'Basic '+token, 'Content-Type':'application/json'})
    with urllib.request.urlopen(req, timeout=12) as res:
        return json.load(res)


def plan_id(db, tier):
    import hashlib
    key = hashlib.sha256(os.environ['RAZORPAY_KEY_ID'].encode()).hexdigest()[:16]
    ref = db.collection('mpoxelPrivate').document(f'monthly-{key}-{tier}-{PRICES[tier]}')
    cached = ref.get().to_dict()
    if cached:
        return cached['id']
    plan = api('plans', dict(period='monthly', interval=1, item=dict(
        name='Mpoxel AI '+tier.title(), amount=PRICES[tier], currency='INR')))
    if not re.fullmatch('plan_[A-Za-z0-9]+',plan['id']):
        raise ValueError('Plan unavailable')
    ref.set({'id':plan['id']})
    return plan['id']


def begin(db, uid, tier):
    from firebase_admin import firestore
    ref = db.collection('mpoxelAccounts').document(uid)
    nonce = secrets.token_hex(12)
    now = int(time.time())

    @firestore.transactional
    def lock(tx):
        a = ref.get(transaction=tx).to_dict()
        if a.get('expiresAt',0)>now or a.get('monthlyId') or a.get('lockUntil',0)>now:
            raise accounts.Denied('Refresh your plan. A checkout or membership already exists.')
        tx.update(ref,dict(lockUntil=now+90, checkoutToken=nonce))
    lock(db.transaction())
    plan = plan_id(db,tier)
    sub = api('subscriptions',dict(plan_id=plan, total_count=60, quantity=1,
              customer_notify=1, expire_by=now+1800))
    sid = sub['id']
    if not re.fullmatch('sub_[A-Za-z0-9]+',sid) or sub['plan_id']!=plan:
        raise ValueError('Invalid subscription')
    @firestore.transactional
    def save(tx):
        a = ref.get(transaction=tx).to_dict()
        if a.get('checkoutToken')!=nonce or a.get('expiresAt',0)>int(time.time()):
            raise accounts.Denied('Please refresh your account.')
        tx.create(db.collection('mpoxelSubscriptions').document(sid),
                  dict(uid=uid, tier=tier, planId=plan, status='created', paid=0))
        tx.update(ref,dict(monthlyId=sid, monthlyTier=tier, monthlyState='created', lockUntil=0))
    save(db.transaction())
    return checkout(sid,tier)


def checkout(sid,tier):
    return dict(key=os.environ['RAZORPAY_KEY_ID'].strip(),subscription_id=sid, amount=PRICES[tier])


def sync(db, sid, uid=None, cancel=False):
    from firebase_admin import firestore
    if not isinstance(sid,str) or not re.fullmatch('sub_[A-Za-z0-9]+',sid):
        raise accounts.Denied('Invalid subscription.')
    ref = db.collection('mpoxelSubscriptions').document(sid)
    row = ref.get().to_dict()
    if not row or (uid and row['uid']!=uid):
        raise accounts.Denied('Subscription unavailable.')
    path = 'subscriptions/'+sid
    sub = api(path)
    if sub['id']!=sid or sub['plan_id']!=row['planId'] or sub.get('quantity',1)!=1:
        raise ValueError('Subscription mismatch')
    before_cancel = sub
    if cancel and sub['status'] not in ENDED:
        sub = api(path+'/cancel',dict(cancel_at_cycle_end=0))
        if sub['status'] not in ENDED:
            raise ValueError('Cancellation pending')
    state = sub['status']
    paid = int(before_cancel.get('paid_count') or 0)
    end = int(before_cancel.get('current_end') or 0)
    account = db.collection('mpoxelAccounts').document(row['uid'])

    @firestore.transactional
    def save(tx):
        latest = ref.get(transaction=tx).to_dict()
        a = account.get(transaction=tx).to_dict()
        if a.get('monthlyId')!=sid or latest['status'] in ENDED or latest['paid']>paid:
            return latest['status']
        changes = dict(monthlyState=state, monthlyChecked=int(time.time()))
        if state in ENDED:
            changes.update(monthlyId='',monthlyTier='')
        # Never extend access on a failed renewal or a mandate-only authorization.
        if before_cancel['status'] in ('active','completed') and paid>0 and end>0 and paid>latest['paid']:
            if a.get('expiresAt',0)<=int(time.time()) or a.get('paidBy')==sid:
                changes.update(plan=row['tier'],expiresAt=max(end,a.get('expiresAt',0)),paidBy=sid)
            tx.update(ref,dict(paid=paid))
        tx.update(ref,dict(status=state))
        tx.update(account,changes)
        return state
    return save(db.transaction())
