"""Read-only preparation for isolated unresolved corporate-action scopes."""
import json
import re
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date
from hashlib import sha256

from .corporate_actions import broker_action_type_label
from .database import CalculationRequest, _day, _decimal, _timestamp_day
from .models import SourceRef
from .option_events import OptionSourceRecord, _normalise
from .rights_lifecycle import rights_lifecycles
from .runner import _json


PARTIAL_EXCLUSION_REASON = 'Outside the partial calculation: unresolved corporate-action dependency'


@dataclass(frozen=True)
class PartialExclusion:
    event_id: str
    holdings: tuple
    source_refs: tuple
    reasons: tuple
    issuer_evidence: tuple = ()
    option_contracts: tuple = ()
    affects_current_year_capital: bool = True
    affects_current_year_income: bool = True
    affected_option_categories: tuple = ()
    transfer_tokens: tuple = ()
    option_keys: tuple = ()  # (account, conid), the option reconciliation identity.
    acknowledgement_evidence: str = ''
    legacy_acknowledgement_compatible: bool = False


@dataclass(frozen=True)
class PartialSharePreparation:
    request: CalculationRequest
    requirements: tuple
    exclusions: tuple


def _evidence_digest(value):
    def encode(item):
        return asdict(item) if is_dataclass(item) else _json(item)

    return sha256(json.dumps(value, default=encode, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _acknowledgement_evidence(db, profile, accounts, share_pools, option_keys, source_refs,
                              custody, linked_facts, year_start):
    """Fingerprint the evidence for this exclusion without binding the whole store."""
    from cgt_db.application import decision_history
    from .transfer_history import _scope

    tokens = {row.token for row in custody}
    ownership_scope = _scope(profile)
    reviews = [
        *linked_facts,
        *(p for p in profile.opening_positions if (p.key.company_id, p.key.share_class) in share_pools.values()),
        *(review for review in profile.securities_transfer_reviews
          if review.get('scope') == ownership_scope and tokens.intersection(review.get('tokens') or ())),
        *(('rights', ref, terms) for ref, terms in profile.rights_terms.items() if ref in source_refs),
        *(('nil-fund-basis', ref, day, note) for (ref, day), note in profile.reporting_fund_nil_adjustments.items()
          if ref in source_refs and year_start <= day <= profile.complete_through),
    ]
    securities = [('STK', conid) for conid in share_pools] + [('OPT', conid) for _, conid in option_keys]
    for kind, conid in sorted(set(securities)):
        key = json.dumps(['IBKR', kind, 'conid', conid], separators=(',', ':'))
        history = decision_history(db, key)
        replaced = {item['supersedes'] for item in history}
        reviews.extend(item for item in history if item['id'] not in replaced
                       and item['effective_from'] <= profile.complete_through.isoformat()
                       and (item['effective_to'] or '9999-12-31') >= profile.history_start.isoformat())

    ownership = (profile.owner_id, profile.capacity, tuple(sorted(accounts)))
    nondefault_pools = {conid: key for conid, key in share_pools.items()
                        if key != ('IBKR:conid:' + conid, 'ordinary')}
    digest = _evidence_digest((ownership, share_pools, sorted(tokens), sorted(_evidence_digest(r) for r in reviews)))
    # Older files bind source versions, accounts implicit in those versions,
    # and issuer evidence. They contain no separate ownership or dependency reviews.
    legacy_compatible = (ownership[:2] == ('investor', 'personal') and bool(accounts)
                         and not (nondefault_pools or tokens or reviews or option_keys))
    return digest, legacy_compatible


def _unknown_action_isolatable(legs, attributes, kinds, profile, incoming):
    """Bound an unfamiliar action to its evidenced account and instrument group."""
    attrs = next(iter(legs.values()))
    account, code = attrs.get('accountId'), attrs.get('type')
    if (account not in profile.taxable_accounts or not code or
            broker_action_type_label(code) not in (None, 'Unknown Event')):
        return False
    action = attrs['actionID']
    leg_ids = {int(ref.canonical_id) for ref in legs}
    conids = {a['conid'] for a in legs.values()}
    if any(a.get('underlyingConid') and a['underlyingConid'] not in conids
           or any(not a.get(field) or _decimal(a, field, signed=True) != 0
                  for field in ('amount', 'proceeds', 'value'))
           for a in legs.values()):
        return False
    # Search all selected source kinds. A differently typed or dated leg, cash
    # posting, or linked book trade cannot be taken as part of a closed group.
    action_keys = {action} | {a['positionActionID'] for a in legs.values() if a.get('positionActionID')}
    if any(tid not in leg_ids and action_keys.intersection((a.get('actionID'), a.get('positionActionID')))
           for tid, a in attributes.items()):
        return False
    day = _timestamp_day(attrs['dateTime'], 'corporate action')
    acquisitions = {a.get('conid') for tid, a in attributes.items()
                    if kinds[tid] == 'trade' and a.get('assetCategory') == 'STK'
                    and a.get('accountId') == account and a.get('transactionType') == 'ExchTrade'
                    and a.get('buySell') == 'BUY' and a.get('conid') in conids
                    and _day(a.get('tradeDate'), 'trade') < day}
    acquisitions.update(row.attributes['conid'] for row in incoming
                        if row.identity[1] == account and _day(row.attributes['date'], 'transfer') < day)
    if not conids <= acquisitions:
        return False
    other_identities = {a.get(field, '').upper() for a in attributes.values()
                        if a.get('assetCategory') == 'STK' and a.get('conid') not in conids
                        for field in ('isin', 'symbol') if a.get(field)}
    for a in legs.values():
        description = (a.get('description', '') + ' ' + a.get('actionDescription', '')).upper()
        words = set(re.findall(r'[A-Z0-9.]+', description))
        if words & other_identities:
            return False
        if len(conids) == 1 and re.search(
                r'\b(?:MERGER|EXCHANGE|CONVERSION|SUCCESSOR|SPIN[ -]?OFF|REORGANISATION|REORGANIZATION|TAKEOVER)\b',
                description):
            return False
    return True


def _affected_option_categories(records, year_start, cutoff):
    """Keep period activity and any position carried into the period in scope."""
    affected, prior_balances = set(), {}
    for ref, attrs in records:
        day = _day(attrs.get('tradeDate'), 'option trade')
        if day > cutoff:
            continue
        try:
            event = _normalise(OptionSourceRecord(ref, attrs), ())
        except ValueError:
            return ('purchased', 'written')
        if day >= year_start:
            affected.add(event.position_kind)
        else:
            key = event.contract, event.position_kind
            change = event.quantity if event.event_kind == 'opening' else -event.quantity
            prior_balances[key] = prior_balances.get(key, 0) + change
    affected.update(kind for (_, kind), balance in prior_balances.items() if balance)
    return tuple(sorted(affected))


def independent_scope(db, selected, attributes, kinds, profile, requirements,
                      bridges, transfers, distributions, reductions, capital_reviews,
                      splits, incoming, year_start, cutoff):
    """Return excluded conids and pool identities only when isolation is proven.

    Include positively linked pools and bridges. Reject unresolved candidate
    links when their reach cannot be established.
    """
    from .ordinary_lapse_evidence import RIGHTS_ISSUES, issuer_lapse_evidence
    from .rights_treatment import broker_day
    if any(r.code != 'source_review' or not r.source_refs for r in requirements):
        return None
    refs = {ref for r in requirements for ref in r.source_refs}
    rights = tuple(event for event in rights_lifecycles(selected, kinds) if event.refs & refs)
    shares = [a for tid, a in attributes.items() if kinds[tid] != 'cash'
              and a.get('assetCategory') == 'STK']
    scope_by_event = {}
    related_patterns = []
    for event in rights:
        issue = RIGHTS_ISSUES.get(event.allocation.attrs.get('isin'))
        lapse = None
        if issue and issue.record_date:
            lapse = issuer_lapse_evidence(db, event, issue, broker_day)
            if not lapse:
                return None
            if issue.related_instruments:
                related_patterns.append(re.compile(issue.related_instruments, re.I))
        if not event.parent_conids or any('more than one allocation' in issue for issue in event.issues):
            return None
        if event.exercised and not any(leg.role in ('delivery', 'warrant') for leg in event.legs):
            return None
        conids = set(event.parent_conids) | {leg.attrs['conid'] for leg in event.legs if leg.attrs.get('conid')}
        terms = profile.rights_terms.get(event.allocation.ref, {})
        issuer_evidence = lapse['sources'] if lapse else tuple(
            (name, str(value)) for name, value in sorted(terms.items()) if name != 'refs')
        scope_by_event[event.id] = (event.refs, conids, issuer_evidence)
    remaining = refs - {ref for event in rights for ref in event.refs}
    while remaining:
        ref = min(remaining)
        tid = int(ref.canonical_id)
        attrs = attributes[tid]
        if (kinds[tid] != 'corporate_action' or attrs.get('assetCategory') != 'STK'
                or not attrs.get('actionID') or attrs.get('accountId') not in profile.taxable_accounts):
            return None
        fields = ('accountId', 'dateTime', 'actionID', 'type', 'assetCategory')
        legs = {SourceRef(str(key), str(selected[key][0])): a for key, a in attributes.items()
                if kinds[key] == 'corporate_action' and
                all(a.get(field) == attrs.get(field) for field in fields)}
        conids = {a.get('conid') for a in legs.values()}
        if None in conids or '' in conids or not legs.keys() <= remaining:
            return None
        if attrs['type'] == 'TC':
            quantities = [_decimal(a, 'quantity', signed=True) for a in legs.values()]
            if len(legs) != 2 or len(conids) != 2 or not min(quantities) < 0 < max(quantities):
                return None
        elif attrs['type'] in ('FS', 'RS'):
            if len(conids) != 1:
                return None
        elif not _unknown_action_isolatable(legs, attributes, kinds, profile, incoming):
            return None
        event_id = 'ca_' + '_'.join(r.canonical_id + '_' + r.version_id for r in sorted(legs))
        scope_by_event[event_id] = (frozenset(legs), conids, ())
        remaining.difference_update(legs)
    if not scope_by_event:
        return None

    def pool(conid):
        return profile.pool_mappings.get(conid, ('IBKR:conid:' + conid, 'ordinary'))

    def identity(attrs):
        conid = attrs.get('conid')
        if conid and attrs.get('assetCategory') == 'OPT':
            return attrs.get('accountId', ''), conid
        return conid if attrs.get('assetCategory') == 'STK' else None

    links, evidence_links = [], []
    bridge_sources = set()
    for bridge in bridges:
        sources = (bridge.share_source, bridge.assignment_source,
                   *(a.source for a in bridge.premium_allocations))
        bridge_sources.update(sources)
        linked = {identity(attributes[int(ref.canonical_id)]) for ref in sources} - {None, ''}
        links.append(linked)
        evidence_links.append((linked, bridge))
    if bridges:
        from .application_options import load_option_confirmations
        option_profile = load_option_confirmations(db)
        for review in option_profile.identity_reviews if option_profile else ():
            contract = review.reconciliation_contract
            linked = {(contract.account_id, contract.conid)} | {
                (item.contract.account_id, item.contract.conid) for item in review.evidence}
            links.append(linked)
            evidence_links.append((linked, review))
    reviewed_sources = set()
    conids_by_pool = {}
    for attrs in shares:
        if attrs.get('conid'):
            conids_by_pool.setdefault(pool(attrs['conid']), set()).add(attrs['conid'])
    unbounded_pools = set()
    for transfer in transfers:
        keys = {(key.company_id, key.share_class) for key in (transfer.parent_key, transfer.child_key)}
        if not keys <= set(conids_by_pool):
            unbounded_pools.update(keys)
            continue
        reviewed_sources.update(transfer.source_refs)
        linked = set().union(*(conids_by_pool[key] for key in keys))
        links.append(linked)
        evidence_links.append((linked, transfer))

    def expand(identities):
        while True:
            conids = {item for item in identities if isinstance(item, str)}
            pools = {pool(conid) for conid in conids}
            isins = {a['isin'] for a in shares if a.get('conid') in conids and a.get('isin')}
            aliases = {c for c in profile.pool_mappings if pool(c) in pools}
            aliases.update(a['conid'] for a in shares if a.get('conid')
                           and (pool(a['conid']) in pools or a.get('isin') in isins))
            aliases.update(item for link in links if link & identities for item in link)
            if aliases <= identities:
                return
            identities.update(aliases)

    for _, identities, _ in scope_by_event.values():
        expand(identities)
    identities = set().union(*(items for _, items, _ in scope_by_event.values()))
    conids = {item for item in identities if isinstance(item, str)}
    pools = {pool(conid) for conid in conids}
    if pools & unbounded_pools:
        return None
    isins = {a['isin'] for a in shares if a.get('conid') in conids and a.get('isin')}

    source_ids = {tid for tid, a in attributes.items()
                  if identity(a) in identities or (kinds[tid] == 'cash' and a.get('conid') in conids)}
    event_refs = {ref for refs, _, _ in scope_by_event.values() for ref in refs}
    action_ids = {selected[int(ref.canonical_id)][2] for ref in event_refs} - {None, ''}
    symbols = {a['symbol'] for a in shares if a.get('conid') in conids and a.get('symbol')}
    for tid, a in attributes.items():
        ref = SourceRef(str(tid), str(selected[tid][0]))
        kind = kinds[tid]
        if kind == 'corporate_action' and ref not in event_refs | reviewed_sources:
            description = a.get('description', '') + ' ' + a.get('actionDescription', '')
            named = set(re.findall(r'[A-Z0-9]+', description.upper()))
            if (tid in source_ids or a.get('underlyingConid') in conids or selected[tid][2] in action_ids
                    or any(pattern.search(description) for pattern in related_patterns) or named & (isins | symbols)):
                return None
        if kind == 'trade' and a.get('assetCategory') == 'OPT' and ref not in bridge_sources and (
                tid in source_ids or a.get('underlyingConid') in conids or a.get('underlyingSymbol') in symbols
                or any(pattern.search(a.get('underlyingSymbol', '')) for pattern in related_patterns)):
            if set(a.get('notes', '').split(';')) & {'A', 'Ex'} or a.get('positionActionID'):
                return None

    def excluded_source(ref):
        return int(ref.canonical_id) in source_ids

    if any(excluded_source(d.source) or getattr(d, 'parent_conid', '') in conids for d in distributions):
        return None
    if any(excluded_source(r.source) for r in capital_reviews):
        return None
    exclusions = []
    from cgt_db.security_transfers import transfers as custody_rows
    custody = tuple(row for row in custody_rows(db) if row.identity[1] in profile.taxable_accounts
                    and _day(row.attributes['date'], 'transfer') <= profile.complete_through)

    def affects_period(ref, *, income=False):
        tid = int(ref.canonical_id)
        attrs = attributes[tid]
        if income and kinds[tid] == 'cash':
            stamp = attrs.get('dateTime') or attrs.get('reportDate') or ''
            day = _day(stamp[:9], 'cash event')
            return year_start <= day <= min(profile.complete_through, date(year_start.year + 1, 4, 5))
        elif not income and kinds[tid] == 'corporate_action':
            day = _timestamp_day(attrs.get('dateTime'), 'corporate action')
        elif not income and kinds[tid] == 'trade' and attrs.get('buySell') == 'SELL':
            day = _day(attrs.get('tradeDate'), 'trade')
        else:
            return False
        return year_start <= day <= cutoff

    for event_id, (event_refs, event_identities, evidence) in sorted(scope_by_event.items()):
        event_conids = {item for item in event_identities if isinstance(item, str)}
        option_keys = tuple(sorted(item for item in event_identities if isinstance(item, tuple)))
        option_conids = {conid for _, conid in option_keys}
        related = {SourceRef(str(tid), str(selected[tid][0])) for tid, a in attributes.items()
                   if identity(a) in event_identities or (kinds[tid] == 'cash' and a.get('conid') in event_conids)}
        affected_refs = event_refs | related
        labels = tuple((conid, tuple(sorted({attributes[int(ref.canonical_id)]['symbol']
                        for ref in affected_refs if attributes[int(ref.canonical_id)].get('conid') == conid
                        and attributes[int(ref.canonical_id)].get('symbol')})))
                       for conid in sorted(event_conids | option_conids))
        options = tuple((ref, attributes[int(ref.canonical_id)]) for ref in sorted(affected_refs)
                        if kinds[int(ref.canonical_id)] == 'trade'
                        and attributes[int(ref.canonical_id)].get('assetCategory') == 'OPT')
        event_custody = tuple(row for row in custody if row.attributes.get('conid') in event_conids)
        accounts = {attributes[int(ref.canonical_id)].get('accountId') for ref in affected_refs}
        accounts.update(row.identity[1] for row in event_custody)
        event_pools = {conid: pool(conid) for conid in sorted(event_conids)}
        facts = [fact for linked, fact in evidence_links if linked & event_identities]
        facts.extend(f for f in (*splits, *reductions) if (f.key.company_id, f.key.share_class) in event_pools.values())
        fingerprint, legacy_compatible = _acknowledgement_evidence(
            db, profile, accounts - {None, ''}, event_pools, option_keys, affected_refs, event_custody, facts, year_start)
        exclusions.append(PartialExclusion(event_id, labels, tuple(sorted(affected_refs)),
            tuple(sorted({r.message for r in requirements if event_refs.intersection(r.source_refs)})), evidence,
            tuple(sorted(option_conids)),
            any(affects_period(ref) for ref in affected_refs),
            any(affects_period(ref, income=True) for ref in affected_refs),
            _affected_option_categories(options, year_start, cutoff),
            tuple(row.token for row in incoming if row.attributes['conid'] in event_conids),
            option_keys, fingerprint, legacy_compatible))
    return conids, pools, tuple(exclusions)
