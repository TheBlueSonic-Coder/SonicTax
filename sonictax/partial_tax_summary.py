# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Local acknowledgements and PDF rendering for a published partial calculation."""
from dataclasses import asdict
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.sax.saxutils import escape

from application_store import application_connection
from cgt_db.repository import StaleRevision, database_revision
from share_export import ShareCsvUnavailable, validate_snapshot
from application_presenter import CATEGORIES, result_totals
from personal_tax_inputs import ARISING_BASIS_NOTE, TAX_BASIS_REVIEW_NOTE


def _legacy_scope(item):
    scope = {key: item[key] for key in ('event_id', 'holdings', 'source_refs', 'issuer_evidence', 'option_contracts')}
    if item.get('transfer_tokens'):
        scope['transfer_tokens'] = item['transfer_tokens']
    return scope


def _scope(item):
    return dict(_legacy_scope(item), limitation='unresolved_corporate_action', **{key: item[key] for key in (
        'option_keys', 'affects_current_year_capital', 'affects_current_year_income',
        'affected_option_categories', 'acknowledgement_evidence')})


def _connected_scopes(scopes, event_id):
    """Follow the instruments and exact sources already linked by preparation."""
    by_event = {item['event_id']: item for item in scopes}
    if len(by_event) != len(scopes) or event_id not in by_event:
        raise ValueError('Acknowledgement scope has missing or duplicate events')

    def keys(item):
        return ({('share', conid) for conid, _ in item['holdings'] if conid not in item['option_contracts']}
                | {('option', *key) for key in item.get('option_keys', ())}
                | {('source', ref['canonical_id'], ref['version_id']) for ref in item['source_refs']}
                | {('transfer', *token) for token in item.get('transfer_tokens', ())})

    linked = {event_id}
    evidence = keys(by_event[event_id])
    remaining = {key: keys(item) for key, item in by_event.items() if key != event_id}
    while True:
        matched = {key for key, values in remaining.items() if evidence & values}
        if not matched:
            return [by_event[key] for key in sorted(linked)]
        linked.update(matched)
        for key in matched:
            evidence.update(remaining.pop(key))


def _payload(version, year, method, event_id, scopes):
    record = dict(format_version=version, tax_year=year, fx_method=method,
                  event_id=event_id, scope=scopes)
    return json.dumps(record, sort_keys=True, separators=(',', ':')).encode('utf8')


def _record(directory, result, event_id):
    if result is None or event_id not in {item.event_id for item in result.partial_exclusions}:
        raise ShareCsvUnavailable('A current partial result is required for this event.')
    scope = _connected_scopes([_scope(asdict(item)) for item in result.partial_exclusions], event_id)
    payload = _payload(3, result.tax_year_start, result.fx_method, event_id, scope)
    path = Path(directory) / 'personal-inputs' / 'partial-results' / (sha256(payload).hexdigest() + '.json')
    return path, payload


def _legacy_acknowledged(directory):
    for path in directory.glob('*.json'):
        try:
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != path.stem:
                continue
            record = json.loads(raw)
            if record.get('format_version') in (1, 2):
                event_id = record['event_id']
                scope = _connected_scopes([_legacy_scope(item) for item in record['scope']], event_id)
                yield _payload(2, record['tax_year'], record['fx_method'], event_id, scope)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            continue


def acknowledged_events(directory, result):
    acknowledged = set()
    legacy = None
    exclusions = getattr(result, 'partial_exclusions', ())
    compatible = {item.event_id for item in exclusions if item.legacy_acknowledgement_compatible}
    for exclusion in exclusions:
        path, payload = _record(directory, result, exclusion.event_id)
        try:
            if path.read_bytes() == payload:
                acknowledged.add(exclusion.event_id)
        except FileNotFoundError:
            scope = _connected_scopes([_scope(asdict(item)) for item in exclusions], exclusion.event_id)
            if any(item['event_id'] not in compatible for item in scope):
                continue
            if legacy is None:
                legacy = set(_legacy_acknowledged(path.parent))
            expected = _payload(2, result.tax_year_start, result.fx_method, exclusion.event_id,
                                [_legacy_scope(item) for item in scope])
            if expected in legacy:
                acknowledged.add(exclusion.event_id)
    return frozenset(acknowledged)


def require_current(directory, year, method, result, revision):
    validate_snapshot(directory, year, method, result)
    with application_connection(directory) as db:
        if revision is None or database_revision(db) != revision.digest:
            raise StaleRevision('Saved inputs changed. Update Results & Review before continuing.')


def acknowledge(directory, year, method, result, revision, event_id):
    require_current(directory, year, method, result, revision)
    path, payload = _record(directory, result, event_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
        require_current(directory, year, method, result, revision)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    require_current(directory, year, method, result, revision)


def exclusion_labels(exclusion):
    return tuple(' / '.join(symbols) if symbols else f'IBKR conid {conid}'
                 for conid, symbols in exclusion.holdings)


def current_exclusions(result):
    return tuple(item for item in getattr(result, 'partial_exclusions', ())
                 if item.affects_current_year_capital or item.affects_current_year_income
                 or item.affected_option_categories)


def can_download(result, acknowledged):
    exclusions = current_exclusions(result)
    return (bool(exclusions) and result.partial_coverage is not None
            and bool(investment_figures(result))
            and all(item.event_id in acknowledged for item in exclusions))


def investment_figures(result):
    if result is None:
        return ()
    affected_income = any(item.affects_current_year_income for item in getattr(result, 'partial_exclusions', ()))
    capital_labels = {label for name, label in CATEGORIES if name != 'investment_income'}
    return tuple((label, amount, status) for label, amount, status in result_totals(result)
                 if amount is not None and (label in capital_labels or not affected_income))


def can_download_figures(result, annual_report):
    coverage = getattr(getattr(result, 'option_calculation', None), 'provisional', None)
    return bool(investment_figures(result)) and (not annual_report.get('sa106') or (
        coverage is not None and not current_exclusions(result)))


def investment_pdf(result, *, annual_report=None, investment_only=False, liability_reason='',
                   computation_reference=None, policy_qualifications=(), reporting_reason=''):
    """Render independently calculated facts from the selected snapshot."""
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    from return_reporting import (GIFT_AID_NOTE, capital_return_sections, fund_classification_notes,
                                  gift_aid_rows, treasury_bill_limitations)

    year = result.tax_year_start
    covered = result.partial_coverage or result.provisional_share_window
    basis_needs_review = annual_report and annual_report.get('tax_basis_needs_review')
    mapped = annual_report and annual_report.get('sa106') and not basis_needs_review
    styles = getSampleStyleSheet()
    for name in ('Title', 'Heading2'):
        styles[name].textColor = HexColor('#173B50')
    styles['Title'].alignment = 0
    if mapped:
        styles['BodyText'].spaceBefore = 3
    story = []

    def add(value, style='BodyText'):
        story.append(Paragraph(escape(value), styles[style]))

    exclusions = result.partial_exclusions
    title = 'Partial tax summary' if not investment_only and current_exclusions(result) else 'Investment figures'
    if basis_needs_review:
        title = 'Draft arising-basis estimate'
    add(title, 'Title')
    rate_method = {'ibkr_trade_date': 'IBKR trade-date FX', 'hmrc_monthly': 'HMRC monthly FX'}[result.fx_method]
    add(f'Tax year {year}/{(year + 1) % 100:02d} · {rate_method}')
    reference = computation_reference or (annual_report or {}).get('computation_reference')
    if reference:
        add(f'Computation reference {reference}')
    for note in policy_qualifications:
        add(note)
    if mapped or basis_needs_review:
        add(ARISING_BASIS_NOTE)
    if basis_needs_review:
        add(TAX_BASIS_REVIEW_NOTE)
    if covered:
        disposals, statements = covered
        add(f'Share disposals through {disposals:%d %B %Y} · Statement evidence through {statements:%d %B %Y}')
    option_coverage = getattr(getattr(result, 'option_calculation', None), 'provisional', None)
    if option_coverage is not None:
        add(f'Provisional options · IBKR statements through {option_coverage.statement_through:%d %B %Y}')
        if option_coverage.purchased_matching_through >= date(year, 4, 6):
            add(f'Purchased-option matching covered through {option_coverage.purchased_matching_through:%d %B %Y}')
        if option_coverage.pending_disposals:
            add(f'Purchased disposals awaiting statements · {len(option_coverage.pending_disposals)}')
    if result.observed_through:
        add(f'Income observed through {result.observed_through:%d %B %Y}')
    classification_notes = (annual_report or {}).get('fund_classification_notes') or fund_classification_notes(result)
    if classification_notes:
        add('Fund classification evidence', 'Heading2')
        for note in classification_notes:
            add(note)
    if exclusions:
        add('Holdings under review', 'Heading2')
        for exclusion in exclusions:
            add(' and '.join(exclusion_labels(exclusion)), 'Heading3')
            if exclusion not in current_exclusions(result):
                add('Historical scope. No identified dependency on this year’s investment figures.')
            for reason in exclusion.reasons:
                add(reason)
    add('Calculated investment figures', 'Heading2')
    options, shares, unlisted, _ = capital_return_sections(annual_report) if mapped else ((), (), (), ())
    for label, amount, status in investment_figures(result):
        suffix = ' · Subtotal with review outstanding' if status == 'needs_review' else ''
        if option_coverage is not None and label in ('Written options', 'Purchased options'):
            suffix = ' · Provisional' + suffix
        if exclusions and label in ('Shares', 'Offshore income gains') and any(
                item.affects_current_year_capital for item in exclusions):
            mapped_figures = mapped and (annual_report['sa106'][1]['amount'] is not None
                if label == 'Offshore income gains' else all(row['amount'] is not None for row in shares + unlisted))
            suffix = ' · Annual reporting below' if mapped_figures else ' · Excludes pending holdings'
        add(f'{label} · £{amount:,.2f}{suffix}')
    if basis_needs_review:
        add('Estimated UK tax before foreign tax credit', 'Heading2')
        estimate = annual_report['arising_basis_estimate']
        if estimate is None:
            add(liability_reason or 'Estimate pending')
        else:
            for label, amount in (('Income Tax', estimate['income_tax_before_ftcr_gbp']),
                                  ('Capital Gains Tax', estimate['capital_gains_tax']['cgt_gbp']),
                                  ('Total tax before credits', estimate['total_before_ftcr_gbp'])):
                add(f'{label} · £{amount:,.2f}')
            gift = gift_aid_rows(estimate)
            if gift:
                add('Gift Aid', 'Heading3')
                for label, amount in gift:
                    add(f'{label} · £{amount:,.2f}')
                add(GIFT_AID_NOTE)
        add('Review your UK tax basis before using Self Assessment return entries or a Foreign Tax Credit Relief claim.')
        output = BytesIO()
        SimpleDocTemplate(output, pagesize=A4, title=title).build(story)
        return output.getvalue()
    add('Annual reporting', 'Heading2')
    if mapped:
        import foreign_income_presentation as foreign
        add('Qualified annual reporting figures. Amounts marked Pending depend on unresolved inputs.')
        if annual_report.get('fund_payment_limitation'):
            add(annual_report['fund_payment_limitation'])
        if annual_report.get('fund_savings_tax_review'):
            add(annual_report['fund_savings_tax_review'])
        if annual_report.get('outside_uk_interest_note'):
            add(annual_report['outside_uk_interest_note'])
        dds_limitations = treasury_bill_limitations(annual_report)
        if dds_limitations:
            add('Unresolved Treasury bills', 'Heading3')
            for limitation in dds_limitations:
                add(limitation)
        count_boxes = {rows[0]['box'] for rows in (options, shares, unlisted) if rows}
        lending = annual_report['reporting_entries'].get('foreign_lending')
        for key in ('sa100', 'sa106', 'sa108'):
            for row in annual_report[key]:
                if key == 'sa106' and lending and row['box'] == lending[0]:
                    continue
                amount = row['amount']
                text = ('Pending' if amount is None else f'{amount:,.0f}'
                        if key == 'sa108' and row['box'] in count_boxes else f'£{amount:,.0f}')
                add(f'{key.upper()} {row["box"]} · {row["description"]} · {text}')
        misc = foreign.miscellaneous_filing(annual_report)
        for row in misc:
            add(f"{row['Income']} · SA106 {row['SA106']} · Return entry £ {row['Return entry £']} · Calculation {row['Calculation']}")
        for row in foreign.miscellaneous_breakdown(annual_report, misc):
            add(' · '.join(row.values()))
        for country in annual_report['foreign_interest']:
            gross = country['gross']
            value = 'Pending' if gross['amount'] is None else f'£{gross["amount"]:,.0f}'
            add(f'Foreign savings income · {country["name"]} · SA106 {gross["box"]} · {value}')
        if annual_report.get('foreign_savings_code_note'):
            add(annual_report['foreign_savings_code_note'])
        if annual_report['countries']:
            add(foreign.DIVIDEND_TITLE, 'Heading3')
            filing, total = foreign.dividend_filing(annual_report)
            for row in filing:
                add(' · '.join(f'{key}: {value}' for key, value in row.items()))
            if total:
                add(total)
            details = foreign.dividend_calculations(annual_report)
            if details:
                add(foreign.DETAIL_TITLE, 'Heading3')
                for row in details:
                    add(' · '.join(f'{key}: {value}' for key, value in row.items()))
    else:
        add('Year-specific Self Assessment boxes · Pending')
        if reporting_reason:
            add(reporting_reason)
    add('Annual tax credits · Pending')
    liability = (annual_report.get('liability') or {}).get('total_liability_gbp') if mapped else None
    if liability is None and mapped:
        add(annual_report.get('liability_unavailable') or 'Personal tax liability · Unavailable')
        if not annual_report.get('liability_unavailable') and liability_reason:
            add(liability_reason)
    else:
        add('Overall tax liability · ' + ('Pending' if liability is None else f'£{liability:,.2f}'))
        if liability is None and liability_reason and not basis_needs_review:
            add(liability_reason)
    if not mapped:
        story.append(Spacer(1, 10))
        add('Use the coverage and review details to interpret these investment figures.')

    output = BytesIO()
    revision = annual_report.get('reporting_identity') if mapped else None
    keywords = f"Reporting policy SHA256: {revision['sha256']}" if revision else ''
    SimpleDocTemplate(output, pagesize=A4, title=title, keywords=keywords).build(story)
    return output.getvalue()
