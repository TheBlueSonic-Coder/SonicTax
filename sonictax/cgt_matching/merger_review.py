"""Source-bound investor review for the existing complete exchange adapter."""
import json
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

from .application_confirmations import load_share_confirmations, save_share_confirmations
from .database import _timestamp_day
from .models import PoolKey, SourceRef
from .preparation import HistoricalCostTransfer


def merger_evidence(db, profile, ref):
    from .merger_reconciliation import reconcile_merger
    reconciliation = reconcile_merger(db, profile, ref)
    if reconciliation.save_blockers:
        raise ValueError('; '.join(reconciliation.save_blockers))
    if reconciliation.status == 'Unsupported' or len(reconciliation.surrendered) != 1 or len(reconciliation.received) != 1:
        raise ValueError('; '.join(reconciliation.reasons))
    return reconciliation.surrendered[0], reconciliation.received[0], reconciliation.ratio


def save_merger_carryover(db, ref, numerator, denominator, evidence, confirmed, fraction_confirmed,
                          *, expected_revision=None):
    profile = load_share_confirmations(db)
    if profile is None:
        raise ValueError('Save investor scope first')
    old, new, source_ratio = merger_evidence(db, profile, ref)
    if not confirmed or not fraction_confirmed:
        raise ValueError('Confirm the UK treatment and final delivered shares without missing cash')
    if not isinstance(evidence, str):
        raise ValueError('Additional notes must be text')
    if not isinstance(numerator, int) or not isinstance(denominator, int) or numerator <= 0 or denominator <= 0:
        raise ValueError('Enter a positive whole-number exchange ratio')
    if source_ratio and Fraction(*source_ratio) != Fraction(numerator, denominator):
        raise ValueError('The entered ratio disagrees with the broker terms')
    old_qty, new_qty = Decimal(old[1]['quantity']).copy_negate(), Decimal(new[1]['quantity'])
    if Fraction(old_qty) * Fraction(numerator, denominator) != Fraction(new_qty):
        raise ValueError('Delivered quantity does not equal the confirmed ratio; fractional or cash settlement needs separate review')
    day = _timestamp_day(old[1]['dateTime'], 'merger')
    from cgt_db.application import classification_at, investments
    catalogue = investments(db)
    for unused_ref, attrs in (old, new):
        security_key = json.dumps(['IBKR', 'STK', 'conid', attrs['conid']], separators=(',', ':'))
        classification = classification_at(db, security_key, day, catalogue)
        if not classification or classification['tax_treatment'] not in ('capital', 'offshore_income_gain'):
            raise ValueError('Confirm a supported investment treatment for {} before reviewing the exchange'.format(attrs.get('symbol') or attrs['conid']))
    year = day.year - (day.month < 4 or (day.month == 4 and day.day < 6))
    if year in profile.reviewed_requests:
        raise ValueError('This year has closed reviewed inputs; reconcile those before replacing its accepted calculation')
    def key(attrs):
        return PoolKey(profile.owner_id, profile.capacity,
            *profile.pool_mappings.get(attrs['conid'], ('IBKR:conid:' + attrs['conid'], 'ordinary')))
    refs = (old[0], new[0])
    provenance = ('Investor confirmed qualifying UK share exchange and final delivered shares without cash; '
                  'action {}; sources {}:{} and {}:{}; ratio {} for {}').format(
                      old[1]['actionID'], old[0].canonical_id, old[0].version_id,
                      new[0].canonical_id, new[0].version_id, numerator, denominator)
    if evidence.strip():
        # Retain the existing notes suffix so older saved reviews remain editable.
        provenance += '; evidence: ' + evidence.strip()
    fact = HistoricalCostTransfer(key(old[1]), key(new[1]), day, new_qty, None, refs, provenance, True)
    overlapping = [f for f in profile.corporate_action_reviews
                   if set(getattr(f, 'source_refs', ())) & set(refs) or getattr(f, 'source', None) in refs]
    if any(type(f) is not HistoricalCostTransfer or set(f.source_refs) != set(refs) or
           not f.entire_parent_holding for f in overlapping):
        raise ValueError('Another saved corporate-action decision uses these sources; review it before replacing it')
    existing = tuple(f for f in profile.corporate_action_reviews if f not in overlapping)
    save_share_confirmations(db, replace(profile, corporate_action_reviews=existing + (fact,)),
                             expected_revision=expected_revision)
