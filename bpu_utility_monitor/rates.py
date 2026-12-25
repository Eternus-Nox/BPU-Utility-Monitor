"""Monthly public tariff checks. No account data or portal credentials are used."""
from __future__ import annotations
import copy
import datetime as dt
import json
import logging
import os
import re
import subprocess
import tempfile
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, quote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo

LOG = logging.getLogger('bpu.rates')
TZ = ZoneInfo('America/New_York')
ELECTRIC = 'https://www.jamestownnybpu.gov/156/Electric'
WATER = 'https://www.jamestownnybpu.gov/157/Water'
SEWER = 'https://www.jamestownnybpu.gov/183/Wastewater'
ETS = 'https://ets.dps.ny.gov/ets_web/search/searchShortcutEffective.cfm?serviceType=ELECTRIC'
# Verified published rates as of the release, not a purported live fetch.
SEED = {
    'electric_base': {'rate':'0.05224','service':'8.66','source':ELECTRIC},
    'fac': {'rate':'0.03604','effective':'2026-12-09','statement':185,'source':ETS},
    'water': {'rate':'2.42','service':'4.96','source':WATER},
    'sewer': {'rate':'3.44','service':'3.97','source':SEWER},
}
LIMIT = 4 * 1024 * 1024


def local_today():
    return dt.datetime.now(TZ).date()


def normalize(text):
    return ' '.join(text.replace('\u200b','').replace('\ufeff','').split())


def amount(s):
    # Fail closed for malformed, implausible, or nonfinite rates.
    try: d=Decimal(str(s))
    except InvalidOperation as e: raise ValueError('Invalid tariff number') from e
    if not d.is_finite() or abs(d)>1000: raise ValueError('Tariff amount outside supported range')
    return d


def positive(s):
    d=amount(s)
    if d<0:raise ValueError('Unexpected negative tariff')
    return str(d)


def dollars(text):
    return re.findall(r'\$\s*(-?\d+(?:\.\d+)?)',text)


class Tables(HTMLParser):
    """Extract visible table cells and link labels without executing scripts."""
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.rows=[];self.stack=[];self.feed(html);self.close()
    def handle_starttag(self,tag,attrs):
        if tag=='tr':self.stack.append({'cells':[],'cell':None,'links':[],'link':None})
        if not self.stack:return
        row=self.stack[-1]
        if tag in ('td','th'):row['cell']=[]
        if tag=='a':row['link']=[dict(attrs).get('href',''),[]]
        if tag in ('br','p') and row['cell'] is not None:row['cell'].append(' ')
    def handle_data(self,data):
        if not self.stack:return
        row=self.stack[-1]
        if row['cell'] is not None:row['cell'].append(data)
        if row['link'] is not None:row['link'][1].append(data)
    def handle_endtag(self,tag):
        if not self.stack:return
        row=self.stack[-1]
        if tag=='a' and row['link'] is not None:
            row['links'].append((normalize(''.join(row['link'][1])),row['link'][0]));row['link']=None
        if tag in ('td','th') and row['cell'] is not None:
            row['cells'].append(normalize(''.join(row['cell'])));row['cell']=None
        if tag=='tr':
            self.rows.append(self.stack.pop())


def single(rows):
    if len(rows)!=1:raise ValueError('Expected one matching official tariff row')
    return rows[0]


def electric_base(html):
    rows=Tables(html).rows
    # Require the residential column to be first, rather than guessing a class.
    if not any(len(r['cells'])>=2 and 'residential service' in r['cells'][1].casefold() for r in rows):
        raise ValueError('Residential rate table header not found')
    def val(label):
        row=single([r for r in rows if len(r['cells'])>=2 and r['cells'][0].casefold()==label.casefold()])
        return positive(single(dollars(row['cells'][1])))
    return {'rate':val('Energy Charge per kWh'),'service':val('Basic Service Charge per month'),'source':ELECTRIC}


def city_water(html,source):
    # Only City of Jamestown, District 1; do not guess nearby municipal district.
    row=single([r for r in Tables(html).rows if len(r['cells'])>=4 and re.match(r'^city of jamestown\b',r['cells'][0],re.I)])
    if not any('city of jamestown' in name.lower() for name,_ in row['links']):
        raise ValueError('City tariff table row not verified')
    return {'rate':positive(single(dollars(row['cells'][-1]))),'service':positive(single(dollars(row['cells'][1]))),'source':source}


def allowed(url):
    u=urlsplit(url)
    if u.scheme!='https' or u.username or u.password or u.fragment:return False
    if u.netloc=='www.jamestownnybpu.gov' and u.path in ('/156/Electric','/157/Water','/183/Wastewater'):return True
    if u.netloc=='ets.dps.ny.gov' and u.path in (
        '/ets_web/search/searchShortcutEffective.cfm',
        '/ets_web/search/searchShortcutEffectiveAction.cfm',
        '/ets_web/search/showPDF.cfm'):return True
    return False


def checked_link(base,href,expected_name):
    url=urljoin(base,href)
    if not allowed(url) or urlsplit(url).path.rsplit('/',1)[-1]!=expected_name:
        raise ValueError('Unexpected tariff link')
    # Preserve already escaped query strings and encode raw unsafe characters.
    return quote(url,safe=":/?&=%+;,@!$'()*-._~")


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl):raise ValueError('Unexpected public tariff redirect')
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def fetch(url):
    if not allowed(url):raise ValueError('Unexpected tariff URL')
    req=Request(url,headers={'User-Agent':'BPU Utility Monitor/0.3.3 (public tariff lookup)','Accept':'text/html, application/pdf'})
    with build_opener(SafeRedirect()).open(req,timeout=25) as res:
        if not allowed(res.geturl()):raise ValueError('Unexpected tariff response origin')
        data=res.read(LIMIT+1)
    if len(data)>LIMIT:raise ValueError('Tariff response too large')
    return data


def html_text(data):
    return data.decode('utf-8',errors='replace')


def statement_list_link(html):
    row=single([r for r in Tables(html).rows if len(r['cells'])>=2 and r['cells'][0].casefold()=='city of jamestown' and r['cells'][1]=='7'])
    href=single([href for name,href in row['links'] if name.strip('[] ').casefold()=='statements'])
    return checked_link(ETS,href,'searchShortcutEffectiveAction.cfm')


def statement_document(html,list_url,today):
    candidates=[]
    heading=normalize(re.sub(r'<[^>]*>',' ',html))
    if not re.search(r'Results\s+For\s+City\s+of\s+Jamestown',heading,re.I) or not re.search(r'PSC\s+Number:\s*7\b.*?Status:\s*EFFECTIVE\b',heading,re.I):
        raise ValueError('Unexpected tariff results page')
    for row in Tables(html).rows:
        cells=row['cells'];text=' '.join(cells)
        if not cells or cells[0].upper()!='FAC' or 'fuel adjustment' not in text.lower():continue
        dates=re.findall(r'\b\d{1,2}/\d{1,2}/\d{4}\b',text)
        links=[(re.fullmatch(r'STATEMENT\s+(\d+)\.PDF',n,re.I),h) for n,h in row['links']]
        links=[(m,h) for m,h in links if m]
        if len(dates)!=2 or len(links)!=1:continue
        effective=dt.datetime.strptime(dates[1],'%m/%d/%Y').date()
        if effective>today:continue
        m,href=links[0]
        candidates.append((effective,int(m.group(1)),checked_link(list_url,href,'showPDF.cfm')))
    if not candidates:raise ValueError('No effective FAC statement found')
    return max(candidates)


def parse_fac(text,effective,number):
    text=normalize(text)
    if not re.search(r'CITY OF JAMESTOWN,\s*NEW YORK',text,re.I) or not re.search(r'P\.\s*S\.\s*C\.\s*No\.\s*7\b',text,re.I):
        raise ValueError('Wrong FAC utility or tariff')
    if not re.search(r'Statement No\.\s*'+str(number)+r'\b',text,re.I):raise ValueError('FAC number mismatch')
    match=re.search(r'Initial Effective Date:\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})',text,re.I)
    if not match or dt.datetime.strptime(match.group(1),'%B %d, %Y').date()!=effective:
        raise ValueError('FAC effective date mismatch')
    vals=re.findall(r'Applicable to S\.\s*C\.\s*No\.\s*1\s*[.\s…·]*\$\s*(-?\d+\.\d+)',text,re.I)
    rate=amount(single(vals))
    if abs(rate)>1:raise ValueError('FAC outside expected per-kWh range')
    return {'rate':str(rate),'effective':effective.isoformat(),'statement':number,'source':ETS}


def current_fac(today,get=fetch):
    list_url=statement_list_link(html_text(get(ETS)))
    effective,number,pdf_url=statement_document(html_text(get(list_url)),list_url,today)
    pdf=get(pdf_url)
    if not pdf.startswith(b'%PDF'):raise ValueError('Statement response is not PDF')
    parsed=subprocess.run(['pdftotext','-layout','-','-'],input=pdf,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True,timeout=20)
    return parse_fac(parsed.stdout.decode('utf-8',errors='replace'),effective,number)


def load_rates(path):
    data=copy.deepcopy(SEED)
    for entry in data.values():entry.update({'status':'published seed','checked':None,'attempt':None})
    try:
        cache=json.loads(path.read_text())
        for key,entry in data.items():
            saved=cache.get(key)
            if isinstance(saved,dict):
                # Do not replace bootstrapped values with corrupt or incomplete cache.
                amount(saved['rate'])
                if key=='fac':
                    dt.date.fromisoformat(saved['effective'])
                    if not isinstance(saved['statement'],int):raise ValueError()
                else:positive(saved['service']);positive(saved['rate'])
                entry.update(saved)
    except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
    return data


def needs_check(entry,key,today):
    if entry.get('attempt')==today.isoformat():return False
    if (entry.get('checked') or '')[:7]!=today.isoformat()[:7]:return True
    if entry.get('status')!='verified':return True
    # A monthly FAC may be published/effective after the first day of the month.
    return key=='fac' and entry.get('effective','')[:7]<today.isoformat()[:7]


def save_rates(path,data):
    fd,temp=tempfile.mkstemp(prefix='.rates-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:json.dump(data,f,sort_keys=True)
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)


def refresh_rates(path,today=None,get=fetch,fac_get=None):
    today=today or local_today();data=load_rates(path);changed=False
    tasks={'electric_base':lambda:electric_base(html_text(get(ELECTRIC))),
           'water':lambda:city_water(html_text(get(WATER)),WATER),
           'sewer':lambda:city_water(html_text(get(SEWER)),SEWER),
           'fac':lambda: (fac_get(today) if fac_get else current_fac(today,get))}
    for key,task in tasks.items():
        entry=data[key]
        if not needs_check(entry,key,today):continue
        entry['attempt']=today.isoformat()
        changed=True
        try:
            new=task()
            if key=='fac' and new['effective']<entry.get('effective',''):
                raise ValueError('Older FAC statement cannot replace a newer one')
            entry.update(new,checked=today.isoformat(),status='verified')
            LOG.info('Checked public tariff: %s',key)
        except Exception as exc:
            entry['status']='check failed; retained last published rate'
            LOG.warning('Public tariff check failed for %s: %s',key,type(exc).__name__)
        # Preserve successful updates independently of other sources.
        save_rates(path,data)
    return data,changed


def price_summary(path,today=None):
    today=today or local_today();d=load_rates(path)
    v=lambda key:amount(d[key]['rate'])
    r=lambda value:round(float(value),8)
    # Current FAC may apply to a monthly billing period, not individual hours.
    result={'electricity_price':r(v('electric_base')+v('fac')),
        'electricity_base':r(v('electric_base')),'electricity_fac':r(v('fac')),
        'electricity_service':r(amount(d['electric_base']['service'])),
        'water_price':r(v('water')/748),'sewer_price':r(v('sewer')/748),
        'water_sewer_price':r((v('water')+v('sewer'))/748),
        'water_ccf':r(v('water')),'sewer_ccf':r(v('sewer')),
        'water_service':r(amount(d['water']['service'])),'sewer_service':r(amount(d['sewer']['service'])),
        'fac_effective':d['fac']['effective'],'fac_statement':d['fac']['statement'],
        'rate_status':'verified' if all(e.get('status')=='verified' and (e.get('checked') or '')[:7]==today.isoformat()[:7] for e in d.values()) and d['fac']['effective'][:7]>=today.isoformat()[:7] else 'retained / awaiting monthly verification',
        'sources':d}
    return result


def rate_worker(store,stop):
    path=store/'rates.json'
    while not stop.is_set():
        try:refresh_rates(path)
        except Exception as exc:LOG.warning('Rate update skipped: %s',type(exc).__name__)
        # Calendar-aware schedule in refresh_rates: once per month per source,
        # at most once per day while waiting for a new effective FAC or retry.
        stop.wait(3600)
