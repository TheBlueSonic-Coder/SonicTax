"""Explicit, source-bound exceptions for administrative removals and dissolution.

No broker label, company name or requested tax year establishes a tax event.
The existing matcher consumes the reviewed dated disposal and derives its cost.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from .preparation import decode_source_attributes
from .models import SourceRef, PoolKey, Transaction


@dataclass(frozen=True)
class CapitalEventReview:
    source: SourceRef
    kind: str
    effective_date: date
    quantity: Decimal
    proceeds_gbp: Decimal
    evidence: str
    owner_id: str
    capacity: str
    confirmed: bool


def validate_reviews(db, reviews, owner_id, capacity, selections, through):
    from .database import DatabaseAdapterError, _timestamp_day
    from .engine import _number
    result, used = [], set()
    for review in reviews:
        if not isinstance(review, CapitalEventReview):
            raise DatabaseAdapterError('Capital event review: use a supported source-bound decision')
        if type(review.effective_date) is not date:
            raise DatabaseAdapterError('Capital event review: supply the documented effective date')
        if review.effective_date > through:
            continue  # A later legal event must not contaminate an earlier year.
        if ((review.source, review.kind) in used or review.kind not in ('administrative_removal','dissolution')
                or review.confirmed is not True or not isinstance(review.evidence,str) or not review.evidence.strip()
                or (review.owner_id, review.capacity) != (owner_id,capacity)):
            raise DatabaseAdapterError('Capital event review: duplicate, unconfirmed or changed ownership/evidence scope')
        used.add((review.source, review.kind))
        try:
            _number(review.quantity,positive=True)
            _number(review.proceeds_gbp)
            tid,vid=int(review.source.canonical_id),int(review.source.version_id)
        except (ValueError,TypeError) as error:
            raise DatabaseAdapterError('Capital event review: invalid exact quantity, proceeds or source reference') from error
        row=db.execute('SELECT t.kind,v.attributes_json FROM source_versions v JOIN broker_transactions t '
            'ON t.id=v.transaction_id WHERE t.id=? AND v.id=?',(tid,vid)).fetchone()
        choice=selections.get(tid)
        if row is None or choice is None or str(choice[0]) != review.source.version_id:
            raise DatabaseAdapterError('Capital event review: source version changed; review the selected broker record')
        attrs=decode_source_attributes(row[1])
        if (row[0]!='corporate_action' or attrs.get('type')!='DW' or attrs.get('assetCategory')!='STK'
                or not attrs.get('conid') or Decimal(attrs.get('quantity','0'))>=0
                or any(Decimal(attrs.get(f,'0') or '0')!=0 for f in ('proceeds','amount','value'))):
            raise DatabaseAdapterError('Capital event review: this bounded exception needs an identified zero-cash securities removal')
        broker_day=_timestamp_day(attrs['dateTime'],'broker removal')
        if review.kind=='administrative_removal':
            if (review.effective_date != broker_day or review.quantity != -Decimal(attrs['quantity'])
                    or review.proceeds_gbp != 0):
                raise DatabaseAdapterError('Capital event review: retained-rights decision must preserve exact broker removal date/quantity')
        elif not broker_day < review.effective_date <= date.today():
            raise DatabaseAdapterError('Capital event review: use an occurred, documented dissolution date after the broker removal')
        result.append(review)
    admins={r.source for r in result if r.kind=='administrative_removal'}
    if any(r.kind=='dissolution' and r.source not in admins for r in result):
        raise DatabaseAdapterError('Capital event review: first document why the broker removal did not dispose of the tax holding')
    return tuple(result)


def save_capital_event(db, source, kind, effective_date, quantity, proceeds_gbp, evidence, confirmed, expected_scope,
                       *, expected_revision=None):
    from .application_confirmations import load_share_confirmations,save_share_confirmations
    from .transfer_history import _scope
    profile=load_share_confirmations(db)
    if profile is None or _scope(profile)!=expected_scope:
        raise ValueError('Investor/account scope changed; reopen the event review')
    review=CapitalEventReview(source,kind,effective_date,quantity,proceeds_gbp,evidence,
        profile.owner_id,profile.capacity,confirmed)
    prior=tuple(r for r in profile.corporate_action_reviews if not
        (isinstance(r,CapitalEventReview) and r.source==source and r.kind==kind))
    from .source_resolution import application_versions
    selected,unused=application_versions(db,profile)
    validate_reviews(db,tuple(r for r in prior if isinstance(r,CapitalEventReview))+(review,),
        profile.owner_id,profile.capacity,selected,date.max)
    save_share_confirmations(db,replace(profile,corporate_action_reviews=prior+(review,)),
                             expected_revision=expected_revision)


def disposal_inputs(db,request,selected,transactions,openings):
    from .database import DatabaseAdapterError
    owners={(a.owner_id,a.capacity) for a in request.account_assignments.values()}
    if not request.capital_event_reviews:
        return (),()
    if len(owners)!=1:
        raise DatabaseAdapterError('Capital event review: use one confirmed investor/capacity')
    owner,capacity=next(iter(owners))
    reviews=validate_reviews(db,request.capital_event_reviews,owner,capacity,selected,request.coverage.complete_through)
    additions=[]
    dissolved_pools=set()
    for review in reviews:
        tid=int(review.source.canonical_id)
        if tid not in request.nonposting_reviews:
            raise DatabaseAdapterError('Capital event review: original removal requires its source-bound nonposting review')
        if review.kind!='dissolution' or review.effective_date>request.disposals_through:
            continue
        attrs=decode_source_attributes(selected[tid][1]);security=request.security_assignments.get(('STK',attrs['conid']))
        if security is None or not security.ordinary_share_confirmed:
            raise DatabaseAdapterError('Capital event review: confirm the investment treatment for this security')
        key=PoolKey(owner,capacity,security.company_id,security.share_class)
        if key in dissolved_pools:
            raise DatabaseAdapterError('Capital event review: multiple dissolutions of the same retained tax holding need separate reconciliation')
        if (any(t.key==key and t.trade_date>=review.effective_date for t in transactions) or
                any(s.key==key for s in request.share_splits) or
                any(r.key==key for r in request.pool_cost_reductions) or
                any(key in (r.parent_key,r.child_key) for r in request.historical_cost_transfers)):
            raise DatabaseAdapterError('Capital event review: later same-security activity or combined adjustments need separate reconciliation')
        additions.append(Transaction(review.source,key,review.effective_date,'sell',review.quantity,
            review.proceeds_gbp,Decimal(0),attrs['accountId']))
        dissolved_pools.add(key)
    return tuple(additions),reviews
