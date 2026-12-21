"""Private Firestore account records. All balances use integer units."""
import os, json, time, threading, re
import velona
from datetime import datetime, timedelta, timezone
IST = timezone(timedelta(hours=5, minutes=30))
LIMIT = {'free':1000,'pro':None,'max':None}  # tenths of a weekly point
COST = {'chat':1, 'image-prompt':1, 'generate-image':4}
_lock = threading.Lock()
_db = None

class Denied(Exception):
    pass

PRO_DAILY = 10

def models(plan):
    result={'standard':os.getenv('MPOXEL_FREE_MODEL') or os.getenv('GEMINI_MODEL','gemini-3.5-flash-lite')}
    if plan!='free':
        result['g-little boy']='gemini-3.5-flash-lite'
    if plan in ('pro','max'):
        if velona.configured():
            result['c-fat man']='openai'
        for model in os.getenv('MPOXEL_FUTURE_MODELS','').split(','):
            model=model.strip()
            if re.fullmatch(r'gemini-[a-zA-Z0-9.-]+',model):
                result[model]=model
                if plan=='pro': break
    return result

def owner_candidate(claims):
    owner=os.getenv('MPOXEL_OWNER_EMAIL','').strip().casefold()
    return (bool(owner) and claims.get('email_verified') is True
            and claims.get('firebase',{}).get('sign_in_provider')=='google.com'
            and claims.get('email','').casefold()==owner)

def message_cost(work, prompt_chars, reply_chars):
    # Character counts include generated code and diagrams. Each attachment
    # contributes 500 prompt characters, independent of base64 size.
    units = prompt_chars + reply_chars
    return min(50, 20 + units // 100) if work else min(15, 10 + units // 300)


def update(record, action, data, now, *, admin=False):
    day=datetime.fromtimestamp(now,IST)
    monday=(day-timedelta(days=day.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    week=int(monday.timestamp())
    plan=record.get('plan','free')
    if plan not in LIMIT or record.get('expiresAt',0)<=now:
        plan='free'
    if admin:
        plan='max'
    cap=LIMIT[plan]
    tank={'free':100,'pro':200,'max':None}[plan]
    a={'credits':100,'spent':0,'week':week,'ready':0,'bonus':0,**record}
    if a.get('tankPlan','free') != plan:
        # Existing Pro users keep past consumption and gain the extra capacity.
        previous = a.get('tankPlan')
        a.update(credits=(min(200,a['credits']+100) if plan=='pro' and previous is None else tank or 100), ready=0)
    a['tankPlan']=plan
    if a['week']!=week:
        a.update(week=week,spent=0,credits=tank or 100,ready=0,bonus=0)
    if a['ready'] and now>=a['ready']:
        a.update(credits=tank or 100,ready=0)
    today=day.date().isoformat()
    if plan=='pro' and a.get('openaiDay')!=today:
        a.update(openaiDay=today,openaiUsed=0)
    allowed=models(plan)
    label=data.get('model','standard')
    receipt=None
    if action=='refill':
        if a['credits'] or not a['ready']:
            raise Denied('Instant refill is available only when the tank is empty.')
        if cap is None or cap-a['spent']<=100:
            raise Denied('Instant refill needs more than 10 weekly points.')
        a.update(credits=tank or 100,ready=0,spent=a['spent']+100)
    elif action=='refund':
        if data.get('openaiDay')==today and a.get('openaiDay')==today:
            a['openaiUsed']=max(0,a.get('openaiUsed',0)-1)
        if data['week']==week:
            a['spent']=max(0,a['spent']-data.get('weeklyDebit',data['regular']))
            a['bonus']+=data['extra']
            a['credits']=min(tank or 100,a['credits']+data['regular'])
            if a['credits']: a['ready']=0
    elif action in COST:
        if not isinstance(label,str) or label not in allowed:
            raise Denied('Model unavailable on this plan.')
        limited = plan=='pro' and action=='chat' and label=='c-fat man'
        if limited and a['openaiUsed']>=PRO_DAILY:
            raise Denied('Daily GPT-6 Luna limit reached. Choose Gemini or wait until midnight IST.')
        cost=0 if tank is None else COST[action]
        regular=min(cost,a['credits'],max(0,cap-a['spent']) if cap is not None else cost)
        extra=cost-regular
        if extra>a['bonus']:
            raise Denied('Insufficient credits or weekly points. Check your account.')
        # Reserve the largest possible hourly debit until the stream ends.
        metered = plan == 'free' and action == 'chat' and regular > 0
        work = data.get('work') is True
        hourly = min(a['credits'], 50 if work else 15) if metered else regular
        a['credits']-=hourly
        if cap is not None: a['spent']+=regular
        a['bonus']-=extra
        if not a['credits'] and not a['ready']: a['ready']=now+3600
        receipt=dict(week=week,regular=hourly,weeklyDebit=regular if cap is not None else 0,extra=extra)
        if limited:
            a['openaiUsed']+=1
            receipt['openaiDay']=today
        if metered:
            files = data.get("attachments")
            count = len(files) if isinstance(files, list) else 0
            receipt.update(work=work, promptChars=len(str(data.get("text","")).strip()) + 500 * count)
    remaining=None if cap is None else max(0,cap-a['spent'])/10
    view=dict(openaiRemaining=max(0,PRO_DAILY-a.get('openaiUsed',0)) if plan=='pro' else None,
              openaiReset=int((day+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()) if plan=='pro' else None,
              openaiLimit=PRO_DAILY if plan=='pro' else None,
              monthlyId=a.get('monthlyId',''),monthlyTier=a.get('monthlyTier',''),
              monthlyState=a.get('monthlyState',''),monthlyChecked=a.get('monthlyChecked',0),
              plan=plan,hourlyLimit=tank,credits=a['credits'] if tank else None,bonus=a['bonus'],weekly=remaining,
              limit=None if cap is None else cap//10,reset=week+604800,ready=a['ready'],
              admin=admin,expiresAt=a.get('expiresAt',0) if plan!='free' and not admin else 0,models=list(allowed))
    return a,view,receipt

def database():
    global _db
    import firebase_admin
    from firebase_admin import auth, credentials, firestore
    with _lock:
        if _db is None:
            if not firebase_admin._apps:
                firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ['FIREBASE_ADMIN_JSON'])),
                                              {'projectId':'mpoxel-ai'})
            _db=firestore.client()
    return _db

def identity(header):
    if not header.startswith('Bearer '): raise Denied('Sign in first.')
    from firebase_admin import auth
    database()
    try:
        claims=auth.verify_id_token(header[7:],check_revoked=True)
    except (auth.InvalidIdTokenError,auth.UserDisabledError,auth.UserNotFoundError,ValueError):
        raise Denied('Sign in again.') from None
    if not claims.get('email_verified') or claims.get('firebase',{}).get('sign_in_provider')!='google.com':
        raise Denied('Use a verified Google account.')
    return claims['uid'],owner_candidate(claims)

def is_owner(identity_info):
    # Resolve the exact same UID binding as Chat, including an Iris-first login.
    if not identity_info[1]:
        return False
    view, _ = transact(identity_info, 'account', {})
    return view['admin']


def transact(identity_info,action,data):
    uid,candidate=identity_info
    from firebase_admin import firestore
    ref=_db.collection('mpoxelAccounts').document(uid)
    @firestore.transactional
    def commit(tx):
        old=ref.get(transaction=tx).to_dict() or {}
        admin=False
        if candidate:
            owner=_db.collection('mpoxelPrivate').document('owner')
            binding=owner.get(transaction=tx)
            if not binding.exists:
                tx.create(owner,{'uid':uid})
                admin=True
            else:
                admin=binding.to_dict().get('uid')==uid
        new,view,receipt=update(old,action,data,int(time.time()),admin=admin)
        if old!=new: tx.set(ref,new)
        return view,receipt
    return commit(_db.transaction())
