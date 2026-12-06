"""Effective-dated portfolio limits, resolved into the existing TreatyLimit input.

These limits apply to qualifying portfolio dividends from each verified
source-country withholding commencement date.
"""
from datetime import date
from decimal import Decimal

from .ftcr_review import TreatyLimit
from .investor_policies import load_policy_settings, _save
from .repository import StaleRevision, database_revision, transaction

COUNTRIES = {'US': 'United States', 'JP': 'Japan', 'TW': 'Taiwan',
             'AU': 'Australia', 'ZA': 'South Africa', 'GB': 'United Kingdom'}
CONDITIONS = ('UK treaty-resident individual and beneficial owner; portfolio investment; '
    'no more than a 10% interest in any pooled investment vehicle; '
    'income fully taxable on the arising basis; no connected overseas permanent establishment, '
    'conduit/treaty-shopping arrangement, special exemption or contrary treaty condition')
SOURCES = {
    'US': 'https://www.gov.uk/hmrc-internal-manuals/double-taxation-relief/dt19852',
    'JP': 'https://www.gov.uk/hmrc-internal-manuals/double-taxation-relief/dt10652',
    'AU': 'https://www.gov.uk/hmrc-internal-manuals/double-taxation-relief/dt2654',
    'TW': 'https://www.gov.uk/government/publications/taiwan-tax-treaties/2002-uk-taiwan-double-taxation-agreement-as-amended-in-2021-in-force',
    'ZA': 'https://www.gov.uk/government/publications/south-africa-tax-treaties/2002-uk-south-africa-double-taxation-convention-as-amended-by-the-2010-protocol'}
RATES = {'US': '0.15', 'JP': '0.10', 'TW': '0.10', 'AU': '0.15', 'ZA': '0.10'}
EFFECTIVE_FROM = {
    'US': date(2003, 5, 1),
    'JP': date(2007, 1, 1),
    'TW': date(2003, 1, 1),
    'AU': date(2004, 7, 1),
    'ZA': date(2012, 4, 1),
}
HISTORICAL_SOURCES = {
    'JP': (date(2015, 1, 1), 'https://www.legislation.gov.uk/uksi/2006/1924/schedule/made'),
    'TW': (date(2022, 1, 1), 'https://www.gov.uk/government/publications/taiwan-tax-treaties/2002-uk-taiwan-double-taxation-agreement-and-annex-in-force'),
}
PAYMENTS = ('portfolio_dividend', 'pil', 'property_dividend', 'other_distribution')


def _period(record, day):
    return record['effective_from'] <= day.isoformat() <= (record['effective_to'] or '9999-12-31')


def validate_local(settings):
    """Validate optional members of the existing investor-policy JSON payload."""
    for key, fields in (
        ('treaty_context', {'effective_from', 'effective_to', 'evidence'}),
        ('treaty_overrides', {'country', 'country_name', 'payment_type', 'rate', 'effective_from', 'effective_to', 'evidence'}),
        ('interest_reporting_rules', {'account', 'calculated_category', 'country', 'country_name', 'reporting_category', 'effective_from', 'effective_to', 'evidence'})):
        rows = settings.get(key, [])
        if not isinstance(rows, list):
            raise ValueError('Invalid local reporting policy')
        for n, row in enumerate(rows):
            allowed_fields = (fields, fields | {'conditions'}) if key=='treaty_context' else (fields,)
            if not isinstance(row, dict) or set(row) not in allowed_fields:
                raise ValueError('Invalid local reporting policy fields')
            start = date.fromisoformat(row['effective_from'])
            end = date.fromisoformat(row['effective_to']) if row['effective_to'] else date.max
            if (str(start) != row['effective_from'] or row['effective_to'] is not None and str(end) != row['effective_to']
                    or end < start or not isinstance(row['evidence'], str) or not row['evidence'].strip()):
                raise ValueError('Ordered reporting policy dates and evidence are required')
            if key != 'treaty_context':
                if (not isinstance(row['country'], str) or len(row['country']) != 2
                        or not row['country'].isalpha() or not row['country'].isupper()
                        or not isinstance(row['country_name'], str) or not row['country_name'].strip()):
                    raise ValueError('Use an explicit country code and name')
            if key == 'treaty_overrides':
                if row['payment_type'] not in PAYMENTS or not isinstance(row['rate'], str):
                    raise ValueError('Use a supported payment type and exact rate string')
                rate = Decimal(row['rate'])
                if not rate.is_finite() or not Decimal(0) <= rate <= Decimal(1):
                    raise ValueError('Treaty rate must be a finite fraction from zero to one')
                scope = ('country', 'payment_type')
            elif key == 'interest_reporting_rules':
                scope = ('account', 'calculated_category')
                if (not row['account'] or row['calculated_category'] not in ('ordinary_credit_interest', 'securities_lending_interest') or
                        (row['reporting_category'], row['country'] == 'GB') not in
                        (('uk_interest', True), ('foreign_interest', False), ('foreign_miscellaneous_income', False)) or
                        (row['reporting_category'] == 'foreign_miscellaneous_income') != (row['calculated_category'] == 'securities_lending_interest')):
                    raise ValueError('Interest country/reporting category is incompatible')
            else:
                scope = ()
            for other in rows[n+1:]:
                if (all(row[k] == other[k] for k in scope)
                        and row['effective_from'] <= (other['effective_to'] or '9999-12-31')
                        and other['effective_from'] <= (row['effective_to'] or '9999-12-31')):
                    if key == 'treaty_context':
                        periods = ' and '.join(f"{r['effective_from']} to {r['effective_to'] or 'ongoing'}"
                                               for r in sorted((row, other), key=lambda r: r['effective_from']))
                        raise ValueError(f'Treaty confirmation dates overlap ({periods}). '
                                         'Adjust the dates or select an existing confirmation to edit.')
                    raise ValueError('Overlapping local reporting policy periods')


def save_local_rule(db, kind, record, replace_record=None, *, expected_revision=None):
    """Atomic edit in the existing profile, with explicit scope and evidence.

    No additional database/schema or automatic migration. Old confirmed claims
    remain frozen; the changed database hash invalidates their input binding.
    """
    if kind not in ('treaty_context', 'treaty_overrides', 'interest_reporting_rules'):
        raise ValueError('Unsupported reporting rule')
    if kind=='treaty_context' and record.get('conditions')!=CONDITIONS:
        raise ValueError('Confirm the current displayed treaty eligibility conditions')
    with transaction(db):
        if expected_revision is not None and database_revision(db) != expected_revision:
            raise StaleRevision('Saved inputs changed. Reopen the reporting rule before saving again.')
        settings = load_policy_settings(db)
        rows = list(settings.get(kind, []))
        if replace_record is not None:
            if replace_record not in rows:
                raise ValueError('The reporting rule changed; reload before editing')
            rows.remove(replace_record)
        rows.append(record)
        settings[kind] = rows
        validate_local(settings)
        _save(db, settings)


def entitlement_at(settings, day):
    return next((r for r in settings.get('treaty_context', ()) if _period(r, day) and r.get('conditions')==CONDITIONS), None)


def resolve_treaty(settings, country, payment_type, day):
    """An override supplies a limit only. PIL still requires group eligibility."""
    override = next((r for r in settings.get('treaty_overrides', ())
        if r['country'] == country and r['payment_type'] == payment_type and _period(r, day)), None)
    if override:
        return TreatyLimit(country, override['country_name'], 'Investor-specified qualifying foreign tax',
            Decimal(override['rate']), 'User-supplied override (not independent verification): ' + override['evidence'], True), dict(override, origin='user-supplied')
    start = EFFECTIVE_FROM.get(country)
    if start is None or day < start or payment_type != 'portfolio_dividend':
        return None, None
    revision = HISTORICAL_SOURCES.get(country)
    evidence = revision[1] if revision and day < revision[0] else SOURCES[country]
    record = dict(country=country, payment_type=payment_type, rate=RATES[country],
        effective_from=start.isoformat(), effective_to=None, origin='verified-built-in',
        evidence=evidence, conditions=CONDITIONS,
        exclusions='PIL eligibility; REIT/property distributions; capital/interest distributions; company/pension exemptions; direct investments')
    return TreatyLimit(country, COUNTRIES[country], 'Source-country income tax on portfolio dividends',
        Decimal(RATES[country]), 'Verified portfolio dividend limit, Article 10: '+evidence, True), record
