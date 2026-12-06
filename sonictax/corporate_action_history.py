# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Read-only corporate-action grouping and status shared by both interfaces."""
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date
from decimal import Decimal

from cgt_matching.database import _day, _timestamp_day
from cgt_matching.models import SourceRef
from cgt_matching.sa108_reporting import validate_calculation_year
from cgt_matching.source_resolution import application_versions
from cgt_matching.corporate_actions import broker_action_type_label
from cgt_matching.rights_lifecycle import rights_lifecycles


def fact_refs(fact):
    return set(getattr(fact, 'source_refs', ())) | ({fact.source} if getattr(fact, 'source', None) else set())


def action_history(db, data, profile, *, include_option_splits=False, review_result=None):
    """Group selected broker legs, keeping different event types and accounts apart."""
    (selected, _), pending = application_versions(db, profile, omit_pending=True)
    groups = defaultdict(list)
    names_by_conid = {}
    for source in data['sources'].values():
        a = source['attrs']
        if source['kind'] == 'trade' and a.get('assetCategory') == 'STK' and a.get('description'):
            names_by_conid.setdefault(a.get('conid'), a['description'])
    def investment_name(a):
        symbol = a.get('symbol', '')
        match = re.search(r'\(' + re.escape(symbol) + r',\s*([^,()]+),', a.get('description', '')) if symbol else None
        name = match.group(1).strip() if match else names_by_conid.get(a.get('conid'))
        return name + ' (' + symbol + ')' if name and name != symbol else symbol
    for tid, (vid, _, unused) in selected.items():
        ref = SourceRef(str(tid), str(vid))
        source = data['sources'][tid, vid]
        if source['kind'] != 'corporate_action':
            continue
        a = source['attrs']
        day = _timestamp_day(a.get('dateTime'), 'corporate action')
        key = (source['account'], day, a.get('actionID') or str(tid), a.get('type'), a.get('assetCategory'))
        groups[key].append((ref, a))
    splits, issues = (), {}
    if review_result is None and profile and not pending:
        from cgt_matching.application_actions import prepare_source_splits
        from cgt_matching.application_confirmations import verified_statement_frontier
        try:
            profile = replace(profile, complete_through=verified_statement_frontier(db, profile))
            splits, unused, unused, issues = prepare_source_splits(db, selected, profile)
        except ValueError:
            # Unrelated history gates must not hide imported events or saved answers.
            pass
    prepared = {frozenset(s.source_refs) for s in splits}
    option_splits = {}
    if review_result is None and profile and include_option_splits and not pending:
        from cgt_matching.application_actions import source_split_ratio
        from cgt_matching.application_identities import source_option_identities
        from cgt_matching.application_options import load_option_confirmations

        eligible = defaultdict(list)
        for key, legs in groups.items():
            if key[4] == 'OPT' and key[1] <= profile.complete_through:
                for ref, attrs in legs:
                    ratio = source_split_ratio(attrs)
                    if ratio:
                        eligible[attrs.get('accountId'), attrs.get('conid')].append((ref, ratio))
        if eligible:
            try:
                options = load_option_confirmations(db)
                explicit = options.identity_reviews if options else ()
                identities, _ = source_option_identities(db, selected, profile.complete_through, explicit)
            except ValueError:
                identities, explicit = (), ()
            for identity in identities[len(explicit):]:
                contract = identity.reconciliation_contract
                legs = eligible[contract.account_id, contract.conid]
                # Of the automatic identities, only broker splits normalise quantities.
                if identity.quantity_normalisations and len(legs) == 1:
                    ref, ratio = legs[0]
                    option_splits[ref] = ratio, identity
    events = []
    reviewed_facts = list(getattr(profile, 'corporate_action_reviews', ()))
    for request in getattr(profile, 'reviewed_requests', {}).values():
        for field in ('share_splits', 'historical_cost_transfers', 'share_distributions', 'pool_cost_reductions', 'capital_event_reviews'):
            reviewed_facts.extend(getattr(request, field, ()))
    selected_refs = {SourceRef(str(t), str(v)) for t, (v, raw, unused) in selected.items()}
    for key, legs in groups.items():
        refs = {r for r, a in legs}
        share_split = next((s for s in splits if key[1] == s.effective_date and refs <= set(s.source_refs)), None)
        option_split = option_splits.get(legs[0][0]) if len(legs) == 1 else None
        facts = tuple(f for f in reviewed_facts if fact_refs(f) & refs)
        old = sorted({investment_name(a) for r, a in legs if Decimal(a.get('quantity') or '0') < 0} - {''})
        new = sorted({investment_name(a) for r, a in legs if Decimal(a.get('quantity') or '0') > 0} - {''})
        names = sorted(set(old + new))
        label = (' / '.join(old) + ' → ' + ' / '.join(new)) if old and new and old != new else ' / '.join(names)
        if not label:
            label = next((a.get('description') for r, a in legs if a.get('description')), 'Investment details unavailable')
        old_symbols = sorted({a.get('symbol') for r, a in legs if a.get('symbol') and Decimal(a.get('quantity') or '0') < 0})
        new_symbols = sorted({a.get('symbol') for r, a in legs if a.get('symbol') and Decimal(a.get('quantity') or '0') > 0})
        ticker_label = (' / '.join(old_symbols) + ' → ' + ' / '.join(new_symbols)) if old_symbols and new_symbols and old_symbols != new_symbols else ' / '.join(sorted(set(old_symbols + new_symbols)))
        kind = key[3]
        route = 'merger' if kind == 'TC' and key[4] == 'STK' and any(Decimal(a.get('quantity') or '0') < 0 for r, a in legs) else 'spinoff' if kind == 'SO' and key[4] == 'STK' else 'removal' if kind == 'DW' and key[4] == 'STK' else None
        if kind == 'DW' and any(a.get('subCategory') == 'RIGHT' for _, a in legs):
            route = None
        annual_only = bool(facts) and not any(f in getattr(profile, 'corporate_action_reviews', ()) for f in facts)
        if annual_only:
            route = None
        target = next((r for r, a in legs if Decimal(a.get('quantity') or '0') < 0), legs[0][0]) if route == 'merger' else next((r for r, a in legs if Decimal(a.get('quantity') or '0') > 0), legs[0][0]) if route == 'spinoff' else legs[0][0]
        events.append(dict(id='ca_' + '_'.join(r.canonical_id + '_' + r.version_id for r in sorted(refs)),
            day=key[1], label=label, ticker_label=ticker_label or label, kind={'FS': 'Stock split', 'RS': 'Consolidation', 'SO': 'Spin-off / share distribution', 'DW': 'Broker removal', 'RI': 'Rights issue', 'TM': 'Treasury bill maturity'}.get(kind, broker_action_type_label(kind) or 'Other corporate action'),
            refs=refs, legs=legs, facts=facts, stale_review=any(not fact_refs(f) <= selected_refs for f in facts), route=route, target=target,
            share_split=share_split, option_split=option_split,
            prepared=frozenset(refs) in prepared, review_candidate=kind in ('FS', 'RS', 'TC', 'SO', 'DW'), issues=tuple(sorted({issues[r] for r in refs if r in issues}))))
    kinds = {tid: data['sources'][tid, vid]['kind'] for tid, (vid, _, _) in selected.items()}
    from cgt_matching.ordinary_lapse_evidence import RIGHTS_ISSUES, issuer_lapse_evidence, ordinary_lapse_terms
    from cgt_matching.rights_treatment import broker_day
    combined = []
    exclusions = {item.event_id: item for item in review_result.partial_exclusions} if review_result is not None else {}
    for lifecycle in rights_lifecycles(selected, kinds):
        original = next(event for event in events if lifecycle.allocation.ref in event['refs'])
        event = dict(original, id=lifecycle.id, refs=lifecycle.refs, rights=lifecycle,
                     legs=tuple((leg.ref, leg.attrs) for leg in lifecycle.legs),
                     route=None, review_candidate=bool(lifecycle.parent_conids), kind='Rights issue',
                     issues=original['issues'] + lifecycle.issues)
        issue = RIGHTS_ISSUES.get(lifecycle.allocation.attrs.get('isin'))
        lapse = (issuer_lapse_evidence(db, lifecycle, issue, broker_day)
                 if review_result is None and issue and issue.record_date else None)
        exclusion = exclusions.get(lifecycle.id)
        verified_expiry = bool(issue and issue.sources and exclusion and
                               lifecycle.refs <= set(exclusion.source_refs) and exclusion.issuer_evidence == issue.sources)
        if lapse or verified_expiry:
            expiry = lapse['expiry'] if lapse else issue.expiry
            event.update(day=expiry, kind='Rights expiry',
                         label=f'{lifecycle.allocation.attrs["symbol"]} rights lifecycle')
        if lapse:
            event['lapse_evidence'] = lapse
        if verified_expiry:
            event['verified_mixed_expiry'] = issue.mixed_subscription
        terms = getattr(profile, 'rights_terms', {}).get(lifecycle.allocation.ref)
        if terms and terms['refs'] == tuple(sorted(lifecycle.refs)):
            event['rights_terms'] = terms
        elif review_result is None:
            event['automatic_lapse_evidence'] = ordinary_lapse_terms(
                db, lifecycle, selected, kinds, broker_day, lapse_evidence=lapse)
        combined.append(event)
    consumed = {ref for event in combined for ref in event['refs']}
    for row in events:
        remaining = row['refs'] - consumed
        if remaining:
            combined.append(dict(row, refs=remaining,
                                 legs=[leg for leg in row['legs'] if leg[0] in remaining]))
    return sorted(combined, key=lambda e: (e['day'], e['id']), reverse=True)


def _option_split_applied(result, identity):
    option = result.option_calculation
    if option is None:
        return False
    replay = {event.source: event for event in option.replay.reconciliation.events}
    normalised = {row.source: row.reconciliation_quantity for row in identity.quantity_normalisations}
    for evidence in identity.evidence:
        event = replay.get(evidence.source)
        if (event is None or event.contract != evidence.contract
                or event.event_kind != evidence.event_kind or event.position_kind != evidence.position_kind
                or event.reconciliation_contract != identity.reconciliation_contract
                or event.identity_review_reason != identity.reason
                or event.quantity != normalised.get(evidence.source, evidence.quantity)):
            return False
    # The reconciled identity must also appear in the affected annual output.
    categories = {item.position_kind for item in identity.evidence}
    for kind in categories:
        category = result.written_options if kind == 'written' else result.purchased_options
        if category.status not in ('calculated', 'qualified'):
            return False
        affected = {item.source for item in identity.evidence
                    if item.position_kind == kind and item.source in normalised}
        if not any(affected.intersection(row.source_refs) for row in category.result.rows):
            return False
    return bool(categories)


def retained_ownership(event):
    from cgt_matching.capital_event_reviews import CapitalEventReview

    return any(isinstance(fact, CapitalEventReview) and fact.kind == 'administrative_removal'
               and fact.confirmed is True for fact in event['facts'])


def _dissolution_status(event, snapshots):
    from cgt_matching.capital_event_reviews import CapitalEventReview

    loss = next((fact for fact in event['facts'] if isinstance(fact, CapitalEventReview)
                 and fact.kind == 'dissolution' and fact.confirmed is True), None)
    if not loss or event['stale_review']:
        return None
    day = loss.effective_date
    year = day.year - (day < date(day.year, 4, 6))
    label = f'{year}/{(year + 1) % 100:02d}'
    result = next((r for r in snapshots if r.tax_year_start == year), None)
    if result is None:
        return '', (f'Saved dissolution. Run {label} Results & Review to check coverage and inclusion.',)
    window = getattr(result, 'provisional_share_window', None)
    if loss in getattr(result, 'dissolution_reviews', ()):
        scope = 'provisional results' if window else 'results'
        return 'Calculated', (f'Dissolution included in current {label} {scope}.',)
    if window and day > window[0]:
        return '', (f'Saved dissolution awaiting matching coverage. Current {label} results include share disposals '
                    f'through {window[0]:%d %b %Y}.',)
    if any(q.code == 'history_coverage' for q in result.shares.requirements):
        return '', (f'Saved dissolution awaiting statement and matching coverage for {label}.',)
    return 'Needs review', (f'Saved dissolution has yet to be included in current {label} results. '
                            'Check the share calculation and its requirements in Results & Review.',)


def treasury_bill_reporting_year(event):
    """Use the broker report date, as the DDS calculation does."""
    try:
        days = {_day(attrs.get('reportDate', ''), 'Treasury bill report date') for _, attrs in event['legs']}
        if len(days) == 1:
            day = days.pop()
            year = day.year - (day < date(day.year, 4, 6))
            validate_calculation_year(year)
            return year
    except ValueError:
        return None
    return None


def calculation_status(event, snapshots):
    """NiceGUI's calculation state, independent of the saved-review indicator."""
    dissolution = _dissolution_status(event, snapshots)
    if dissolution is not None:
        return dissolution
    share_split, option_split = event['share_split'], event['option_split']
    affected = event['refs']
    if option_split:
        affected = affected | {item.source for item in option_split[1].evidence}
    treasury_bill = event['kind'] == 'Treasury bill maturity'
    bill_year = treasury_bill_reporting_year(event) if treasury_bill else None
    if treasury_bill:
        snapshots = tuple(result for result in snapshots if result.tax_year_start == bill_year)
    pending, years, bill_qualifications = set(), set(), set()
    for result in snapshots:
        for name in ('shares', 'offshore_income_gains', 'investment_income', 'written_options', 'purchased_options'):
            pending.update(q.message for q in getattr(result, name).requirements if affected.intersection(q.source_refs))
        if event['day'] > date(result.tax_year_start + 1, 4, 5):
            continue
        share = result.share_calculation
        if event.get('rights'):
            movements = tuple(m for m in getattr(result, 'rights_movements', ()) if set(m.source_refs) == affected)
            verified = tuple(note for kind, ref, note in getattr(result, 'rights_source_reviews', ())
                             if kind == 'nonposting' and ref == event['rights'].allocation.ref)
            if movements or verified:
                return 'Calculated', tuple(dict.fromkeys(verified + tuple(
                    f'{m.trade_date:%d %b %Y} · Quantity change {m.quantity_change} · '
                    f'Pool cost change £{m.cost_change:,.2f} · ' + ' '.join(m.opening_provenance)
                    for m in movements)))
        if (share is not None and not result.shares.technical_error
                and event['legs'][0][1].get('assetCategory') == 'STK'
                and event['legs'][0][1].get('type') in ('FS', 'RS')):
            audit = share.calculation.database_result
            if any(s.effective_date == event['day'] and event['refs'] <= set(s.source_refs)
                   for s in audit.quantity_basis_splits + audit.delivered_share_splits):
                years.add(result.tax_year_start)
        if treasury_bill:
            for bill in getattr(result.investment_income.result, 'treasury_bill_redemptions', ()):
                if event['refs'] == {bill.redemption}:
                    years.add(result.tax_year_start)
                    if bill.qualification:
                        bill_qualifications.add(bill.qualification)
        if option_split and _option_split_applied(result, option_split[1]):
            years.add(result.tax_year_start)
    if pending:
        return 'Needs review', tuple(sorted(pending))
    if event['stale_review']:
        return 'Needs review', ('A saved review refers to an older source version.',)
    if event.get('automatic_lapse_evidence'):
        return 'Prepared', ('Verified issuer and broker evidence supports automatic unpaid-lapse treatment.',)
    if event.get('lapse_evidence'):
        return 'Needs review', ('Imported evidence supports an unexercised lapse. UK tax treatment is pending.',)
    if years:
        labels = ', '.join(f'{y}/{(y + 1) % 100:02d}' for y in sorted(years))
        return 'Calculated', (f'Confirmed in current calculation for {labels}.', *sorted(bill_qualifications))
    if treasury_bill:
        if bill_year is None:
            return 'Needs review', ('Check the broker report date to identify the tax year of this redemption.',)
        label = f'{bill_year}/{(bill_year + 1) % 100:02d}'
        if snapshots:
            return 'Awaiting calculation', (f'Current {label} results have yet to verify this redemption.',)
        return 'Awaiting calculation', (f'Open {label} Results & Review to calculate this redemption.',)
    if share_split or option_split:
        return 'Prepared', ('Source evidence supports a calculation input. Application has yet to be verified.',)
    if event['facts']:
        return '', ('Saved investor decision. No current calculation verifies application for this event here.',)
    if event['route'] or event['review_candidate']:
        if event['legs'][0][1].get('assetCategory') == 'OPT':
            return 'Needs review', event['issues'] or ('The option adjustment lacks sufficient source-linked contract and quantity evidence.',)
        return 'Needs review', event['issues'] or ('More source evidence or a supported treatment is required.',)
    reason = {
        'Rights issue': 'The imported evidence does not identify the affected parent holding.',
    }.get(event['kind'], 'The imported action is outside the supported calculation workflow.')
    return 'Unsupported', (reason,)


def event_status(event, snapshots):
    """A saved answer is not proof of successful calculation; absence of a gate isn't either."""
    pending = []
    applied = set()
    for result in snapshots:
        for name in ('shares', 'offshore_income_gains', 'investment_income', 'written_options', 'purchased_options'):
            for requirement in getattr(result, name).requirements:
                if event['refs'] & set(requirement.source_refs):
                    pending.append(requirement.message)
        share = result.share_calculation
        if share is not None:
            audit = share.calculation.database_result
            for split in audit.quantity_basis_splits + audit.delivered_share_splits:
                if split.effective_date <= date(result.tax_year_start + 1, 4, 5):
                    applied.add(frozenset(split.source_refs))
    if pending:
        return 'Needs review', tuple(sorted(set(pending)))
    if event.get('stale_review'):
        return 'Needs review', ('A saved review refers to an older source version; review the current broker evidence.',)
    if event['facts']:
        return 'Reviewed', ('Saved investor decision; calculation completion is assessed separately.',)
    if frozenset(event['refs']) in applied:
        return 'Automatically calculated', ('Applied split is recorded in a current checked calculation.',)
    if event['prepared']:
        return 'Ready for calculation', ('The existing engine prepared this split; no checked calculation confirms its application yet.',)
    if event['route'] or event.get('review_candidate') and event['issues']:
        return 'Needs review', ('UK treatment and supporting evidence require review.',)
    return 'Status not established', ('Imported broker event; successful calculation has not been established.',)
