"""Authenticated Iris endpoints. Only verified account and subscription state decide access."""
import hashlib
import hmac
import os
import re
import secrets
import time

import accounts
import monthly
import iris_ai
import iris_live
import velona

LIMITS = {'free': 30, 'student': 50, 'pro': 100}
TOOLS = {'free': ['talk'], 'student': ['talk', 'notebook'],
         'pro': ['talk', 'notebook', 'research', 'market', 'customers']}
LITE = 'gemini-3.5-flash-lite'
FLASH = 'gemini-3.6-flash'
HELIUM = 'gemini-helium'


def models(plan):
    result = {LITE: 'Gemini 3.5 Flash Lite'}
    if plan == 'free':
        return result
    if velona.configured():
        result['openai'] = 'GPT-6 Luna · Velona'
    result[FLASH] = 'Gemini 3.6 Flash'
    if plan == 'pro':
        result[HELIUM] = 'Gemini Helium'
        for name in os.getenv('MPOXEL_FUTURE_MODELS', '').split(','):
            name = name.strip()
            if re.fullmatch(r'gemini-[a-zA-Z0-9.-]+', name):
                result.setdefault(name, name)
    return result


def describe(a, now, owner=False):
    plan = a.get('plan')
    if plan not in LIMITS or a.get('expiresAt', 0) <= now:
        plan = 'free'
    # Owner access is a view of verified privileges. Never overwrite billing state.
    if owner:
        plan = 'pro'
    free = plan == 'free'
    # Each in-flight response has a short lease, including across worker restarts.
    pending = [v for v in a.get('pending', {}).values()
               if v['time'] > now-180 and v['free'] == free]
    hours = sorted(t for t in a.get('hour', []) if t > now-3600)
    used = (a.get('freeUsed', 0) if free else len(hours)) + len(pending)
    remaining = LIMITS[plan] if owner else max(0, LIMITS[plan] - used)
    releases = [v['time']+180 for v in pending] + ([] if free else [t+3600 for t in hours])
    live_seconds, live_break = iris_live.policy(plan)
    live_next = int(a.get('liveNextAt', 0) or 0)
    if live_next <= now:
        live_next = 0
    return dict(plan=plan, limit=LIMITS[plan], remaining=remaining,
                chatgptReady=velona.configured(), owner=owner, liveVoice=True,
                liveSeconds=live_seconds, liveBreakSeconds=live_break,
                liveNextAt=live_next, liveLocked=plan == 'free' and bool(a.get('liveLocked')),
                nextAt=min(releases) if not remaining and releases else 0,
                trialAvailable=not owner and not a.get('trialUsed', False), trialEnd=0 if owner else a.get('trialEndsAt', 0),
                expiresAt=a.get('expiresAt', 0), monthlyId=a.get('monthlyId', ''),
                monthlyTier=a.get('monthlyTier', ''), monthlyState=a.get('monthlyState', ''),
                models=models(plan), tools=TOOLS[plan],
                languages=['English','Hindi'] + ([] if free else ['Hinglish']),
                memory=not free and a.get('memoryOn', True),
                remembered=len(a.get('memory', [])) if not free else 0)


def transact(db, uid, operation, *, owner=False):
    from firebase_admin import firestore
    ref = monthly.account_ref(db, uid, True)

    @firestore.transactional
    def run(tx):
        a = ref.get(transaction=tx).to_dict() or {}
        now = int(time.time())
        result = operation(a, describe(a, now, owner), now)
        tx.set(ref, a)
        return result
    return run(db.transaction())


def reserve(db, uid, data, rid, *, owner=False):
    def start(a, view, now):
        if data['model'] not in view['models'] or data['language'] not in view['languages']:
            raise accounts.Denied('Choose a model and voice language included in your plan.')
        if data['tool'] not in view['tools']:
            raise accounts.Denied('This tool requires another Iris plan.')
        if data['tool'] != 'talk' and data['model'] != LITE:
            raise accounts.Denied('Iris Workspace uses Gemini 3.5 Flash Lite.')
        if not view['remaining']:
            raise accounts.Denied('No free chats left. Choose a plan to continue.' if view['plan']=='free'
                                  else 'Hourly chat limit reached. See your plan for the next available chat.')
        a['pending'] = {k:v for k,v in a.get('pending', {}).items() if v['time'] > now-180}
        if a['pending']:
            raise accounts.Denied('Wait for the previous reply to finish.')
        a['pending'][rid] = dict(time=now, free=view['plan']=='free',
                                 epoch=a.get('memoryEpoch',0), remember=view['memory'])
        return a.get('memory', []) if view['memory'] else []
    return transact(db, uid, start,owner=owner)


def finish(db, uid, rid, data, answer, *, owner=False):
    def settle(a, view, now):
        ticket = a.get('pending', {}).pop(rid, None)
        if ticket and answer:
            if owner:
                pass  # The verified owner account has complimentary usage.
            elif ticket['free']:
                a['freeUsed'] = a.get('freeUsed', 0)+1
            else:
                a['hour'] = [t for t in a.get('hour', []) if t>now-3600] + [ticket['time']]
            if (ticket['remember'] and view['memory'] and ticket['epoch']==a.get('memoryEpoch',0)
                    and data['tool']!='customers' and data['q']):
                exchange = {'question': data['q'][:600], 'answer': answer[:1000]}
                a['memory'] = (a.get('memory', []) + [exchange])[-12:]
        return describe(a, now, owner)
    return transact(db, uid, settle,owner=owner)


def preferences(db, uid, action, data, *, owner=False):
    def change(a, view, now):
        if action == 'memory':
            if data.get('clear') is True:
                a['memory'] = []
                a['memoryEpoch'] = a.get('memoryEpoch',0)+1
            elif view['plan']!='free' and type(data.get('enabled')) is bool:
                a['memoryOn'] = data['enabled']
                a['memoryEpoch'] = a.get('memoryEpoch',0)+1
            else:
                raise accounts.Denied('Select a paid plan to use memory.')
            return describe(a, now, owner)
        if view['plan']!='pro':
            raise accounts.Denied('Customer management requires Iris Pro.')
        rows = a.setdefault('customers', {})
        if action != 'customers':
            cid = data.get('id', '')
            if not isinstance(cid, str) or (cid and cid not in rows):
                raise accounts.Denied('Refresh your customer list.')
            if action == 'delete-customer':
                if not cid:
                    raise accounts.Denied('Choose a customer.')
                del rows[cid]
            else:
                if not cid and len(rows)>=200:
                    raise accounts.Denied('Your customer list is full.')
                item = {k:str(data.get(k,'')).strip()[:n] for k,n in
                        [('name',100),('contact',160),('status',20),('followUp',10),('notes',600)]}
                if not item['name'] or item['status'] not in ('Lead','Active','Follow up','Closed'):
                    raise accounts.Denied('A name and customer status are required.')
                rows[cid or secrets.token_hex(10)] = item
        return dict(customers=rows)
    return transact(db, uid, change,owner=owner)


def account(db, uid):
    return monthly.account_ref(db, uid, True).get().to_dict() or {}


def billing(db, uid, action, data, *, owner=False):
    a = account(db, uid)
    sid = a.get('monthlyId')
    if action == 'subscribe':
        tier = data.get('product')
        if tier not in ('student','pro') or describe(a,int(time.time()),owner)['plan']!='free':
            raise accounts.Denied('Refresh your membership before subscribing.')
        trial = not a.get('trialUsed', False)
        if data.get('trial') is not trial:
            raise accounts.Denied('Trial eligibility changed. Refresh your membership.')
        if sid:
            state = monthly.sync(db,sid,uid,iris=True)
            if state == 'created' and a.get('monthlyTier') == tier:
                return monthly.checkout(sid,tier,iris=True,trial_end=a.get('scheduledTrialEnd',0))
            raise accounts.Denied('Refresh your membership and manage your existing AutoPay first.')
        return monthly.begin(db,uid,tier,iris=True,expected_trial=trial)
    if not sid or sid!=data.get('subscription_id'):
        raise accounts.Denied('Refresh your membership to check the latest status.')
    if action == 'confirm':
        pid, signature = data.get('payment_id'), data.get('signature')
        if not (isinstance(pid,str) and re.fullmatch('pay_[a-zA-Z0-9]+',pid)
                and isinstance(signature,str) and re.fullmatch('[a-f0-9]{64}', signature)):
            raise accounts.Denied('Invalid checkout receipt.')
        expected = hmac.new(os.environ['RAZORPAY_KEY_SECRET'].strip().encode(),
                            (pid+'|'+sid).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise accounts.Denied('Could not verify the receipt. Check your plan before retrying.')
    monthly.sync(db,sid,uid,cancel=action=='cancel',iris=True)
    return describe(account(db,uid),int(time.time()),owner)


def handle(uid, action, data, ready, slots, *, owner=False, chat_messages=None, plain=False):
    try:
        db = accounts.database()
        if action == 'account':
            a = account(db,uid)
            sync_failed = False
            if (ready and a.get('monthlyId') and (data.get('refresh') is True or
                    (a.get('expiresAt',0)<=time.time() and time.time()-a.get('monthlyChecked',0)>60))):
                try:
                    monthly.sync(db,a['monthlyId'],uid,iris=True)
                    a = account(db,uid)
                except Exception:
                    sync_failed = True
            return 200, dict(describe(a,int(time.time()),owner), billingReady=ready, syncFailed=sync_failed)
        if action in ('subscribe','confirm','cancel'):
            if not ready:
                return 503, dict(error='Razorpay is unavailable. Please try later.')
            try:
                return 200, billing(db,uid,action,data,owner=owner)
            except accounts.Denied:
                raise
            except Exception:
                return 502, dict(error='Razorpay could not confirm this action. Refresh your plan before retrying.')
        if action in ('memory','customers','save-customer','delete-customer'):
            return 200, preferences(db,uid,action,data,owner=owner)
        if action in ('live-start', 'live-begin', 'live-turn', 'live-end'):
            try:
                return 200, iris_live.handle(db,uid,action,data,owner=owner,
                                             transact=transact,describe=describe)
            except iris_live.Failure as err:
                return err.status, dict(error=str(err))
        if action != 'chat':
            return 404, dict(error='Unknown Iris action.')
        try:
            data = iris_ai.validate(data)
            if chat_messages is not None:
                data['messages'] = chat_messages
            if data['model'] == 'openai' and not velona.configured():
                return 503, dict(error='GPT-6 Luna is unavailable. Select Gemini or contact support.')
        except ValueError as err:
            return 400, dict(error=str(err))
        if not slots.acquire(timeout=5):
            return 503, dict(error='Iris is busy. Please try again shortly.')
        try:
            rid = secrets.token_hex(12)
            memory = reserve(db,uid,data,rid,owner=owner)
            answer = None
            try:
                if plain and data['model']=='openai':
                    result = dict(answer=velona.complete('iris', chat_messages))
                else:
                    result = iris_ai.reply(data, memory)
                answer = result['answer']
            except velona.Failure as err:
                return err.status, dict(error=str(err))
            except iris_ai.Unavailable as err:
                return err.code, dict(error=str(err))
            finally:
                view = finish(db,uid,rid,data,answer,owner=owner)
            if plain:
                return 200, dict(reply=answer)
            if chat_messages is not None:
                result['reply'] = result.pop('answer')
            return 200, dict(result, account=view)
        finally:
            slots.release()
    except accounts.Denied as err:
        return 403, dict(error=str(err))
    except Exception:
        return 503, dict(error='Iris could not complete this request. Refresh your account and try again.')
