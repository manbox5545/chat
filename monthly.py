"""Monthly Razorpay mandates. Only server-created subscriptions can grant access."""
import base64, json, os, re, time, urllib.request, secrets
import accounts

PRICES = {'pro':49900, 'max':89900}
IRIS_PRICES = {'student':9900, 'pro':19900}
ENDED = {'cancelled','expired','completed'}


def api(path, data=None):
    key = os.environ['RAZORPAY_KEY_ID'].strip()
    token = base64.b64encode((key + ':' + os.environ['RAZORPAY_KEY_SECRET'].strip()).encode()).decode()
    req = urllib.request.Request('https://api.razorpay.com/v1/' + path,
        data=None if data is None else json.dumps(data).encode(),
        headers={'Authorization':'Basic '+token, 'Content-Type':'application/json'})
    with urllib.request.urlopen(req, timeout=12) as res:
        return json.load(res)


def plan_id(db, tier, *, iris=False):
    amount = (IRIS_PRICES if iris else PRICES)[tier]
    prefix = 'iris-monthly' if iris else 'monthly'
    name = 'Mpoxel Iris ' if iris else 'Mpoxel AI '
    import hashlib
    key = hashlib.sha256(os.environ['RAZORPAY_KEY_ID'].encode()).hexdigest()[:16]
    ref = db.collection('mpoxelPrivate').document(f'{prefix}-{key}-{tier}-{amount}')
    cached = ref.get().to_dict()
    if cached:
        return cached['id']
    plan = api('plans', dict(period='monthly', interval=1, item=dict(
        name=name+tier.title(), amount=amount, currency='INR')))
    if not re.fullmatch('plan_[A-Za-z0-9]+',plan['id']):
        raise ValueError('Plan unavailable')
    ref.set({'id':plan['id']})
    return plan['id']


def account_ref(db, uid, iris):
    return db.collection('irisAccounts' if iris else 'mpoxelAccounts').document(uid)


def begin(db, uid, tier, *, iris=False, expected_trial=None):
    from firebase_admin import firestore
    ref = account_ref(db, uid, iris)
    nonce = secrets.token_hex(12)
    now = int(time.time())

    @firestore.transactional
    def lock(tx):
        a = ref.get(transaction=tx).to_dict() or {}
        if a.get('expiresAt',0)>now or a.get('monthlyId') or a.get('lockUntil',0)>now:
            raise accounts.Denied('Refresh your plan. A checkout or membership already exists.')
        trial = iris and not a.get('trialUsed', False)
        if iris and expected_trial is not trial:
            raise accounts.Denied('Trial eligibility changed. Refresh your membership.')
        tx.set(ref,dict(lockUntil=now+90, checkoutToken=nonce),merge=True)
        return trial
    trial = lock(db.transaction())
    plan = plan_id(db,tier,iris=iris)
    options = dict(plan_id=plan, total_count=60, quantity=1,
                   customer_notify=1, expire_by=now+1800)
    trial_end = now+7*86400 if trial else 0
    if trial:
        options['start_at'] = trial_end
    sub = api('subscriptions',options)
    sid = sub['id']
    if not re.fullmatch('sub_[A-Za-z0-9]+',sid) or sub['plan_id']!=plan or (trial and sub.get('start_at')!=trial_end):
        raise ValueError('Invalid subscription')
    @firestore.transactional
    def save(tx):
        a = ref.get(transaction=tx).to_dict() or {}
        if a.get('checkoutToken')!=nonce or a.get('expiresAt',0)>int(time.time()):
            raise accounts.Denied('Please refresh your account.')
        tx.create(db.collection('mpoxelSubscriptions').document(sid),
                  dict(uid=uid, tier=tier, planId=plan, status='created', paid=0,
                       iris=iris, trialEnd=trial_end))
        tx.update(ref,dict(monthlyId=sid, monthlyTier=tier, monthlyState='created', lockUntil=0,
                           scheduledTrialEnd=trial_end, monthlyChecked=now))
    save(db.transaction())
    return checkout(sid,tier,iris=iris,trial_end=trial_end)


def checkout(sid,tier,*,iris=False,trial_end=0):
    return dict(key=os.environ['RAZORPAY_KEY_ID'].strip(),subscription_id=sid,
                amount=(IRIS_PRICES if iris else PRICES)[tier], trialEnd=trial_end)


def sync(db, sid, uid=None, cancel=False, *, iris=False):
    from firebase_admin import firestore
    if not isinstance(sid,str) or not re.fullmatch('sub_[A-Za-z0-9]+',sid):
        raise accounts.Denied('Invalid subscription.')
    ref = db.collection('mpoxelSubscriptions').document(sid)
    row = ref.get().to_dict()
    if not row or (uid is not None and (row['uid']!=uid or bool(row.get('iris'))!=iris)):
        raise accounts.Denied('Subscription unavailable.')
    # Signed webhooks route by our own stored product, never by the event's notes.
    iris = bool(row.get('iris'))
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
    account = account_ref(db, row['uid'], iris)

    @firestore.transactional
    def save(tx):
        latest = ref.get(transaction=tx).to_dict()
        a = account.get(transaction=tx).to_dict()
        if a.get('monthlyId')!=sid or latest['status'] in ENDED or latest['paid']>paid:
            return latest['status']
        changes = dict(monthlyState=state, monthlyChecked=int(time.time()))
        subscription_changes = dict(status=state)
        if state in ENDED:
            changes.update(monthlyId='',monthlyTier='',scheduledTrialEnd=0)
        # A verified future mandate grants one fixed trial across both Iris plans.
        # Replaying a webhook or resuming checkout cannot move the first charge.
        trial_end = latest.get('trialEnd',0)
        if iris and trial_end and before_cancel['status'] in ('authenticated','active'):
            if before_cancel.get('start_at') != trial_end:
                raise ValueError('Unexpected trial schedule')
            if not a.get('trialUsed'):
                changes.update(trialUsed=True, trialEndsAt=trial_end)
                if trial_end>int(time.time()) and paid==0:
                    changes.update(plan=row['tier'],expiresAt=trial_end,paidBy=sid)
        # Never extend access on a failed renewal or a mandate-only authorization.
        if before_cancel['status'] in ('active','completed') and paid>0 and end>0 and paid>latest['paid']:
            if a.get('expiresAt',0)<=int(time.time()) or a.get('paidBy')==sid:
                changes.update(plan=row['tier'],expiresAt=max(end,a.get('expiresAt',0)),paidBy=sid)
            subscription_changes['paid']=paid
        if iris and paid>0:
            changes['trialUsed']=True
        tx.update(ref,subscription_changes)
        tx.update(account,changes)
        return state
    return save(db.transaction())
