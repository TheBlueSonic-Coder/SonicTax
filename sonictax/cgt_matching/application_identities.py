"""Source-backed option continuity; original terms and explicit decisions retained."""
from dataclasses import replace
from fractions import Fraction
from decimal import Decimal,localcontext,Context
from .preparation import decode_source_attributes
from .application_actions import source_split_ratio
from .database import _timestamp_day
from .option_events import (_normalise,OptionSourceRecord,ReviewedOptionIdentity,
    ReviewedOptionIdentityEvent,ReviewedOptionQuantityNormalisation)


def source_option_identities(db,selected,cutoff,explicit=()):
    """Add only complete split adjustments proved by source ratio and quantities.

    Fully offset strike-only or underlying-ID changes can reuse stable broker identity.
    Other changes and unsupported deliverables retain explicit identity review.
    Every generated input binds to the selected versions and original identities.
    """
    kinds=dict(db.execute('SELECT id,kind FROM broker_transactions'))
    groups={};actions={};action_keys=set()
    for tid,(vid,payload,_) in selected.items():
        a=decode_source_attributes(payload)
        if a.get('assetCategory')!='OPT':continue
        if kinds[tid]=='corporate_action' and _timestamp_day(a.get('dateTime'),'option action')<=cutoff:
            action_keys.add((a.get('accountId'),a.get('conid')))
        if kinds[tid]=='corporate_action' and source_split_ratio(a):
            day=_timestamp_day(a.get('dateTime'),'option split')
            if day<=cutoff:actions.setdefault((a.get('accountId'),a.get('conid')),[]).append((day,a))
        elif kinds[tid]=='trade':
            from .models import SourceRef
            try:e=_normalise(OptionSourceRecord(SourceRef(str(tid),str(vid)),a),())
            except ValueError:continue
            if e.event_date<=cutoff:groups.setdefault((e.contract.account_id,e.contract.conid),[]).append(e)
    occupied={(r.reconciliation_contract.account_id,r.reconciliation_contract.conid) for r in explicit}
    automatic=[]
    for key,legs in actions.items():
        if key in occupied or len(legs)!=1:continue
        day,a=legs[0];ratio=source_split_ratio(a);events=groups.get(key,[])
        before=[e for e in events if e.event_date<day];after=[e for e in events if e.event_date>day]
        if not before or not after or any(e.event_date==day for e in events):continue
        original=before[0].contract
        if any(e.contract!=original for e in before):continue
        with localcontext(Context(prec=200)):
            physical=sum((e.source_quantity for e in before),Decimal(0))
        if (not a.get('quantity') or Fraction(Decimal(a['quantity']))!=Fraction(physical)*(Fraction(*ratio)-1) or
                any(not a.get(f) or Decimal(a[f])!=0 for f in ('amount','proceeds','value'))):continue
        valid=True
        for e in after:
            adjusted=replace(e.contract,strike=original.strike)
            if adjusted!=original or Fraction(e.contract.strike)*Fraction(*ratio)!=Fraction(original.strike):valid=False;break
        if not valid:continue
        norms=[]
        for e in after:
            exact=Fraction(e.quantity)/Fraction(*ratio)
            denominator=exact.denominator
            while denominator%2==0:denominator//=2
            while denominator%5==0:denominator//=5
            if denominator!=1:valid=False;break
            with localcontext(Context(prec=200)):quantity=Decimal(exact.numerator)/Decimal(exact.denominator)
            norms.append(ReviewedOptionQuantityNormalisation(e.source,e.quantity,quantity,
                'Exact broker split ratio; original and normalised quantities retained'))
        if not valid:continue
        evidence=tuple(ReviewedOptionIdentityEvent(e.source,e.contract,e.event_kind,e.position_kind,e.quantity) for e in events)
        automatic.append(ReviewedOptionIdentity(evidence,original,
            'Automatic broker option split: complete ratio, zero cash and exact source quantity/strike reconciliation',True,tuple(norms)))
    occupied.update((r.reconciliation_contract.account_id,r.reconciliation_contract.conid) for r in automatic)
    for key, events in groups.items():
        if key in occupied or key in action_keys:continue
        events=sorted(events,key=lambda e:(e.event_date,e.event_time,e.source.canonical_id,e.source.version_id))
        original=events[0].contract
        strikes={e.contract.strike for e in events}
        underlyings={e.contract.underlying_conid for e in events}
        strike_change=len(strikes)==2 and len(underlyings)==1
        underlying_change=len(strikes)==1 and len(underlyings)==2
        if not (strike_change or underlying_change):continue
        if any(replace(e.contract,strike=original.strike,underlying_conid=original.underlying_conid)!=original or
               e.event_kind not in (('opening','closure') if strike_change else ('opening','closure','expiry')) for e in events):continue
        # One dated transition, never interleaved old/new terms. A same-day
        # transition is ambiguous without more specific adjustment evidence.
        def initial_terms(e):
            return (e.contract.strike==original.strike if strike_change else
                    e.contract.underlying_conid==original.underlying_conid)
        later=[e for e in events if not initial_terms(e)]
        earlier=[e for e in events if initial_terms(e)]
        if max(e.event_date for e in earlier)>=min(e.event_date for e in later):continue
        if len({e.position_kind for e in events})!=1:continue
        with localcontext(Context(prec=200)):
            carried=sum((e.quantity if e.event_kind=='opening' else -e.quantity for e in earlier),Decimal(0))
        if carried<=0:continue
        balance=Decimal(0);valid=True
        with localcontext(Context(prec=200)):
            for e in events:
                balance+=e.quantity if e.event_kind=='opening' else -e.quantity
                if balance<0:valid=False;break
        if not valid or balance!=0:continue
        # Raw fields outside the normalised identity can disclose nonstandard
        # deliverables. Do not let stable conid override such evidence.
        raw=[decode_source_attributes(selected[int(e.source.canonical_id)][1]) for e in events]
        if any(any(a.get(f) for f in ('deliverable','deliverables','deliveryType','adjustmentDescription')) or
               a.get('principalAdjustFactor') not in ('','1','1.0',None) or
               a.get('assetCategory')!='OPT' or a.get('subCategory') not in ('','C','P',None)
               for a in raw):continue
        if len({a.get('underlyingSecurityID') for a in raw if a.get('underlyingSecurityID')})>1:continue
        evidence=tuple(ReviewedOptionIdentityEvent(e.source,e.contract,e.event_kind,e.position_kind,e.quantity) for e in events)
        automatic.append(ReviewedOptionIdentity(evidence,original,
            ('Automatic broker strike-only continuity: stable contract and terms, dated transition and fully offset recorded quantities; original strikes retained'
             if strike_change else 'Automatic broker underlying-ID continuity: stable contract and economic terms, dated transition and fully offset recorded quantities; original terms retained'),True))
    return tuple(explicit)+tuple(automatic),frozenset((r.reconciliation_contract.account_id,r.reconciliation_contract.conid) for r in automatic)
