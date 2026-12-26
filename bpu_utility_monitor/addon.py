"""Home Assistant app: ingress-only UI, user-directed login, optional saved sign-in, CSV sync and MQTT bridge."""
from __future__ import annotations
import datetime as dt
import hashlib
import html
import json
import logging
import os
import pwd
import queue
import re
import secrets
import signal
import threading
import time
import urllib.request
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from monitor import connect, summarize, main as monitor_main
from rates import rate_worker, price_summary
from portal_sync import ORIGIN, HOME, sync_once, atomic_write, safe_browser_env
from authenticator import Authenticator, BadSecret, MAX_PICTURE, parse, read_qr

LOG = logging.getLogger('bpu.app')
MAX_UPLOAD = 20 * 1024 * 1024
DEFAULTS = dict(automatic_sync=True,automatic_rates=True,sync_hours=1,lookback_days=7,mqtt_host='',mqtt_port=1883,
                mqtt_username='',mqtt_password='',mqtt_tls=False,mqtt_discovery_prefix='homeassistant',
                node_id='bpu_utility_monitor',electricity_meter='',water_meter='',include_service_charges=True)


def mqtt_settings(options):
    manual = options.get('mqtt_host','')
    if manual:
        return dict(host=manual,port=int(options.get('mqtt_port',1883)),username=options.get('mqtt_username',''),
                    password=options.get('mqtt_password',''),ssl=bool(options.get('mqtt_tls',False)))
    token = os.environ.get('SUPERVISOR_TOKEN','')
    if not token: return {}
    try:
        req=urllib.request.Request('http://supervisor/services/mqtt',headers={'Authorization':f'Bearer {token}'})
        # Do not follow redirects with a Supervisor credential.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs): return None
        opener=urllib.request.build_opener(NoRedirect)
        with opener.open(req,timeout=10) as res:
            result=json.load(res)
        data=result.get('data',{})
        if result.get('result')=='ok' and data.get('host'):return data
    except Exception as exc:
        LOG.warning('MQTT auto-discovery unavailable: %s',type(exc).__name__)
    return {}


def configure(options, store, inbox):
    settings = mqtt_settings(options)
    env={'BPU_DATA_DIR':str(store),'BPU_INBOX_DIR':str(inbox),'SCAN_SECONDS':'30',
         'BPU_NODE_ID':options['node_id'],'MQTT_DISCOVERY_PREFIX':options['mqtt_discovery_prefix'],
         'MQTT_HOST':settings.get('host',''),'MQTT_PORT':str(settings.get('port',1883)),
         'MQTT_USERNAME':settings.get('username') or '', 'MQTT_PASSWORD':settings.get('password') or '',
         'MQTT_TLS':'true' if settings.get('ssl') else 'false',
         'BPU_PORTAL_ELECTRIC_METER':options.get('electricity_meter',''),
         'BPU_PORTAL_WATER_METER':options.get('water_meter',''),
         'BPU_ELECTRIC_METER':options.get('electricity_meter',''),
         'BPU_WATER_METER':options.get('water_meter',''),
         'BPU_INCLUDE_SERVICE':'true' if options.get('include_service_charges',True) else 'false'}
    os.environ.update({k:str(v) for k,v in env.items()})
    # The statistics writer keeps the token in memory only; it talks to Home Assistant, never to BPU.
    import ha_stats
    ha_stats.TOKEN = os.environ.get('SUPERVISOR_TOKEN','')
    # Browser processes must never receive the Supervisor API token.
    os.environ.pop('SUPERVISOR_TOKEN',None)
    os.environ.pop('HASSIO_TOKEN',None)
    return bool(settings.get('host'))


def supported_origin(url):
    u=urlsplit(url)
    return u.scheme=='https' and u.netloc=='account.jamestownnybpu.gov'


# Refusals that say nothing about the password. The first is the portal's own wording for a network failure.
TEMPORARY=re.compile(r'could not reach|try again (later|in)|temporar|unavailable|maintenance|timed? ?out|server error|gateway|<html',re.I)


class SavedLogin:
    """The BPU email and password, kept only when the user ticks "Keep me signed in".

    BPU ends every session about 8 hours after sign-in. With a saved sign-in the app can
    sign in again by itself. When BPU asks for a code it can only answer with one from the
    user's own authenticator secret, if the user gave it. Without that, or when BPU refuses
    the code or the password twice, automatic sign-in pauses until the user acts. An outage,
    a slow portal or any other temporary trouble never pauses it.
    The file is readable only by the app's own user, inside the app's private /data.
    """
    def __init__(self,path): self.path=path
    def _read(self):
        try:
            value=json.loads(self.path.read_text())
            return value if isinstance(value,dict) and value.get('email') and value.get('password') else None
        except (OSError,ValueError): return None
    def _write(self,value):
        atomic_write(self.path,json.dumps(value).encode())
        try: os.chmod(self.path,0o600)
        except OSError: pass
    def save(self,email,password): self._write({'email':email,'password':password,'paused':''})
    def pause(self,reason):
        value=self._read()
        if value: value['paused']=reason; self._write(value)
    def resume(self): self.pause('')
    def forget(self): self.path.unlink(missing_ok=True)
    @property
    def present(self): return self._read() is not None
    @property
    def paused(self): return (self._read() or {}).get('paused','')
    def usable(self):
        value=self._read()
        return (value['email'],value['password']) if value and value.get('paused') not in ('code','password') else None


def notify_ha(message):
    """Show (or with None, clear) one notification in Home Assistant. Best effort."""
    import ha_stats
    if not ha_stats.TOKEN: return False
    service='create' if message else 'dismiss'
    body={'notification_id':'bpu_sign_in'}
    if message: body.update(title='BPU needs you to sign in',message=message)
    try:
        req=urllib.request.Request(f'http://supervisor/core/api/services/persistent_notification/{service}',
                                   data=json.dumps(body).encode(),
                                   headers={'Authorization':f'Bearer {ha_stats.TOKEN}','Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=10): return True
    except Exception as exc:
        LOG.warning('Could not reach Home Assistant notifications: %s',type(exc).__name__)
        return False


class SignInUnclear(RuntimeError):
    """BPU neither accepted nor refused the sign-in, for example because it was slow or down."""


class LoginFlow:
    """All browser operations run on a single worker thread. Never stores passwords or codes."""
    def __init__(self, auth_file):
        self.auth_file=auth_file
        self.pw=self.browser=self.context=self.page=None
        self.started=0
    def close(self):
        for obj,method in [(self.browser,'close'),(self.pw,'stop')]:
            try:
                if obj is not None: getattr(obj,method)()
            except Exception: pass
        self.pw=self.browser=self.context=self.page=None
    def _origin(self):
        if self.page is None or not supported_origin(self.page.url): raise RuntimeError('Unexpected sign-in origin')
    def _save(self):
        self._origin()
        if not urlsplit(self.page.url).path.startswith('/customer/'):
            raise RuntimeError('Customer session not confirmed')
        state=self.context.storage_state(indexed_db=True)
        atomic_write(self.auth_file,json.dumps(state).encode())
        try: os.chmod(self.auth_file,0o600)
        except OSError: pass
        self.close()
        return 'authorized'
    def _result(self):
        self._origin()
        path=urlsplit(self.page.url).path
        if path.startswith('/customer/'): return self._save()
        if path=='/mfa-check':
            self._code_box()
            self.started=time.monotonic()
            return 'mfa_required'
        self.close()
        return 'login_failed'
    def _code_box(self):
        """The box for the code. BPU's page for authenticator codes may name it differently."""
        known=self.page.locator('#confirmationNumber')
        other=self.page.locator('input:visible:not([type=hidden]):not([type=password]):not([type=checkbox]):not([type=radio]):not([type=submit]):not([type=button])')
        end=time.monotonic()+15
        while time.monotonic()<end:
            if known.count()==1 and known.is_visible(): return known
            if not known.count() and other.count()==1: return other
            self.page.wait_for_timeout(250)
        raise SignInUnclear('BPU shows a verification page this app does not know')
    def texted(self):
        """Whether BPU sent this code to a phone, so a code made here can't be the right one."""
        try: return self.page.get_by_role('button',name=re.compile('resend',re.I)).first.is_visible()
        except Exception: return False
    def _wait_for_answer(self):
        """Wait until BPU opens the account, asks for a code, or shows why it refused."""
        end=time.monotonic()+40
        while time.monotonic()<end:
            path=urlsplit(self.page.url).path
            if supported_origin(self.page.url) and (path.startswith('/customer/') or path=='/mfa-check'): return self._result()
            try:
                alert=self.page.locator('#messagespan .alert-danger').first
                refusal=alert.inner_text(timeout=1000).strip() if alert.count() else ''
            except Exception: refusal=''   # the page is just changing
            if refusal:
                self.close()
                if TEMPORARY.search(refusal): raise SignInUnclear('BPU could not handle the sign-in just now')
                return 'login_failed'
            self.page.wait_for_timeout(300)
        self.close()
        raise SignInUnclear('BPU did not answer the sign-in in time')
    def login(self,email,password):
        from playwright.sync_api import sync_playwright
        self.close()
        self.pw=sync_playwright().start()
        self.browser=self.pw.chromium.launch(headless=True,env=safe_browser_env())
        # Start from the saved browser state, so a device BPU already remembers stays remembered.
        try:
            if not self.auth_file.is_file(): raise FileNotFoundError
            self.context=self.browser.new_context(storage_state=str(self.auth_file),timezone_id='America/New_York')
        except Exception:
            self.context=self.browser.new_context(timezone_id='America/New_York')
        self.page=self.context.new_page()
        self.page.goto(HOME,wait_until='domcontentloaded',timeout=45000)
        self._origin()
        if urlsplit(self.page.url).path.startswith('/customer/'): return self._save()
        if urlsplit(self.page.url).path!='/login': raise RuntimeError('Unsupported login challenge')
        self.page.get_by_label('Email',exact=True).fill(email,timeout=15000)
        self.page.get_by_label('Password',exact=True).fill(password,timeout=15000)
        self.page.get_by_role('button',name='Sign in',exact=True).click(timeout=15000)
        return self._wait_for_answer()
    def _remember_device(self):
        """Tick BPU's own "remember this device" box, if the verification page has one."""
        try:
            box=self.page.get_by_role('checkbox',name=re.compile(r'remember|trust',re.I))
            if box.count()==1:
                box.check(timeout=5000)
                LOG.info('BPU was asked to remember this device')
        except Exception: pass
    def verify(self,code,remember=False):
        from playwright.sync_api import TimeoutError as PWTimeout
        self._origin()
        if urlsplit(self.page.url).path!='/mfa-check': raise RuntimeError('Verification page not active')
        self._code_box().fill(code,timeout=10000)
        if remember: self._remember_device()
        press=self.page.get_by_role('button',name='Verify',exact=True)
        if press.count()!=1: press=self.page.get_by_role('button',name=re.compile(r'^\s*(verify|continue|submit|sign in)\b',re.I)).first
        press.click(timeout=10000)
        try:self.page.wait_for_url(re.compile(r'^https://account\.jamestownnybpu\.gov/customer/'),timeout=12000)
        except PWTimeout: pass
        return self._result()
    def resend(self):
        self._origin()
        if urlsplit(self.page.url).path!='/mfa-check': raise RuntimeError('Verification page not active')
        self.page.get_by_role('button',name='Resend 2-step verification code',exact=True).click(timeout=10000)
        self.page.get_by_text('Another code has been sent.',exact=False).first.wait_for(state='visible',timeout=10000)
        self.started=time.monotonic()
        return 'mfa_required'


class Controller:
    def __init__(self,opts,store,inbox,auth_file,stop):
        self.opts,self.store,self.inbox,self.auth_file,self.stop=opts,store,inbox,auth_file,stop
        self.state_file=store/'portal-status.json'
        self.jobs=queue.Queue(maxsize=1)
        self.lock=threading.Lock()
        self.busy=False
        self.saved=SavedLogin(auth_file.parent/'bpu-login.json')
        self.codes=Authenticator(auth_file.parent/'bpu-authenticator.json')
        self.phase='authorized' if auth_file.is_file() else 'login_required'
        self.message='Saved session is available. Synchronization has not run yet.' if auth_file.is_file() else 'Connect your BPU account to start automatic synchronization.'
        self.next_sync=time.monotonic() if self._can_sync() else float('inf')
        self.flow=LoginFlow(auth_file)
        self.pending=None      # (email, password) waiting for the user's verification code
        self.auto_errors=0     # sign-ins in a row that BPU did not answer
        self.retry_wait=3600
        self.refusals=0        # sign-ins in a row that BPU refused
        if not auth_file.is_file():
            prior=read_status(self.state_file);prior['status']='login_required'
            atomic_write(self.state_file,json.dumps(prior).encode())
    def _can_sync(self):
        """A saved session, or a saved sign-in to make a new one with."""
        return self.auth_file.is_file() or self.saved.usable() is not None
    def snapshot(self):
        with self.lock: return {'phase':self.phase,'message':self.message,'busy':self.busy}
    def submit(self,action,payload=()):
        with self.lock:
            if self.busy: return False
            if action in ('verify','resend') and self.phase!='mfa_required': return False
            if action=='sync' and (not self._can_sync() or self.phase=='mfa_required'): return False
            if action=='retry' and (not self.saved.present or self.phase=='mfa_required'): return False
            self.busy=True
            self.jobs.put_nowait((action,payload))
            return True
    def update(self,phase,message):
        with self.lock:
            self.phase,self.message=phase,message
    def _lookback(self):
        """Usual window, or longer after a gap, so days missed while signed out are filled in."""
        usual=int(self.opts['lookback_days'])
        try:
            last=dt.datetime.fromisoformat(read_status(self.state_file)['last_success'])
            gap=(dt.datetime.now(dt.UTC)-last).days+3
        except (KeyError,ValueError,TypeError): gap=0
        return max(1,min(31,max(usual,gap)))
    def _own_code(self):
        """BPU asks for a code, and the user gave this app the secret that makes it.

        At most two tries, never with the same code, so the account can't get locked. Only one if
        BPU seems to have texted a code. Leaves the page open, so the user can still type one.
        """
        self.update('signing_in','BPU asked for a code. The app is making it.')
        result,used,texted='mfa_required',None,self.flow.texted()
        try:
            for _ in range(1 if texted else 2):
                code=self.codes.fresh(used,self.stop)
                if not code: break
                result=self.flow.verify(code,remember=True);used=code
                if result!='mfa_required': break
        except Exception as exc:
            raise SignInUnclear(f'The code page did not answer ({type(exc).__name__})') from None
        finally: code=used=None
        if result=='authorized':
            self.codes.confirm()
            LOG.info('BPU accepted the code from the authenticator secret')
            return result
        LOG.warning('BPU did not accept the code from the authenticator secret%s','. BPU seems to send codes by text message' if texted else '')
        return 'mfa_required' if result=='mfa_required' else 'code_refused'
    def _code_problem(self):
        return ('BPU did not accept the code from your authenticator secret. In your BPU profile, check that codes come from the authenticator app and not by text message. '
                'If you set it up again there, give this app the new secret.')
    def _auto_sign_in(self):
        """One automatic sign-in with the saved details. Returns None when there is nothing to try."""
        creds=self.saved.usable()
        if not creds: return None
        self.update('signing_in','The BPU session ended. Signing in again automatically.')
        try:
            result=self.flow.login(*creds)
            if result=='mfa_required' and self.codes.present: result=self._own_code()
        except Exception as exc:
            self.flow.close()
            self.auto_errors+=1
            # Before the password was sent a quick new try is harmless. After that, take it slowly.
            self.retry_wait=3600 if isinstance(exc,SignInUnclear) else {1:600,2:1800}.get(self.auto_errors,3600)
            LOG.warning('Automatic BPU sign-in did not finish: %s. It will be tried again.',type(exc).__name__)
            if self.auto_errors==6: notify_ha('BPU has not answered for several hours, so usage is not updating. The app keeps trying, you do not have to do anything.')
            return 'retry'
        finally: creds=None
        self.auto_errors=0
        if result=='login_failed' and not self.refusals:
            self.refusals=1;self.retry_wait=3600      # one refusal can be a hiccup, two are not. More could lock the account.
            LOG.warning('BPU refused the automatic sign-in. It will be tried once more in an hour.')
            return 'retry'
        self.refusals=0
        if result=='authorized':
            notify_ha(None)
            LOG.info('Signed in to BPU again automatically')
            return result
        if result in ('mfa_required','code_refused') and self.codes.present:
            self.saved.pause('code')
            self.update('mfa_required' if result=='mfa_required' else 'login_required',self._code_problem())
            notify_ha('Syncing is paused. '+self._code_problem())
        elif result=='mfa_required':
            self.saved.pause('code')
            self.update('mfa_required','BPU asked for a verification code during automatic sign-in. Enter the newest code below, or start a new sign-in later.')
            notify_ha('BPU asked for a verification code, so syncing is paused. Open BPU Utilities and enter it. There you can also let the app make these codes itself.')
        else:
            self.saved.pause('password')
            self.update('login_required','BPU did not accept the saved sign-in, so automatic sign-in is paused. Sign in again below.')
            notify_ha('BPU did not accept the saved email and password, so syncing is paused. Open BPU Utilities and sign in.')
        LOG.warning('Automatic BPU sign-in paused (%s)',result)
        return result
    def _signed_in(self):
        """A sign-in the user made succeeded: keep or drop the saved details, as they chose."""
        if self.pending: self.saved.save(*self.pending)
        self.pending=None;self.auto_errors=self.refusals=0
        self.next_sync=time.monotonic()
        notify_ha(None)
    def _do_sync(self):
        self.update('syncing','Fetching the portal’s electricity and water exports.')
        lookback=self._lookback()
        result=sync_once(self.auth_file,self.inbox,self.state_file,lookback)
        if result=='login_required':
            again=self._auto_sign_in()
            if again=='authorized':
                self.update('syncing','Signed in again automatically. Fetching the portal’s exports.')
                result=sync_once(self.auth_file,self.inbox,self.state_file,lookback)
            elif again=='retry':
                wait=self.retry_wait
                self.update('login_required',f'Automatic sign-in did not work just now. It will be tried again in {wait//60} minutes.')
                self.next_sync=time.monotonic()+wait
                return
            elif again:
                self.next_sync=float('inf')
                return
        if result=='ok': self.update('authorized','Both exports were retrieved. The importer will process them shortly.')
        elif result=='login_required': self.update('login_required','Your BPU sign-in has expired. Sign in again below; automatic syncing is paused until you do.')
        else:
            services=read_status(self.state_file).get('services',{})
            ok=[k for k,v in services.items() if v.get('status')=='ok']
            failed=[f"{k} (while {v.get('stage','syncing')})" for k,v in services.items() if v.get('status')=='error']
            detail='; '.join(failed) or 'the portal'
            kept=f" {' and '.join(ok).capitalize()} still synced." if ok else ''
            self.update('error',f'Export failed for {detail}.{kept} It will try again at the next scheduled sync. Details and a screenshot are under Synchronization.')
        self.next_sync=float('inf') if result=='login_required' else time.monotonic()+max(3600,int(self.opts['sync_hours'])*3600)
    def run(self):
        try:
            while not self.stop.is_set():
                try: action,payload=self.jobs.get(timeout=1)
                except queue.Empty:
                    with self.lock:
                        can_auto=(not self.busy and self.opts['automatic_sync'] and self.phase!='mfa_required' and time.monotonic()>=self.next_sync and self._can_sync())
                        if can_auto:self.busy=True
                    if can_auto: action,payload='sync',()
                    elif self.phase=='mfa_required' and self.flow.started and time.monotonic()-self.flow.started>600:
                        self.flow.close();self.pending=None;self.update('login_required','Verification expired. Start a new sign-in.')
                        continue
                    else: continue
                try:
                    if action=='login':
                        self.next_sync=float('inf')
                        self.update('signing_in','Contacting BPU. Complete verification when prompted.')
                        email,password,keep=payload
                        if keep: self.pending=(email,password)
                        else: self.pending=None;self.saved.forget()
                        try:
                            result=self.flow.login(email,password)
                            if result=='mfa_required' and self.codes.present: result=self._own_code()
                        finally: payload=();email=password=None
                        if result in ('login_failed','code_refused'): self.pending=None
                        self.update(result,{'authorized':'BPU session was authorized.','mfa_required':'BPU requested phone verification. Enter the newest code below.','login_failed':'The portal did not accept sign-in. Check your details and try manually.','code_refused':''}[result])
                        if result=='code_refused' or (result=='mfa_required' and self.codes.present): self.update('mfa_required' if result=='mfa_required' else 'login_required',self._code_problem())
                        if result=='authorized': self._signed_in()
                    elif action=='verify':
                        # A code asked for during automatic sign-in belongs to the details already saved.
                        if self.pending is None and self.saved.paused=='code':
                            value=self.saved._read();self.pending=(value['email'],value['password'])
                        try: result=self.flow.verify(*payload,remember=self.pending is not None)
                        finally: payload=()
                        self.update(result,'BPU session was authorized.' if result=='authorized' else 'Verification is still required. If rejected, request a new code.')
                        if result=='authorized': self._signed_in()
                    elif action=='forget':
                        self.saved.forget();self.pending=None
                        phase=self.phase
                        self.update(phase,'The saved BPU email and password were deleted from this app.')
                    elif action=='authenticator':
                        self.codes.save(payload[0]);payload=()
                        if self.phase=='mfa_required': self.flow.close();self.pending=None
                        self.update('authorized' if self.phase=='authorized' else 'login_required','The authenticator secret is saved. If BPU still asks for a code to finish the set-up there, use the one below.')
                    elif action=='authenticator_forget':
                        self.codes.forget()
                        self.update(self.phase,'The authenticator secret was deleted from this app. BPU still asks for a code until you change that in your BPU profile.')
                    elif action=='resend':
                        self.flow.resend(); self.update('mfa_required','BPU confirmed a new verification code was sent.')
                    elif action=='retry':
                        self.saved.resume();self.refusals=0;notify_ha(None)
                        self._do_sync()
                    elif action=='sync': self._do_sync()
                    elif action=='clear':
                        self.flow.close(); self.auth_file.unlink(missing_ok=True)
                        self.saved.forget();self.pending=None
                        self.next_sync=float('inf')
                        self.update('login_required','Local session cleared. This does not revoke a session on BPU’s server.')
                        prior=read_status(self.state_file);prior['status']='login_required'
                        atomic_write(self.state_file,json.dumps(prior).encode())
                    elif action=='cancel':
                        self.flow.close(); self.pending=None; self.update('login_required','Login cancelled. No new session saved.')
                except Exception as exc:
                    self.flow.close();self.pending=None
                    LOG.warning('User-directed portal action ended: %s',type(exc).__name__)
                    self.update('error','The portal action stopped. No restriction was bypassed; try a new sign-in or manual import.')
                    # A scheduled sync must survive anything unexpected. Only what the user does by hand stops here.
                    self.next_sync=time.monotonic()+3600 if self.saved.usable() or action=='sync' else float('inf')
                finally:
                    payload=()
                    with self.lock:self.busy=False
        finally:self.flow.close()


def read_status(path):
    try:
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):return {}


def read_summaries(store):
    if not (store/'bpu.sqlite3').is_file():return None,None
    try:
        # UI is strictly read-only. SQLite opens with read-only mode, no migrations here.
        import sqlite3
        db=sqlite3.connect(f'file:{store/"bpu.sqlite3"}?mode=ro',uri=True,timeout=3)
        db.row_factory=sqlite3.Row
        try:
            electric=summarize(db,'kWh');water=summarize(db,'CCF') or summarize(db,'gal')
            return electric,water
        finally:db.close()
    except Exception:return None,None


def escape(v):return html.escape(str(v),quote=True)
def fmt(v,unit=''):return '—' if v is None else f'{v:,.2f} {unit}'.rstrip()


def code_panel(codes,state,busy,has_login,hidden,button,show_code):
    """How the app gets past BPU's code: with a secret of the user's own, or not at all."""
    spaced=lambda code:f'{code[:len(code)//2]} {code[len(code)//2:]}'
    shown=codes.show()
    if not shown:
        return f'''<details class="space" {"open" if state['phase']=='mfa_required' else ""}><summary>Let the app make the codes (optional)</summary>
<p class="muted space">For BPU accounts that use an <b>authenticator app</b> for their codes. The app then signs in by itself, with the code on.</p>
<ol class="muted"><li>On account.jamestownnybpu.gov, open your profile, set up Multi-Factor Authentication and choose <b>Authenticator App</b>. If you get codes by text message now, turn that off first.</li><li>BPU shows a QR code. Scan it with your own authenticator too, so you can always sign in yourself.</li><li>Take a screenshot of the QR code and choose it here, or paste the secret.</li><li>Type the code that this page then shows at BPU, and keep the recovery code BPU gives you.</li></ol>
<form method="post" action="./authenticator" enctype="multipart/form-data" class="stack">{hidden()}<label>Screenshot of the QR code<input type="file" name="qr" accept="image/png,image/jpeg,image/webp"></label><label>Or the secret<input type="password" name="secret" autocomplete="off" autocapitalize="none" spellcheck="false" maxlength="1000"></label><button class="secondary" {"disabled" if busy else ""}>Save</button></form>
<p class="muted space">The secret stays in this app's private storage, outside of backups. The picture isn't kept.</p></details>'''
    now,left,after=shown
    code=f'<p class="code">{escape(spaced(now))}</p><p class="muted">Good for {left} more seconds. After that: {escape(spaced(after))}</p>' if show_code or not codes.works else ''
    if codes.works: text='<p class="muted space">Authenticator codes: On. The app makes them itself.</p>'
    else:
        step='press <b>Try automatic sign-in again</b> or sign in above' if has_login else 'sign in above'
        text=f'<p class="space"><b>Authenticator secret saved.</b> Does BPU ask for a code to finish the set-up? Type this one. Then {step}.</p>'
    show='' if code else button('code','Show code',disabled=busy)
    return f'{text}{code}<div class="actions">{show}{button("authenticator_forget","Remove authenticator secret",disabled=busy)}</div>'


def view(controller,mqtt_ready,csrf,notice='',show_code=False):
    state=controller.snapshot(); status=read_status(controller.state_file);electric,water=read_summaries(controller.store)
    prices=price_summary(controller.store/'rates.json')
    elec=electric or {}; wat=water or {}; has_session=controller.auth_file.is_file();busy=state['busy']
    def hidden():return f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
    def button(path,label,cls='secondary',disabled=False):return f'<form method="post" action="./{path}">{hidden()}<button class="{cls}" {"disabled" if disabled else ""}>{escape(label)}</button></form>'
    def graph(values,unit):
        if not values:return '<p class="muted">No readings imported yet.</p>'
        latest=list(sorted(values.items()))[-7:];max_val=max(v for _,v in latest) or 1
        return '<div class="chart">'+''.join(f'<div class="bar-row"><span>{escape(day[5:])}</span><div class="track"><div class="bar" style="width:{max(0,min(100,value/max_val*100)):.2f}%"></div></div><b>{escape(fmt(value,unit))}</b></div>' for day,value in latest)+'</div>'
    def hourly_graph(values,unit):
        if not values:return '<p class="muted">No hourly readings available yet.</p>'
        items=list(sorted(values.items()))[-24:]
        max_val=max(v for _,v in items) or 1
        return '<div class="chart hourly-chart">'+''.join(
            f'<div class="bar-row hour-row"><span>{escape(stamp[5:10]+" "+stamp[11:16])}</span><div class="track"><div class="bar" style="width:{max(0,min(100,value/max_val*100)):.2f}%"></div></div><b>{escape(fmt(value,unit))}</b></div>'
            for stamp,value in items)+'</div>'
    def freshness(data):
        timestamp=data.get('latest_interval_time')
        age=data.get('latest_interval_age_hours')
        date=data.get('today_date','—')
        count=data.get('today_hour_count',0)
        return f'<p class="muted space">Today ({escape(date)}): {escape(count)} hourly readings received.</p><p class="muted">Last reported hour: {escape(timestamp[:16].replace("T"," ") if timestamp else "—")} ET · {escape(fmt(age,"h old"))}</p><p>{escape(data.get("reading_freshness","No hourly readings"))}</p>'
    def export_info(kind):
        info=status.get('services',{}).get(kind,{})
        if info.get('status')=='ok':
            return f'{info.get("today_rows","—")} rows today; latest {str(info.get("latest_reading","—"))[:16].replace("T"," ")}'
        if info.get('status')=='error':
            last=str(info.get('last_success') or '')[:16].replace('T',' ')
            return f'Failed while {info.get("stage","syncing")}: {info.get("reason","unknown error")}'+(f' · last success {last} UTC' if last else '')
        return info.get('status','Not checked').replace('_',' ')
    def screenshots():
        found=[k for k in ('electricity','water') if (controller.store/'debug'/f'{k}.png').is_file()]
        if not found:return ''
        links=' · '.join(f'<a href="./debug/{k}.png" target="_blank" rel="noopener">{k}</a>' for k in found)
        return f'<p class="muted">Troubleshooting screenshot of the page when the export failed: {links}</p>'
    if state['phase']=='mfa_required':
        auth=f'''<form method="post" action="./verify" class="stack">{hidden()}<label>Verification code<input name="code" type="text" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{{6}}" maxlength="6" required></label><button class="primary" {"disabled" if busy else ""}>Verify code</button></form><div class="actions">{button('resend','Resend code',disabled=busy)}{button('cancel','Cancel sign-in',disabled=busy)}</div>'''
    elif busy:
        auth='<p>Working… Refresh to check the result.</p>'
    elif has_session and state['phase']=='authorized':
        auth='<p class="notice">A local authorized session is present. Use Sync now to validate it, or clear it to connect again.</p>'
    else:
        auth=f'''<form method="post" action="./login" class="stack">{hidden()}<label>BPU email<input type="email" name="email" autocomplete="username" maxlength="254" required></label><label>BPU password<input type="password" name="password" autocomplete="current-password" maxlength="1024" required></label><label class="check"><input type="checkbox" name="keep" value="yes" checked> Keep me signed in</label><p class="muted">BPU ends each session after about 8 hours. With this on, your email and password are saved in this app's private storage, and it signs in again by itself.</p><details><summary>Or turn the code off at BPU</summary><p class="muted space">The code is a setting of your BPU account. On account.jamestownnybpu.gov, open your profile, choose <b>Disable Multi-Factor Authentication</b> and confirm it with one last code. After that your password alone opens your BPU account, so use one you use nowhere else.</p></details><button class="primary">{'Sign in again' if has_session else 'Connect BPU account'}</button></form>'''
    saved=getattr(controller,'saved',None)
    if saved is not None and saved.present:
        reason={'':'On.','code':'Paused: BPU asked for a code.','password':'Paused: BPU did not accept the saved password.'}.get(saved.paused,'Paused.')
        again=button("retry","Try automatic sign-in again",disabled=busy) if saved.paused and state['phase']!='mfa_required' else ''
        auth+=f'<p class="muted space">Automatic sign-in: {reason}</p><div class="actions">{again}{button("forget","Forget saved sign-in",disabled=busy)}</div>'
    codes=getattr(controller,'codes',None)
    if codes is not None: auth+=code_panel(codes,state,busy,saved is not None and saved.present,hidden,button,show_code)
    notice_html=f'<p class="notice" role="status">{escape(notice)}</p>' if notice else ''
    return f'''<!doctype html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>BPU Utility Monitor</title><style>
:root{{color-scheme:light dark;--bg:#f4f7fa;--card:#fff;--text:#152631;--muted:#627382;--line:#dbe4eb;--accent:#087ea4;--soft:#e3f4fa;--shadow:0 8px 30px #1526310b}}@media(prefers-color-scheme:dark){{:root{{--bg:#111a21;--card:#18252e;--text:#eef5f7;--muted:#a2b5c0;--line:#344651;--accent:#53c4e5;--soft:#1d3744;--shadow:none}}}}*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif}}main{{max-width:1100px;margin:auto;padding:24px}}header{{display:flex;justify-content:space-between;align-items:center;gap:16px;margin:0 0 22px}}h1{{font-size:clamp(25px,4vw,36px);letter-spacing:-1.2px;margin:0}}h2{{font-size:19px;margin:0 0 13px}}p{{margin:0 0 10px}}.muted{{color:var(--muted)}}.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}}.card{{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:21px;box-shadow:var(--shadow);min-width:0}}.metrics{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}.metric{{background:var(--soft);border-radius:12px;padding:12px}}.metric small{{color:var(--muted);display:block}}.metric strong{{font-size:clamp(17px,3vw,25px);letter-spacing:-.5px;overflow-wrap:anywhere}}.chart{{display:grid;gap:9px;margin-top:17px}}.bar-row{{display:grid;grid-template-columns:45px minmax(18px,1fr) 110px;gap:9px;align-items:center;font-size:12px}}.bar-row b{{text-align:right}}.track{{height:12px;border-radius:8px;background:var(--line);overflow:hidden}}.bar{{height:100%;background:var(--accent);border-radius:8px}}.water .bar{{background:#4ea7c8}}.hourly-chart{{max-height:380px;overflow:auto}}.hour-row{{grid-template-columns:90px minmax(18px,1fr) 100px}}details{{margin-top:15px}}summary{{cursor:pointer;font-weight:600}}.stack{{display:grid;gap:12px}}label{{display:block;font-weight:600}}input{{display:block;width:100%;margin-top:4px;padding:10px 11px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text);font:inherit}}button,a.refresh{{border-radius:9px;padding:10px 14px;border:1px solid var(--line);font:600 14px system-ui;cursor:pointer;color:var(--text);background:var(--bg);text-decoration:none;display:inline-block}}button.primary{{background:#087ea4;color:white;border-color:#087ea4}}button:disabled{{opacity:.55;cursor:not-allowed}}.actions{{display:flex;flex-wrap:wrap;gap:9px;margin-top:12px}}.notice{{padding:12px;background:var(--soft);border-radius:8px;margin-bottom:14px}}.status{{display:inline-block;background:var(--soft);color:var(--text);border-radius:999px;padding:5px 12px;font-weight:600;font-size:13px}}.space{{margin-top:16px}}dl{{display:grid;grid-template-columns:1fr auto;gap:8px;margin:12px 0}}dd{{margin:0;overflow-wrap:anywhere;text-align:right}}.full{{grid-column:1/-1}}@media(max-width:680px){{main{{padding:14px}}.grid{{grid-template-columns:1fr}}.card{{padding:16px}}header{{align-items:flex-start}}.bar-row{{grid-template-columns:40px 1fr 100px}}.hour-row{{grid-template-columns:86px 1fr 85px}}}}
.code{{font:700 30px/1.2 ui-monospace,monospace;letter-spacing:3px;margin:10px 0 4px}}ol{{padding-left:20px;margin:0 0 12px}}ol li{{margin-bottom:6px}}.check{{display:flex;align-items:center;gap:8px}}.check input{{width:auto;margin:0}}</style></head><body><main><header><div><h1>BPU Utilities</h1><p class="muted">Jamestown electricity &amp; water</p></div><a class="refresh" href="./">Refresh</a></header>{notice_html}
<div class="grid"><section class="card"><h2>Electricity</h2><div class="metrics"><div class="metric"><small>Today's hourly usage</small><strong>{escape(fmt(elec.get('today_usage'),'kWh'))}</strong></div><div class="metric"><small>Last reported hour</small><strong>{escape(fmt(elec.get('latest_interval_usage'),'kWh'))}</strong></div></div>{freshness(elec)}<h3>Latest reported hours (ET)</h3>{hourly_graph(elec.get('hourly_usage',{}),'kWh')}<details><summary>Daily history</summary><p class="muted">Latest reported day: {escape(elec.get('latest_day','—'))} · {escape(fmt(elec.get('latest_day_usage'),'kWh'))}</p>{graph(elec.get('daily_usage',{}),'kWh')}</details></section>
<section class="card water"><h2>Water</h2><div class="metrics"><div class="metric"><small>Today's hourly usage</small><strong>{escape(fmt(wat.get('today_gallons'),'gal'))}</strong></div><div class="metric"><small>Last reported hour</small><strong>{escape(fmt(wat.get('latest_interval_gallons'),'gal'))}</strong></div></div>{freshness(wat)}<h3>Latest reported hours (ET)</h3>{hourly_graph(wat.get('hourly_gallons',{}),'gal')}<details><summary>Daily history</summary><p class="muted">Latest reported day: {escape(wat.get('latest_day','—'))} · {escape(fmt(wat.get('latest_day_gallons'),'gal'))}</p>{graph(wat.get('daily_gallons',{}),'gal')}</details></section>
<section class="card full"><h2>Utility prices</h2><div class="metrics"><div class="metric"><small>Electricity · USD/kWh</small><strong>${prices['electricity_price']:.5f}</strong></div><div class="metric"><small>Water · USD/gal</small><strong>${prices['water_price']:.6f}</strong></div><div class="metric"><small>Water + wastewater · USD/gal</small><strong>${prices['water_sewer_price']:.6f}</strong></div><div class="metric"><small>Fuel adjustment · USD/kWh</small><strong>${prices['electricity_fac']:.5f}</strong></div></div><dl><dt>FAC effective date</dt><dd>{escape(prices['fac_effective'])}</dd><dt>Monthly checks</dt><dd>{'Enabled' if controller.opts.get('automatic_rates',True) else 'Disabled'}</dd><dt>Rate verification</dt><dd>{escape(prices['rate_status'])}</dd></dl><p class="muted">Residential City of Jamestown rates; per-unit charges only. Monthly service charges and taxes are separate. Rates are checked monthly and retried daily if a new statement is not yet available.</p></section>
<section class="card"><h2>Synchronization</h2><span class="status">{escape(state['phase'].replace('_',' ').title())}</span><p class="space">{escape(state['message'])}</p><dl><dt>Automatic updates</dt><dd>{'Every '+str(controller.opts['sync_hours'])+' h' if controller.opts['automatic_sync'] else 'Disabled'}</dd><dt>MQTT configured</dt><dd>{'Yes' if mqtt_ready else 'No'}</dd><dt>Last successful export (UTC)</dt><dd>{escape(str(status.get('last_success','—'))[:19].replace('T',' '))}</dd><dt>Most recent attempt</dt><dd>{escape(status.get('status','—'))}</dd><dt>Electricity export</dt><dd>{escape(export_info('electricity'))}</dd><dt>Water export</dt><dd>{escape(export_info('water'))}</dd></dl>{screenshots()}<div class="actions">{button('sync','Sync now','primary',busy or not (has_session or (saved is not None and saved.usable())) or state['phase']=='mfa_required')}{button('clear','Clear local session',disabled=busy or not has_session)}</div></section>
<section class="card"><h2>BPU account connection</h2><p class="muted">Authenticate within your private Home Assistant app. Your password is stored unless you untick “Keep me signed in”. Codes are never stored. An authenticator secret is stored only if you add it.</p>{auth}</section>
<section class="card full"><h2>Import a utility report</h2><p class="muted">Optional PDF or CSV import when portal synchronization is unavailable. Existing timestamped readings are merged without duplicate totals.</p><form class="stack" method="post" action="./upload" enctype="multipart/form-data">{hidden()}<label>Report file<input type="file" name="report" accept=".pdf,.csv" required></label><button class="secondary">Import report</button></form></section></div><p class="muted space">BPU data is historical, not instantaneous. Zero or delayed readings are preserved as reported. No payments or account settings can be changed here.</p></main></body></html>'''


class WebHandler(BaseHTTPRequestHandler):
    server_version='BPU'
    @property
    def app(self):return self.server.app
    def log_message(self,*args):pass # Never log query strings, submitted values, or request bodies.
    def _allowed(self):
        if self.client_address[0] not in self.server.allowed_ips:
            self.send_error(403);return False
        return True
    def _send(self,body,status=200):
        self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'self'");self.end_headers();self.wfile.write(body.encode('utf-8'))
    def _page(self,notice='',status=200,show_code=False): self._send(view(self.app['controller'],self.app['mqtt'],self.app['csrf'],notice,show_code),status)
    def _screenshot(self,kind):
        path=self.app['controller'].store/'debug'/f'{kind}.png'
        try:data=path.read_bytes()
        except OSError:self.send_error(404);return
        self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if not self._allowed():return
        path=urlsplit(self.path).path
        shot=re.fullmatch(r'/debug/(electricity|water)\.png',path)
        if shot:self._screenshot(shot.group(1));return
        if path not in ('/',''):self.send_error(404);return
        self._page()
    def _done(self,accepted):
        # Redirect relative to the ingress URL, preventing form re-submission on refresh.
        self.send_response(303 if accepted else 409)
        if accepted:self.send_header('Location','./')
        self.send_header('Cache-Control','no-store');self.end_headers()
        if not accepted:self.wfile.write(b'Action unavailable or another action is in progress. Return to the app page and refresh.')
    def do_POST(self):
        if not self._allowed():return
        action=urlsplit(self.path).path.strip('/')
        try:
            size=int(self.headers.get('Content-Length','0'))
            if size<=0 or size>({'upload':MAX_UPLOAD+16384,'authenticator':MAX_PICTURE+16384}.get(action,8192)):raise ValueError()
            raw=self.rfile.read(size)
            if action in ('upload','authenticator'):
                content_type=self.headers.get('Content-Type','')
                if not content_type.startswith('multipart/form-data;'):raise ValueError()
                msg=BytesParser(policy=default).parsebytes(f'Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n'.encode()+raw)
                fields={};report=None
                for part in msg.iter_parts():
                    name=part.get_param('name',header='content-disposition')
                    if name=='csrf': fields['csrf']=part.get_payload(decode=True).decode('utf-8')
                    elif name=='report': report=(part.get_filename(),part.get_payload(decode=True))
                    elif name in ('secret','qr'): fields[name]=part.get_payload(decode=True)
                if not secrets.compare_digest(fields.get('csrf',''),self.app['csrf']):self.send_error(403);return
                if action=='authenticator':
                    picture,text=fields.pop('qr',b''),fields.pop('secret',b'').decode('utf-8')
                    raw=b'';msg=None
                    if not picture and not text.strip():raise BadSecret('Choose a screenshot of the QR code, or paste the secret.')
                    spec=parse(text if text.strip() else read_qr(picture));picture=text=None
                    self._done(self.app['controller'].submit('authenticator',(spec,)));return
                if not report or not report[0] or not report[1] or len(report[1])>MAX_UPLOAD:raise ValueError()
                ext=Path(report[0]).suffix.lower()
                if ext not in ('.pdf','.csv') or (ext=='.pdf' and not report[1].startswith(b'%PDF')):raise ValueError()
                digest=hashlib.sha256(report[1]).hexdigest()[:24]
                atomic_write(self.app['controller'].inbox/f'manual-{digest}{ext}',report[1])
                self._page('Report queued for import. Refresh shortly to see the updated readings.');return
            if not self.headers.get('Content-Type','').startswith('application/x-www-form-urlencoded'):raise ValueError()
            data=parse_qs(raw.decode('utf-8'),keep_blank_values=True,max_num_fields=8)
            one=lambda key:data.get(key,[''])[0]
            if not secrets.compare_digest(one('csrf'),self.app['csrf']): self.send_error(403);return
            payload=()
            if action=='login':
                email,password=one('email'),one('password')
                if not (1<=len(email)<=254 and '@' in email and 1<=len(password)<=1024):raise ValueError()
                payload=(email,password,one('keep')=='yes')
            elif action=='verify':
                code=one('code')
                if not re.fullmatch(r'\d{6}',code):raise ValueError()
                payload=(code,)
            elif action=='code':self._page(show_code=True);return
            elif action not in ('resend','cancel','sync','clear','forget','retry','authenticator_forget'):self.send_error(404);return
            accepted=self.app['controller'].submit(action,payload)
            payload=();raw=b'';data.clear()
            self._done(accepted)
        except BadSecret as exc: self._page(str(exc),400)
        except (ValueError,TypeError,UnicodeError,OSError): self._page('Invalid request or unsupported report. No account change was made.',400)


def make_server(app,address=('0.0.0.0',8099),allowed_ips=None):
    server=ThreadingHTTPServer(address,WebHandler)
    server.app=app;server.allowed_ips={'172.30.32.2'} if allowed_ips is None else set(allowed_ips)
    return server


def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    data=Path('/data');opts={**DEFAULTS,**json.loads((data/'options.json').read_text())}
    if not re.fullmatch(r'[A-Za-z0-9_-]+',opts['node_id']):raise ValueError('Invalid node ID')
    os.umask(0o077)
    store=data/'store';inbox=store/'reports';secret=data/'secret';auth_file=secret/'bpu-session.json'
    for path in (store,inbox,secret):path.mkdir(exist_ok=True,parents=True)
    mqtt_ready=configure(opts,store,inbox)
    if os.getuid()==0:
        user=pwd.getpwnam('bpu')
        # Ensure the unprivileged worker can traverse its private data mount.
        os.chown(data,-1,user.pw_gid)
        os.chmod(data,(data.stat().st_mode & 0o777) | 0o010)
        for parent in (store,secret):
            for p in [parent,*parent.rglob('*')]:
                if not p.is_symlink():os.chown(p,user.pw_uid,user.pw_gid)
        os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
    os.environ['HOME']=str(store)
    stop=threading.Event();controller=Controller(opts,store,inbox,auth_file,stop)
    threads=[threading.Thread(target=monitor_main,args=(stop,),daemon=True),threading.Thread(target=controller.run,daemon=True)]
    if opts.get('automatic_rates',True):
        threads.append(threading.Thread(target=rate_worker,args=(store,stop),daemon=True))
    for thread in threads:thread.start()
    app={'controller':controller,'mqtt':mqtt_ready,'csrf':secrets.token_urlsafe(32)}
    server=make_server(app)
    def shutdown(sig,frame):
        stop.set();threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,shutdown);signal.signal(signal.SIGINT,shutdown)
    LOG.info('BPU Utilities is available via Home Assistant ingress. MQTT configured: %s',mqtt_ready)
    try:server.serve_forever()
    finally:
        stop.set();server.server_close()
        for thread in threads:thread.join(timeout=5)

if __name__=='__main__':main()
