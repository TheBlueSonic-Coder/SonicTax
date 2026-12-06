"""Mechanical split preparation from complete broker legs and quantities only."""
import re
from collections import defaultdict
from decimal import Decimal, Context, localcontext
from fractions import Fraction
from .preparation import decode_source_attributes
from .corporate_actions import ShareSplit
from .models import PoolKey,SourceRef
from .database import _day,_timestamp_day


def source_split_ratio(attributes):
    if attributes.get('type') not in ('FS','RS'):
        return None
    text=attributes.get('description','')+' '+attributes.get('actionDescription','')
    ratios={(int(n),int(d)) for n,d in re.findall(r'\bSPLIT\s+(\d+)\s+FOR\s+(\d+)\b',text.upper()) if int(n)>0 and int(d)>0}
    return next(iter(ratios)) if len(ratios)==1 else None


def prepare_source_splits(db,selected,profile):
    with localcontext(Context(prec=200)):
        return _prepare_source_splits(db,selected,profile)


def _prepare_source_splits(db,selected,profile):
    """Return exact splits, pool mappings, non-posting option split refs, issues.

    Type/description alone is insufficient: verify source quantities against
    original executions/openings and validated custody movements, zero cash and
    every source leg. Rounded paired deliveries use the existing staged adapter;
    no UK allocation, acquisition or transferred cost is created here.
    """
    kinds=dict(db.execute('SELECT id,kind FROM broker_transactions'))
    raw={SourceRef(str(t),str(v)):decode_source_attributes(a) for t,(v,a,_) in selected.items()}
    actions=defaultdict(list)
    for r,a in raw.items():
        if kinds[int(r.canonical_id)]=='corporate_action' and a.get('actionID'):
            actions[a['actionID']].append((r,a))
    from cgt_db.security_transfers import transfers
    from .transfer_history import review_status
    custody = transfers(db) if actions else ()
    transfer_problems = review_status(db, profile, profile.complete_through,
        share_calculation=True)[2] if custody else ()
    invalid_transfers = {row.attributes.get('conid') for row, reason in transfer_problems}
    mappings=dict(profile.pool_mappings);splits=[];option_refs={};issues={};deltas=defaultdict(Decimal)
    blocked=set()
    ordered=sorted(actions.items(),key=lambda item:(_timestamp_day(item[1][0][1].get('dateTime'),'action'),item[0]))
    for action,legs in ordered:
        day=_timestamp_day(legs[0][1].get('dateTime'),'action')
        if not profile.history_start<=day<=profile.complete_through:
            continue
        ratio=source_split_ratio(legs[0][1])
        refs=tuple(r for r,a in legs)
        conids={a.get('conid') for r,a in legs}
        reason='Corporate action {} needs explicit supported treatment/cost facts; no allocation inferred'.format(legs[0][1].get('type','unknown'))
        if ratio and all(a.get('assetCategory')=='OPT' and source_split_ratio(a)==ratio for r,a in legs):
            option_refs.update({r:'Broker option split retained for exact option identity reconstruction; no share posting' for r,a in legs})
            continue
        if (not ratio or any(a.get('assetCategory')!='STK' or a.get('subCategory') not in ('COMMON','ETF') or
                source_split_ratio(a)!=ratio or _timestamp_day(a.get('dateTime'),'action')!=day or
                not a.get('quantity') or any(not a.get(f) or Decimal(a[f])!=0 for f in ('amount','proceeds','value')) for r,a in legs)):
            issues.update({r:reason for r in refs});blocked.update(conids);continue
        by_account=defaultdict(list)
        for r,a in legs:by_account[a.get('accountId')].append((r,a))
        valid=True;old_conids=set();new_conids=set();postings=[];rounded_delivery=None
        for account,group in by_account.items():
            negatives=[(r,a) for r,a in group if Decimal(a['quantity'])<0]
            positives=[(r,a) for r,a in group if Decimal(a['quantity'])>0]
            if len(group)==1 and len(positives)==1:
                old_conid=new_conid=group[0][1]['conid']
            elif len(group)==2 and len(negatives)==1 and len(positives)==1:
                old_conid=negatives[0][1]['conid'];new_conid=positives[0][1]['conid']
            else:valid=False;break
            if old_conid in blocked or new_conid in blocked:valid=False;break
            if {old_conid,new_conid} & invalid_transfers:valid=False;break
            old_conids.add(old_conid);new_conids.add(new_conid)
            before=deltas[account,old_conid]
            for row in custody:
                a=row.attributes
                if row.identity[1]!=account or a.get('conid') not in (old_conid,new_conid):continue
                when=_day(a['date'],'custody movement')
                if when==day:valid=False;break
                if profile.history_start<=when<day:
                    # A pre-existing replacement holding cannot be silently
                    # merged. Reciprocal internal OUT/IN legs retain accounts.
                    if new_conid!=old_conid and a['conid']==new_conid:valid=False;break
                    before+=Decimal(a['quantity'])
            for r,a in raw.items():
                if kinds[int(r.canonical_id)]=='trade' and a.get('assetCategory')=='STK' and a.get('accountId')==account and a.get('conid')==old_conid:
                    when=_day(a.get('tradeDate'),'prior execution')
                    if when==day:valid=False;break  # no inferred intraday action order
                    if profile.history_start<=when<day:before+=Decimal(a['quantity'])
            pool=mappings.get(old_conid,('IBKR:conid:'+old_conid,'ordinary'))
            openings=[p for p in profile.opening_positions if (p.key.company_id,p.key.share_class)==pool]
            if openings:
                origins=[c for c,p in profile.pool_mappings.items() if p==pool]
                if old_conid in origins or not origins:
                    if len(by_account)!=1 or len(origins)>1:valid=False;break
                    before+=sum((p.quantity for p in openings),Decimal(0))
            if before<=0:valid=False;break
            if negatives and -Decimal(negatives[0][1]['quantity'])!=before:valid=False;break
            expected=Fraction(before)*Fraction(*ratio)
            delivered=(Fraction(Decimal(positives[0][1]['quantity'])) if negatives else
                       Fraction(before)+Fraction(Decimal(positives[0][1]['quantity'])))
            if expected!=delivered:
                if not negatives or len(by_account)!=1:valid=False;break
                # Keep the ratio and original source quantity. The existing
                # database adapter verifies prior holdings and half-quantum
                # precision, and stages the unchanged Section 104 cost.
                rounded_delivery=Decimal(positives[0][1]['quantity'])
            if new_conid!=old_conid:
                occupied=any(kinds[int(r.canonical_id)]=='trade' and a.get('accountId')==account and a.get('conid')==new_conid and _day(a.get('tradeDate'),'new identity')<day for r,a in raw.items())
                if occupied:valid=False;break
            postings.extend((account,a['conid'],Decimal(a['quantity'])) for r,a in group)
        if len(old_conids)!=1 or len(new_conids)!=1:valid=False
        if valid:
            old=next(iter(old_conids));new=next(iter(new_conids));pool=mappings.get(old,('IBKR:conid:'+old,'ordinary'))
            if new in mappings and mappings[new]!=pool:valid=False
        if not valid:
            issues.update({r:'Split requires unambiguous prior quantity, exact source precision and compatible pool identities; save an explicit split/delivery fact if broker evidence is insufficient' for r in refs})
            blocked.update(conids);continue
        mappings[old]=pool;mappings[new]=pool
        splits.append(ShareSplit(action,PoolKey(profile.owner_id,profile.capacity,*pool),day,ratio[0],ratio[1],refs,True,
            rounded_delivery,'Automatic complete broker removal/delivery; original source precision and ratio retained' if rounded_delivery is not None else ''))
        for account,conid,qty in postings:deltas[account,conid]+=qty
    return tuple(splits),mappings,option_refs,issues
