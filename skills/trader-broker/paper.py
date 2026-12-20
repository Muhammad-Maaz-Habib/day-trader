"""Offline execution adapter. No network clients, API credentials, or broker connectors."""
import argparse
import contextlib
import ctypes
import datetime
from decimal import Decimal
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace

PACK = Path(__file__).resolve().parent.parent
BASE = Path(os.environ['LOCALAPPDATA']) / 'CodexDayTrader' / 'paper'
DATA = BASE / 'trader'
STATE = DATA / 'state'
FILES = dict(orders='orders.json', config='config.json', plan='plan.json',
             risk='state/risk.json', state='state/broker.json', portfolio='portfolio.json',
             prices='prices.json')
PENDING = STATE / 'review.json'
LOCK = STATE / 'paper.lock'
MARKER = STATE / 'commit-in-progress.json'
TTL = 300

def require(ok, reason):
    if not ok:
        raise ValueError(reason)

def module(skill, file):
    path = PACK / ('trader-' + skill) / (file + '.py')
    spec = importlib.util.spec_from_file_location('trader_' + file, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

def reject_constant(value):
    raise ValueError('Invalid numeric constant')

def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), 'Duplicate JSON keys')
    return obj

def read(path, optional=False):
    if optional and not path.exists():
        return None
    return json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique, parse_constant=reject_constant)

def digest(data):
    blob = json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
    return hashlib.sha256(blob).hexdigest()

def valid_config(cfg):
    require(cfg.get('paper') is True and cfg.get('broker') == 'local-paper', 'Local paper mode required.')
    require(cfg.get('require_stop') is True and all(cfg.get(k) is False for k in
            ('allow_short','allow_margin','allow_options','fractional')), 'Stops and long-only whole shares required.')
    for key in ('budget','max_position_pct','max_order_usd','min_order_usd','max_loss_per_trade_usd',
                'max_daily_loss_usd','max_trades_per_day','max_orders_per_day','min_reward_risk'):
        v=cfg[key]
        require(type(v) in (float,int) and math.isfinite(v) and v>0, 'Missing or invalid limit: '+key)
    require(0<=cfg['cash_buffer_pct']<100 and cfg['max_position_pct']<=100, 'Invalid cash or position limits.')
    require(isinstance(cfg['blocked'],list) and type(cfg['pdt_guard']) is bool, 'Invalid risk settings.')
    start,end,flat=[datetime.datetime.strptime(cfg[k],'%H:%M').time()
                    for k in ('no_entries_before','no_entries_after','flat_by')]
    require(start<end<=flat, 'Invalid entry window.')

def snapshot():
    return {k:read(DATA / v, k in ('prices','plan','portfolio','state')) for k,v in FILES.items()}

def eligibility(t, idx, price):
    data=snapshot()
    cfg=data['config']
    valid_config(cfg)
    doc=data['orders']
    require(doc.get('paper') is True and doc.get('status')=='proposed' and
            doc.get('created_by') in ('trader-budget','trader-broker'), 'Only local paper proposals can be reviewed.')
    check=module('risk','check')
    alerts=module('alerts','alerts')
    now=check.parse_now(None)
    session=alerts.market_status(now)
    require(session['calendar_known'] and session['open'], 'The regular New York session must be open on a covered calendar date.')
    today=session['date']
    created=check.parse_utc(doc['created_at'])
    require(created and created<=now and check.to_eastern(created).date().isoformat()==today, 'Rebuild the proposal today.')
    orders=doc['orders']
    o=t._pick(orders,idx)
    require(sum(t.fingerprint(x)==t.fingerprint(o) for x in orders)==1, 'Duplicate tickets are not executable.')
    state=data['state'] or {'orders':[]}
    saved=data['risk']
    require(saved.get('paper') is True and saved.get('date')==today,'Run trader-risk today in paper mode first.')
    checked=check.parse_utc(saved['checked_at'])
    require(checked and created<=checked<=now and (now-checked).total_seconds()<=TTL,'Run trader-risk again within five minutes.')
    ready,label,prior=t.status_of(o,saved,state,today)
    require(ready and prior.get('index')==idx,label)
    require(o['side'] in ('buy','sell') and o['type'] in ('market','limit') and o['time_in_force']=='day'
            and not o.get('extended_hours') and not o.get('notional') and not o.get('advanced_instructions')
            and check.TICKER.fullmatch(o['symbol']) and re.fullmatch(r'[1-9][0-9]*',str(o['qty'])),
            'Only regular-session whole-share day orders are simulated.')
    require(re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,2})?',price) and Decimal(price)>0,'Use a positive paper price in dollars with up to two decimals.')
    p=Decimal(price)
    qty=int(o['qty'])
    buy=o['side']=='buy'
    if buy:
        require(t.is_bracket(o) and Decimal(o['stop_loss_stop_price'])<p<Decimal(o['take_profit_limit_price']),
                'Entry must be strictly between the bracket levels.')
        require(p*qty<=Decimal(str((data['portfolio'] or {'cash':cfg['budget']})['cash'])), 'No borrowing.')
    else:
        held=sum(Decimal(str(x['shares'])) for x in (data['portfolio'] or {}).get('positions',[])
                 if x['ticker'].upper()==o['symbol'])
        require(qty<=held, 'A sale cannot exceed recorded shares.')
    if o['type']=='limit':
        limit=Decimal(o['limit_price'])
        require(p<=limit if buy else p>=limit, 'Proposed fill is outside the limit.')
    prices,times=check.load_prices(data['prices'] or {})
    # Check the full batch and the one ticket independently, both against the
    # recorded quotes and with the paper fill price. Never assume another order fills.
    cases=[]
    for use_price in (False,True):
        if use_price:
            prices[o['symbol']]=float(p)
            times[o['symbol']]=now
        for batch,slot in ((orders,idx-1),([o],0)):
            report=check.check(batch,cfg,data['portfolio'],prices,state,today,now,times)
            rv=report['results'][slot]
            require(rv['verdict']=='PASS' and report['paper'] is True and rv['fingerprint']==t.fingerprint(o),
                    'BLOCK: '+' | '.join(rv['reasons']))
            cases.append((report,rv))
    rv=max([r for _,r in cases],key=lambda r:r.get('max_loss') or 0)
    warnings=sorted(set(w for h,r in cases for w in h['warnings']+r['warnings']))
    desc=('%s %s %s at USD %s (%s, day)\nPaper value USD %.2f' %
          (o['side'].upper(),qty,o['symbol'],price,o['type'],p*qty))
    if o['type']=='limit':
        desc+='\nLimit USD '+str(float(o['limit_price']))
    if buy:
        desc+='\nStop %.2f | Target %.2f | Planned loss up to stop USD %.2f' % (rv['stop'],rv['target'],rv['max_loss'])
    desc+='\nLocal ledger only. No automatic stop or target fills.'
    binding=digest([idx,price,data,desc,warnings])
    return data, binding, desc, warnings, rv, now

def confirmation(text):
    require(sys.platform=='win32','A Windows confirmation is required.')
    # MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST
    return ctypes.windll.user32.MessageBoxW(None,text,'Codex - PAPER simulation only',0x50134)==6

def review(t,a):
    data,key,desc,warnings,rv,now=eligibility(t,a.index,a.price)
    code=secrets.token_hex(5).upper()
    pending={'key':key,'code':code,'index':a.index,'price':a.price,'time':time.time()}
    t.write_json(str(PENDING),pending)
    print('PAPER ticket #%d\n%s' % (a.index,desc))
    print(json.dumps(t.tool_input(data['orders']['orders'][a.index-1]),indent=2))
    for w in warnings:
        print('Warning:',w)
    print('For this paper fill only, reply "yes %s" in chat, then confirm the Windows dialog yourself. Otherwise decline. Expires within five minutes.' % code)

def commit(t,idx,price,code,info):
    data,key,desc,warnings,rv,now=info
    order=data['orders']['orders'][idx-1]
    # Original accounting code runs in private staging before the two files
    # replace the ledger. A crash marker stops further changes after interruption.
    with tempfile.TemporaryDirectory(dir=STATE,prefix='paper-') as temp:
        args=SimpleNamespace(index=idx,reply='yes',status='placed',broker_id='PAPER-'+code,
                             note='Local double confirmation only',filled_qty=order['qty'],filled_price=price,
                             now=now.strftime('%Y-%m-%dT%H:%M:%SZ'),today=None)
        for k in ('orders','portfolio','risk','state','config'):
            path=str(Path(temp)/(k+'.json'))
            setattr(args,k,path)
            if data[k] is not None:
                t.write_json(path,data[k])
        with contextlib.redirect_stdout(io.StringIO()):
            require(t._record_yes(args)==0,'Approval was rejected.')
            require(t._record_fill(args)==0,'Fill was rejected.')
        records=read(Path(args.state))
        entries=records['orders'][-3:]
        require([r['status'] for r in entries]==['approved','placed','filled'],'Incomplete paper record.')
        for record in entries:
            record.update(paper=True,broker='local-paper',confirmation=code)
            if record['status']!='filled':
                record['max_loss']=rv.get('max_loss')
        entries[0]['reply']='yes '+code
        entries[1]['ticket']=t.tool_input(order)
        t.write_json(args.state,records)
        require(digest(snapshot())==digest(data),'Files changed during confirmation.')
        t.write_json(str(MARKER),{'pending':code,'before':{'state':data['state'],'portfolio':data['portfolio']}})
        os.replace(args.state,DATA/FILES['state'])
        os.replace(args.portfolio,DATA/FILES['portfolio'])
        MARKER.unlink()
    print('Recorded local paper fill '+code+'\n'+desc)

def simulate(t,a):
    pending=read(PENDING)
    require(re.fullmatch('[0-9A-F]{10}',pending['code']) and pending['index']==a.index and a.reply=='yes '+pending['code'],'Reply must match this one reviewed ticket exactly.')
    price=pending['price']
    def current():
        require(0<=time.time()-pending['time']<=TTL,'Expired review. Start again.')
        result=eligibility(t,a.index,price)
        require(result[1]==pending['key'],'Ticket or account changed. Review it again.')
        return result
    info=current()
    PENDING.unlink()  # one attempt, even when the user refuses or closes the window
    prompt='PAPER ONLY - ticket #%d (%s)\n\n%s\n\nRecord this single simulated fill?'%(a.index,pending['code'],info[2])
    require(confirmation(prompt),'Confirmation declined. No fill was recorded.')
    commit(t,a.index,price,pending['code'],current())

def main(t,argv):
    ap=argparse.ArgumentParser(description='Local paper ledger. Review and human confirmation required. No network.')
    subs=ap.add_subparsers(dest='cmd', required=True)
    for cmd in ('show','log','flatten','decline','review','simulate'):
        p=subs.add_parser(cmd,allow_abbrev=False)
        if cmd in ('show','review','simulate','decline'):
            p.add_argument('--index',type=int,required=cmd!='show')
        if cmd=='review': p.add_argument('--price',required=True)
        if cmd=='simulate': p.add_argument('--reply',required=True)
        if cmd=='show': p.add_argument('--json',action='store_true')
        if cmd=='flatten': p.add_argument('--symbol',required=True)
        if cmd=='log': p.add_argument('--all',action='store_true')
    a=ap.parse_args(argv)
    try:
        require(Path.cwd().resolve()==BASE.resolve(),'Use the dedicated paper workspace.')
        valid_config(read(DATA/'config.json'))
        for k,v in FILES.items(): setattr(a,k,str(DATA/v))
        a.today=a.now=a.qty=None
        if a.cmd=='decline': a.reply='no'
        if a.cmd=='log': return t.cmd_log(a)
        require(not MARKER.exists(),'An interrupted ledger update needs review. Do not retry.')
        # Windows releases this exclusive byte-range lock if the process exits.
        import msvcrt
        with LOCK.open('a+b') as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            if a.cmd=='flatten':
                PENDING.unlink(missing_ok=True)
                require(re.fullmatch(r'[A-Z]{1,5}([.\-][A-Z]{1,2})?',a.symbol.upper()),'Invalid ticker.')
                return t.cmd_flatten(a)
            require(read(Path(a.orders)).get('paper') is True,'Paper proposals only.')
            if a.cmd=='show':
                if Path(a.risk).exists(): require(read(Path(a.risk)).get('paper') is True,'Require a paper risk check.')
                return t.cmd_show(a)
            if a.cmd=='decline':
                PENDING.unlink(missing_ok=True)
                return t.cmd_decline(a)
            if a.cmd=='review':
                PENDING.unlink(missing_ok=True)
                review(t,a)
            else:
                simulate(t,a)
        return 0
    except Exception as exc:
        print('Paper action blocked:',str(exc),file=sys.stderr)
        return 1
