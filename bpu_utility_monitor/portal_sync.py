"""Optional user-operated portal synchronization via its visible download link.
This worker never enters a password or code; it stops on an expired session or access denial.
"""
from __future__ import annotations
import datetime as dt
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from decimal import Decimal, InvalidOperation
from monitor import TZ, parse_csv, normalized_csv

ORIGIN='https://account.jamestownnybpu.gov'
HOME=ORIGIN+'/customer/home'
PAGES={'electricity':('/customer/electric-smart-meters','ELECTRIC','Hourly'),
       'water':('/customer/water-smart-meters','WATER','Hourly')}
LOG=logging.getLogger('bpu.portal')

# Slow portal pages are normal; give them room before calling it a failure.
PAGE_TIMEOUT_MS=60000
LINK_TIMEOUT_MS=60000
EXPORT_TIMEOUT_MS=90000
ATTEMPTS=2          # per service, for timeouts and browser hiccups only
RETRY_PAUSE_S=15
LOGIN_PATHS=('/login','/mfa-check','/account/login','/signin')

def safe_browser_env():
    return {k:v for k,v in os.environ.items() if k not in {'SUPERVISOR_TOKEN','HASSIO_TOKEN','MQTT_PASSWORD','MQTT_USERNAME'} and not any(term in k.upper() for term in ('SECRET','TOKEN','PASSWORD'))}


class LoginRequired(Exception): pass
class PortalError(Exception): pass


_URL=re.compile(r'https?://[^\s\'"<>]+')
_LONG_NUMBER=re.compile(r'\d{6,}')
_IDENTIFIER=re.compile(r'(account_number|meter_id|account|meter)=[^&\s]+',re.I)

def _strip_url(match):
    parts=urlsplit(match.group(0))
    return f'{parts.scheme}://{parts.netloc}{parts.path}'

def safe_reason(exc):
    """Exception type plus the first line of its message, without query strings,
    account numbers or meter IDs, so the log says what actually happened."""
    name=type(exc).__name__
    text=str(exc).strip().splitlines()[0] if str(exc).strip() else ''
    text=_IDENTIFIER.sub(r'\1=…',text)
    text=_URL.sub(_strip_url,text)
    text=_LONG_NUMBER.sub('…',text)
    text=text[:180]
    return f'{name}: {text}' if text else name


def is_retryable(exc):
    """Timeouts and generic browser errors may clear on a second try; validation failures will not."""
    if isinstance(exc,(LoginRequired,PortalError)): return False
    return type(exc).__name__ in ('TimeoutError','Error','TargetClosedError') or isinstance(exc,(TimeoutError,ConnectionError))


def build_export_url(href, category, period, start, end, end_at=None):
    """Use the actual user-facing link, never invent an account or meter identifier."""
    full=urlsplit(urljoin(ORIGIN,href))
    if (full.scheme,full.netloc,full.path)!=('https','account.jamestownnybpu.gov','/api/shared/interval') or full.fragment:
        raise PortalError('Unexpected export link destination')
    entries=parse_qsl(full.query,keep_blank_values=True)
    q=dict(entries)
    expected={'account_number','start_date','end_date','service_category','format','meter_id','period'}
    if len(entries)!=len(q) or set(q)!=expected:
        raise PortalError('Unexpected export link parameters')
    if q['service_category'].upper()!=category or q['format'].lower()!='csv' or q['period'].title()!=period:
        raise PortalError('Export link did not match selected service and period')
    if not all(q[k] and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',q[k]) for k in ('account_number','meter_id')):
        raise PortalError('Unexpected account or meter format')
    if start>end or (end-start).days>31: raise PortalError('Invalid date range')
    q['start_date']=dt.datetime.combine(start,dt.time(0,0),tzinfo=TZ).isoformat(timespec='minutes')
    end_time=dt.datetime.combine(end,dt.time(23,59),tzinfo=TZ)
    if end_at is not None:
        if end_at.tzinfo is None:raise PortalError('Timezone-aware end required')
        end_at=end_at.astimezone(TZ)
        if end_at.date()!=end:raise PortalError('End time does not match range')
        end_time=min(end_time,end_at)
    q['end_date']=end_time.isoformat(timespec='minutes')
    return urlunsplit((full.scheme,full.netloc,full.path,urlencode(q),'')),q['meter_id']


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.bpu-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(data)
        os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


def login_page_shown(page):
    """True when BPU sent us to sign in, by address or by a visible password box."""
    try:
        path=urlsplit(page.url).path.rstrip('/') or '/'
        if path in LOGIN_PATHS or not path.startswith('/customer'): return True
        return page.locator('input[type=password]').count()>0
    except Exception:
        return False


def check_page(page):
    parsed=urlsplit(page.url)
    if (parsed.scheme,parsed.netloc)!=('https','account.jamestownnybpu.gov'):
        raise PortalError('Unexpected portal origin; stopped')
    if not parsed.path.startswith('/customer/') or login_page_shown(page):
        raise LoginRequired('Portal login or verification required')


def choose_meter(page, kind):
    selector=page.locator('#meter-selector')
    if not selector.count(): return
    if selector.count()!=1: raise PortalError('Multiple meter selectors')
    options=selector.locator('option')
    selected=os.getenv('BPU_PORTAL_ELECTRIC_METER' if kind=='electricity' else 'BPU_PORTAL_WATER_METER','').strip()
    if selected:
        selector.select_option(label=selected)
    elif options.count()>1:
        raise PortalError('Multiple meters; configure the intended meter explicitly')


EXPORT_NAME=re.compile(r'^\s*(?:export|download my data)\s*$',re.I)
SECTION_TITLE=re.compile(r'interval profile',re.I)
CSV_NAME=re.compile(r'^\s*csv\s*$',re.I)


CHART_JS = r"""(sectionPattern) => {
  const core = window.am4core;
  const sprites = core && core.registry && core.registry.baseSprites;
  if (!sprites) return {found: false, reason: 'no amCharts on page'};
  const re = new RegExp(sectionPattern, 'i');
  const heading = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,.card-title,.panel-title')]
      .find(e => re.test(e.innerText || ''));
  const after = el => heading && el && (heading.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
  const charts = sprites.filter(c => Array.isArray(c.data) && c.data.length && c.htmlContainer);
  const chosen = charts.filter(c => after(c.htmlContainer));
  const chart = chosen[0] || null;
  if (!chart) return {found: false, reason: 'no chart after the Interval Profile heading', charts: charts.length};
  const fmt = new Intl.DateTimeFormat('en-CA', {timeZone: 'America/New_York', year: 'numeric', month: '2-digit',
      day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'});
  const local = d => { const p = Object.fromEntries(fmt.formatToParts(d).map(x => [x.type, x.value]));
      return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:${p.second}`; };
  const rows = chart.data.map(r => { const o = {};
      for (const [k, v] of Object.entries(r)) {
        if (v instanceof Date) o[k] = {date: local(v)};
        else if (v === null || ['string', 'number', 'boolean'].includes(typeof v)) o[k] = v;
      }
      return o; });
  return {found: true, rows, keys: [...new Set(rows.flatMap(r => Object.keys(r)))]};
}"""

DATE_KEY=re.compile(r'date|time|reading|timestamp|period|hour',re.I)
USAGE_KEY=re.compile(r'consum|usage|value|kwh|ccf|gal',re.I)
TEMP_KEY=re.compile(r'temp',re.I)
STATUS_KEY=re.compile(r'status|flag|estimat|quality',re.I)
_DATE_FORMATS=('%Y-%m-%dT%H:%M:%S','%Y-%m-%d %H:%M:%S','%Y-%m-%dT%H:%M','%Y-%m-%d %H:%M','%m/%d/%Y %H:%M:%S',
               '%m/%d/%Y %H:%M','%m/%d/%Y %I:%M:%S %p','%m/%d/%Y %I:%M %p','%b %d, %Y %I:%M %p','%b %d, %Y %H:%M')


def parse_stamp(value):
    """A chart or export timestamp as local New York time, or None."""
    if isinstance(value,dict) and 'date' in value: value=value['date']
    if isinstance(value,(int,float)) and value>1e11:  # epoch milliseconds
        return dt.datetime.fromtimestamp(value/1000,TZ).replace(tzinfo=None)
    if not isinstance(value,str) or not value.strip(): return None
    text=value.strip().replace('Z','+00:00')
    try:
        stamp=dt.datetime.fromisoformat(text)
        return stamp.astimezone(TZ).replace(tzinfo=None) if stamp.tzinfo else stamp
    except ValueError: pass
    for f in _DATE_FORMATS:
        try: return dt.datetime.strptime(text,f)
        except ValueError: continue
    return None


def pick_key(keys, pattern, exclude=None, prefer=None):
    found=[k for k in keys if pattern.search(k) and not (exclude and exclude.search(k))]
    if prefer:
        best=[k for k in found if prefer.search(k)]
        if best: return best[0]
    return found[0] if found else None


def rows_from_records(records, device, unit):
    """Hourly readings from chart data or a chart CSV, in the importer's row format."""
    keys=list(dict.fromkeys(k for r in records for k in r))
    date_key=next((k for k in keys if any(isinstance(r.get(k),dict) and 'date' in r.get(k) for r in records)),None) \
        or pick_key(keys,DATE_KEY,exclude=TEMP_KEY)
    usage_key=pick_key(keys,USAGE_KEY,exclude=re.compile(r'temp|date|time|color|fill|label|text|unit',re.I),prefer=re.compile(r'consum',re.I))
    temp_key=pick_key(keys,TEMP_KEY,exclude=re.compile(r'high|low|max|min',re.I)) or pick_key(keys,TEMP_KEY)
    status_key=pick_key(keys,STATUS_KEY)
    if not date_key or not usage_key:
        raise PortalError(f'Chart data has no recognizable time or usage field (fields: {", ".join(keys[:12]) or "none"})')
    rows,seen=[],set()
    for r in records:
        stamp=parse_stamp(r.get(date_key))
        raw=r.get(usage_key)
        if stamp is None or raw in (None,''): continue
        if stamp.minute or stamp.second or stamp.microsecond:
            raise PortalError('Chart data is not hourly')
        try: value=Decimal(str(raw).replace(',',''))
        except InvalidOperation: continue
        if not value.is_finite() or value<0: continue
        key=stamp.isoformat(timespec='seconds')
        if key in seen: raise PortalError('Repeated hour in chart data; review required')
        seen.add(key)
        temp=r.get(temp_key) if temp_key else None
        try: temp=float(temp) if temp not in (None,'') else None
        except (TypeError,ValueError): temp=None
        status=str(r.get(status_key) or '') if status_key else ''
        rows.append((device,key,str(value),unit,temp,status,None,None))
    if not rows: raise PortalError(f'Chart had no hourly readings (fields: {", ".join(keys[:12])})')
    if looks_daily(rows): raise PortalError('Chart shows daily totals, not hourly readings')
    return rows


def looks_daily(rows):
    """Daily totals arrive stamped at midnight; real hourly data has other hours too."""
    return len(rows)>1 and all(r[1][11:13]=='00' for r in rows)


def records_from_csv(raw):
    import csv as _csv, io as _io
    text=raw.decode('utf-8-sig',errors='replace')
    reader=_csv.DictReader(_io.StringIO(text))
    return [{(k or '').strip():(v or '').strip() for k,v in row.items()} for row in reader]


def meter_device(page, meter_id, kind):
    """The device name the portal shows under Your Meter, e.g. 100000001-KWH."""
    suffix='-KWH' if kind=='electricity' else '-CCF'
    try:
        text=page.locator('body').inner_text(timeout=5000)
        match=re.search(r'Device:\s*([A-Za-z0-9_.-]{1,128})',text)
        if match and meter_id and match.group(1).startswith(meter_id): return match.group(1)
    except Exception: pass
    return (meter_id or '')+suffix


def chart_rows(page, kind, meter_id, wait_s=25):
    """Read the hourly readings straight out of the Interval Profile chart, waiting
    for it to redraw if it still shows the daily totals it loaded with."""
    unit='kWh' if kind=='electricity' else 'CCF'
    device=meter_device(page,meter_id,kind)
    deadline=time.monotonic()+wait_s
    while True:
        result=page.evaluate(CHART_JS,SECTION_TITLE.pattern)
        if not result or not result.get('found'):
            raise PortalError(f"Interval chart data unavailable: {(result or {}).get('reason','unknown')}")
        try:
            return rows_from_records(result['rows'],device,unit),result.get('keys',[])
        except PortalError as exc:
            if 'daily totals' not in str(exc) or time.monotonic()>deadline: raise
        page.wait_for_timeout(1000)


def wait_for_chart(page, timeout_s=30):
    """amCharts fills the chart after the page's data request finishes."""
    deadline=time.monotonic()+timeout_s
    while time.monotonic()<deadline:
        try:
            n=page.evaluate("""() => { const r=window.am4core&&am4core.registry&&am4core.registry.baseSprites;
                return r ? r.filter(c => Array.isArray(c.data) && c.data.length).length : -1; }""")
            if n>=1: return True
            if n==-1 and time.monotonic()>deadline-timeout_s+10: return False
        except Exception: pass
        page.wait_for_timeout(500)
    return False


def export_candidates(scope):
    """Anything labelled Export: a real link or button, an <input type=button>, or a
    plain element the page made clickable (BPU's December 2026 layout uses one)."""
    return (scope.get_by_role('link',name=EXPORT_NAME)
            .or_(scope.get_by_role('button',name=EXPORT_NAME))
            .or_(scope.locator('input[type=button][value="Export" i],input[type=submit][value="Export" i]'))
            .or_(scope.get_by_text(EXPORT_NAME)))


def find_export_control(page):
    """The Export control of the Interval Profile section, or the older "Download my data"
    link. The page also has an Export for the monthly chart, so the one inside the
    Interval Profile section wins; failing that, the last one on the page."""
    controls=export_candidates(page)
    sections=page.locator('div,section').filter(has=page.get_by_text(SECTION_TITLE)).filter(has=controls)
    if sections.count():
        inner=export_candidates(sections.last)
        if inner.count(): return inner.last
    return controls.last


def describe_export_candidates(page):
    """Tag, role and classes of every element reading Export, for the log."""
    try:
        return page.evaluate('''() => [...document.querySelectorAll('body *')]
            .filter(e => /^\\s*export\\s*$/i.test(e.innerText || e.value || '') && e.offsetParent !== null)
            .map(e => e.tagName.toLowerCase() + (e.getAttribute('role') ? '[role=' + e.getAttribute('role') + ']' : '')
                 + (e.className && typeof e.className === 'string' ? '.' + e.className.trim().split(/\\s+/).slice(0,3).join('.') : '')
                 + (e.getAttribute('href') ? '[href]' : '') + (e.onclick || e.getAttribute('onclick') ? '[onclick]' : ''))
            .slice(0,8)''')
    except Exception:
        return []


def visible_controls(page, limit=20):
    """Names of the visible buttons and links, digits hidden, for the log when a step fails."""
    try:
        names=page.evaluate('''() => [...document.querySelectorAll('a,button,[role=button],select,input[type=button],input[type=submit]')]
            .filter(e => e.offsetParent !== null)
            .map(e => (e.tagName==='SELECT' ? 'select:' : '') + (e.innerText || e.getAttribute('aria-label') || e.value || '').trim().replace(/\\s+/g,' ').slice(0,30))
            .filter(Boolean)''')
        seen=[]
        for name in names:
            name=re.sub(r'\d','#',name)
            if name not in seen: seen.append(name)
        return seen[:limit]
    except Exception:
        return []


def select_hourly(page, period):
    label=f'Show {period.lower()} data'
    # The interval menu can attach a moment after the section heading.
    try: page.locator('select').filter(has=page.get_by_text(label,exact=True)).first.wait_for(state='attached',timeout=20000)
    except Exception: pass
    interval=page.locator('select').filter(has=page.locator(f'option#{period}'))
    if interval.count()!=1:
        # Exact visible labels are the only fallback; stop if not unambiguous.
        interval=page.locator('select').filter(has=page.get_by_text(label,exact=True))
    if interval.count()!=1: raise PortalError('Expected interval selector unavailable')
    interval.select_option(label=label)
    # The chart and its export reload after the interval changes.
    try: page.wait_for_load_state('networkidle',timeout=15000)
    except Exception: pass


def selected_meter(page):
    try:
        selector=page.locator('#meter-selector')
        if selector.count()==1:
            value=(selector.locator('option:checked').inner_text() or '').strip()
            if re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',value): return value
    except Exception: pass
    return None


def fetch_export(context, export_url):
    # Read-only GET of the portal's own CSV export from the authenticated local context.
    response=context.request.get(export_url,timeout=EXPORT_TIMEOUT_MS,max_redirects=0)
    try:
        if response.status in (301,302,303,307,308,401,403): raise LoginRequired('Export requires a new authorized session')
        if response.status==429: raise PortalError('Rate limited; stopped until the next scheduled attempt')
        if not response.ok: raise PortalError(f'Export endpoint returned HTTP {response.status}')
        raw=response.body()
    finally:
        response.dispose()
    return raw


def click_export(page, control, timeout_s=EXPORT_TIMEOUT_MS/1000):
    """Click Export and wait for its result. Returns (bytes or None, source address or None)."""
    seen={'download':None,'popup':None,'export_request':None,'api':[]}
    def on_download(d): seen['download']=seen['download'] or d
    def on_popup(p): seen['popup']=seen['popup'] or p
    def on_request(r):
        parts=urlsplit(r.url)
        if parts.netloc=='account.jamestownnybpu.gov' and parts.path.startswith('/api/'):
            seen['api'].append(parts.path)
            if parts.path=='/api/shared/interval' and seen['export_request'] is None: seen['export_request']=r.url
    context=page.context
    page.on('download',on_download); context.on('page',on_popup); page.on('request',on_request)
    try:
        control.click(timeout=15000)
        deadline=time.monotonic()+timeout_s
        picked_csv=False
        while time.monotonic()<deadline:
            if not picked_csv and seen['download'] is None and seen['popup'] is None:
                # BPU's Export opens a chart menu (PNG, PDF, Excel, Print, CSV): choose CSV.
                option=page.get_by_role('menuitem',name=CSV_NAME).or_(page.get_by_text(CSV_NAME)).filter(visible=True)
                if option.count():
                    option.last.click(timeout=10000); picked_csv=True
            if seen['download'] is not None:
                d=seen['download']
                if urlsplit(d.url).path=='/api/shared/interval':
                    try: d.cancel()
                    except Exception: pass
                    return None,d.url
                path=d.path()
                if not path: raise PortalError(f'Download failed: {d.failure() or "no file"}')
                return Path(path).read_bytes(),seen['export_request']
            if seen['popup'] is not None:
                popup=seen['popup']
                try: popup.wait_for_load_state('domcontentloaded',timeout=30000)
                except Exception: pass
                url=popup.url
                try:
                    if seen['download'] is None:
                        body=popup.locator('body').inner_text(timeout=5000)
                        source=url if urlsplit(url).path=='/api/shared/interval' else seen['export_request']
                        if body.strip(): return body.encode(),source
                        if source: return None,source
                finally:
                    if seen['download'] is None:
                        try: popup.close()
                        except Exception: pass
            page.wait_for_timeout(250)
        called=', '.join(sorted(set(seen['api']))) or 'none'
        raise PortalError(f'Export produced no download (portal requests seen: {called})')
    finally:
        for target,event,handler in ((page,'download',on_download),(context,'page',on_popup),(page,'request',on_request)):
            try: target.remove_listener(event,handler)
            except Exception: pass


def export_meter(page, context, kind, start, end, end_at=None, progress=None):
    """Export one service. `progress['stage']` always names the step in progress."""
    progress=progress if progress is not None else {}
    route,category,period=PAGES[kind]
    progress['stage']='opening the page'
    response=page.goto(ORIGIN+route,wait_until='domcontentloaded',timeout=PAGE_TIMEOUT_MS)
    if response and response.status in (401,403,429):
        raise PortalError('Portal denied access; stopped')
    check_page(page)
    progress['stage']='waiting for the Interval Profile section'
    try:
        page.get_by_text(SECTION_TITLE).first.wait_for(state='visible',timeout=LINK_TIMEOUT_MS)
    except Exception:
        # A client-side redirect to the sign-in page shows up as a timeout here.
        if login_page_shown(page): raise LoginRequired('Portal login or verification required') from None
        raise
    check_page(page)
    progress['stage']='choosing the meter'
    choose_meter(page,kind)
    progress['stage']='choosing hourly data'
    select_hourly(page,period)
    progress['stage']='finding the Export button'
    control=find_export_control(page)
    try:
        control.wait_for(state='visible',timeout=30000)
        href=control.get_attribute('href') or ''
    except Exception:
        control,href=None,''   # the chart can still be read without it
    meter_id=selected_meter(page)
    if '/api/shared/interval' in href:
        # A plain link: wait for it to switch to hourly, then ask for our own date range.
        progress['stage']='waiting for the export link to switch to hourly'
        deadline=time.monotonic()+20
        while dict(parse_qsl(urlsplit(href).query)).get('period','').title()!=period:
            if time.monotonic()>deadline: raise PortalError('Export link did not update')
            time.sleep(.25); href=control.get_attribute('href') or ''
        export_url,meter_id=build_export_url(href,category,period,start,end,end_at)
        progress['stage']='downloading the export'
        raw=fetch_export(context,export_url)
    else:
        # BPU's current page: read the hourly readings from the Interval Profile chart.
        progress['stage']='reading the Interval Profile chart'
        if not meter_id: raise PortalError('Could not tell which meter is selected')
        if wait_for_chart(page):
            try:
                rows,fields=chart_rows(page,kind,meter_id)
                LOG.info('%s: read %d hourly readings from the chart (fields: %s)',kind,len(rows),', '.join(fields[:10]))
                return finish_rows(rows,kind,meter_id,start,end,end_at,progress)
            except PortalError as exc:
                LOG.info('%s: chart data not usable (%s); trying the Export menu',kind,safe_reason(exc))
        # Not a plain link: click it and take whatever it produces, a download,
        # a new tab with the CSV, or BPU's own export address.
        progress['stage']='finding the Export button'
        if control is None: raise PortalError('No Export button and the chart could not be read')
        progress['stage']='downloading the export'
        raw,source_url=click_export(page,control)
        source=urlsplit(source_url or '')
        if (source.scheme,source.netloc,source.path)==('https','account.jamestownnybpu.gov','/api/shared/interval'):
            # Ask the same address for our full lookback range instead of the page's default.
            try:
                export_url,meter_id=build_export_url(source_url,category,period,start,end,end_at)
                raw=fetch_export(context,export_url)
            except PortalError:
                # BPU changed the address in a way we don't recognize: keep what the page produced.
                if raw is None: raise
                LOG.info('%s: export address not recognized; using the file the page produced',kind)
        if not meter_id: raise PortalError('Could not tell which meter the export belongs to')
    if len(raw)>20*1024*1024: raise PortalError('Export is oversized')
    if raw.lstrip()[:15].lower().startswith((b'<!doctype',b'<html')):
        # BPU answers an expired session with its sign-in page instead of a CSV.
        raise LoginRequired('Export returned a web page instead of data')
    progress['stage']='reading the export'
    try:
        rows=parse_csv(raw,expected_period=period)
    except ValueError as exc:
        # A chart CSV (amCharts) rather than BPU's report format.
        try:
            rows=rows_from_records(records_from_csv(raw),meter_device(page,meter_id,kind),'kWh' if kind=='electricity' else 'CCF')
        except PortalError:
            header=raw.decode('utf-8-sig',errors='replace').splitlines()[:1]
            raise PortalError(f'Export format not recognized ({exc}); columns: {_LONG_NUMBER.sub("…",header[0][:150]) if header else "none"}') from None
    return finish_rows(rows,kind,meter_id,start,end,end_at,progress)


def finish_rows(rows, kind, meter_id, start, end, end_at, progress):
    progress['stage']='checking the export'
    allowed={'kWh'} if kind=='electricity' else {'CCF','gal'}
    if any(r[3] not in allowed or not (r[0]==meter_id or r[0].startswith(meter_id+'-')) for r in rows):
        raise PortalError('Unexpected meter or unit in export; not imported')
    # Keep only the requested days, and never take future-dated zero placeholders for readings.
    rows=[r for r in rows if start.isoformat()<=r[1][:10]<=end.isoformat()]
    if end_at is not None:
        cutoff=end_at.astimezone(TZ).replace(tzinfo=None)
        rows=[r for r in rows if 'T' not in r[1] or dt.datetime.fromisoformat(r[1])<=cutoff]
    if not rows:raise PortalError('No readings available within requested time range')
    return rows


def save_screenshot(page, debug_dir, kind):
    """Keep one picture of the page as it was when the export failed, for the app's troubleshooting link."""
    try:
        debug_dir.mkdir(parents=True,exist_ok=True)
        target=debug_dir/f'{kind}.png'
        page.screenshot(path=str(target),full_page=True,timeout=15000)
        try: os.chmod(target,0o600)
        except OSError: pass
        return True
    except Exception:
        return False


def save_session(context, auth_file):
    """Store the browser's current, renewed sign-in state over the saved one."""
    try:
        state=context.storage_state(indexed_db=True)
        if not any(c.get('domain','').lstrip('.').endswith('jamestownnybpu.gov') for c in state.get('cookies',[])):
            return False   # nothing usable; keep what we had
        atomic_write(auth_file,json.dumps(state).encode())
        try: os.chmod(auth_file,0o600)
        except OSError: pass
        return True
    except Exception as exc:
        LOG.warning('Could not save the renewed BPU session (%s); the saved one is kept',type(exc).__name__)
        return False


def run_services(kinds, attempt_export, status, sleep=time.sleep):
    """Export each service independently. One failure no longer stops the others;
    timeouts get one more try. LoginRequired still stops everything, because the
    session is shared. Returns True when every service succeeded."""
    all_ok=True
    for kind in kinds:
        for attempt in range(1,ATTEMPTS+1):
            progress={'stage':'starting'}
            try:
                result=attempt_export(kind,progress)
                status['services'][kind]={'status':'ok',**result}
                LOG.info('%s: %d rows exported',kind,result.get('rows',0))
                break
            except LoginRequired:
                status['services'][kind]={'status':'login_required'}
                raise
            except Exception as exc:
                reason=safe_reason(exc)
                retry=is_retryable(exc) and attempt<ATTEMPTS
                LOG.warning('%s export failed while %s (attempt %d of %d): %s%s',kind,progress['stage'],attempt,ATTEMPTS,reason,
                            ' — trying again' if retry else '')
                if retry:
                    sleep(RETRY_PAUSE_S)
                    continue
                status['services'][kind]={'status':'error','stage':progress['stage'],'reason':reason}
                all_ok=False
                break
    return all_ok


def sync_once(auth_file,inbox,state_file,lookback):
    from playwright.sync_api import sync_playwright
    status={'status':'running','last_attempt':dt.datetime.now(dt.UTC).isoformat(),'services':{}}
    # Preserve prior successful sync time even if today's session expires.
    try:
        previous=json.loads(state_file.read_text())
        if previous.get('last_success'): status['last_success']=previous['last_success']
        for kind,info in (previous.get('services') or {}).items():
            if info.get('last_success'): status['services'].setdefault(kind,{})['last_success']=info['last_success']
    except (OSError,ValueError,TypeError,AttributeError): pass
    prior_success={k:v.get('last_success') for k,v in status['services'].items()}
    status['services']={}
    atomic_write(state_file,json.dumps(status).encode())
    debug_dir=state_file.parent/'debug'
    try:
        if not auth_file.is_file(): raise LoginRequired('Local browser session is missing')
        now=dt.datetime.now(TZ)
        end=now.date()
        start=end-dt.timedelta(days=lookback-1)
        # No credentials are supplied to the unattended worker. It reuses only locally saved state.
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,env=safe_browser_env())
            try:
                context=browser.new_context(storage_state=str(auth_file),timezone_id='America/New_York')
                def attempt_export(kind,progress):
                    page=context.new_page()
                    try:
                        rows=export_meter(page,context,kind,start,end,now,progress)
                    except Exception as exc:
                        if not isinstance(exc,LoginRequired):
                            if save_screenshot(page,debug_dir,kind):
                                LOG.info('Saved a troubleshooting screenshot of the %s page',kind)
                            controls=visible_controls(page)
                            if controls: LOG.info('Buttons and links on the %s page: %s',kind,' | '.join(controls))
                            exports=describe_export_candidates(page)
                            LOG.info('Elements reading Export on the %s page: %s',kind,' | '.join(exports) or 'none')
                        raise
                    finally:
                        try: page.close()
                        except Exception: pass
                    atomic_write(inbox/f'portal-{kind}-{start}-{end}.csv',normalized_csv(rows))
                    return {'rows':len(rows),'period':PAGES[kind][2],
                            'requested_until':now.isoformat(timespec='minutes'),
                            'latest_reading':max(r[1] for r in rows),
                            'today_rows':sum(r[1][:10]==end.isoformat() for r in rows),
                            'last_success':dt.datetime.now(dt.UTC).isoformat()}
                all_ok=run_services(PAGES,attempt_export,status)
                # The portal renews its sign-in cookies while it is used. Keep the renewed
                # ones, or the saved session runs out even though it is used every hour.
                save_session(context,auth_file)
                if all_ok:
                    status['status']='ok'
                    status['last_success']=dt.datetime.now(dt.UTC).isoformat()
                    for kind in PAGES:
                        try: (debug_dir/f'{kind}.png').unlink(missing_ok=True)
                        except OSError: pass
                else:
                    status['status']='error'
                    ok=[k for k,v in status['services'].items() if v.get('status')=='ok']
                    if ok: LOG.warning('Portal sync finished with errors; %s still imported',' and '.join(ok))
                    else: LOG.warning('Portal sync failed for every service')
            finally:
                browser.close()
    except LoginRequired as exc:
        status['status']='login_required'
        LOG.warning('BPU session missing or expired (%s). Sign in again from the BPU Utilities page.',exc)
    except Exception as exc:
        status['status']='error'
        LOG.warning('Portal sync stopped before exporting: %s',safe_reason(exc))
    finally:
        for kind,when in prior_success.items():
            if when and 'last_success' not in status['services'].get(kind,{}):
                status['services'].setdefault(kind,{})['last_success']=when
        atomic_write(state_file,json.dumps(status).encode())
    return status['status']


def main():
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--once',action='store_true',help='One synchronization attempt then exit')
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    auth=Path(os.getenv('BPU_AUTH_FILE','/auth/bpu-session.json'))
    inbox=Path(os.getenv('BPU_INBOX_DIR','/inbox'))
    state=Path(os.getenv('BPU_DATA_DIR','/data'))/'portal-status.json'
    lookback=max(1,min(31,int(os.getenv('BPU_LOOKBACK_DAYS','7'))))
    delay=max(3600,int(os.getenv('BPU_SYNC_HOURS','1'))*3600)
    last_auth=None
    while True:
        outcome=sync_once(auth,inbox,state,lookback)
        if args.once: return 0 if outcome=='ok' else 1
        # Expired authentication: do not hammer the portal. Wait for the operator to replace the session.
        if outcome=='login_required':
            last_auth=auth.stat().st_mtime_ns if auth.exists() else None
            while (auth.stat().st_mtime_ns if auth.exists() else None)==last_auth: time.sleep(60)
        else: time.sleep(delay)

if __name__=='__main__': raise SystemExit(main())
