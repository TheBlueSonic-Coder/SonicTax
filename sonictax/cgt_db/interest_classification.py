"""Load source-bound reviewed interest reporting classifications."""
import json
from datetime import date
from pathlib import Path

from cgt_matching.models import SourceRef

from .annual_income import (FOREIGN_INTEREST, UK_INTEREST, FOREIGN_MISCELLANEOUS,
    InterestReportingDecision)
from .cash_ledger import CashLedger
from .interest import (AnnualInterestResult, ORDINARY_INTEREST,
    SECURITIES_LENDING_INTEREST)


class InterestClassificationInputError(ValueError):
    pass


def _day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise InterestClassificationInputError(
            'Interest classification event date is invalid')


def load_reviewed_interest_classifications(path, interest_result, ledger):
    """Validate local reviewed inputs against immutable events and calculated facts."""
    if not isinstance(interest_result, AnnualInterestResult):
        raise InterestClassificationInputError('Annual interest result is required')
    if not isinstance(ledger, CashLedger):
        raise InterestClassificationInputError('Immutable cash ledger is required')
    try:
        payload = json.loads(Path(path).read_text(encoding='utf8'))
    except (OSError, ValueError) as exc:
        raise InterestClassificationInputError(
            'Reviewed interest classification input cannot be loaded') from exc
    if not isinstance(payload, dict) or set(payload) != {'tax_year_start', 'decisions'}:
        raise InterestClassificationInputError('Reviewed interest input shape is invalid')
    if payload['tax_year_start'] != interest_result.tax_year_start:
        raise InterestClassificationInputError('Interest classification tax year changed')
    raw_decisions = payload['decisions']
    if not isinstance(raw_decisions, list):
        raise InterestClassificationInputError('Interest decisions must be a list')

    taxable_facts = tuple(interest_result.taxable_facts)
    facts = {item.source: item for item in taxable_facts}
    matching_events = tuple(item for item in ledger.events if item.source in facts)
    events = {item.source: item for item in matching_events}
    if len(facts) != len(taxable_facts) or len(events) != len(matching_events):
        raise InterestClassificationInputError(
            'Calculated interest source identities must be unique')
    if set(events) != set(facts):
        raise InterestClassificationInputError('Calculated interest source evidence is missing')
    decisions = []
    seen = set()
    required = {'canonical_id', 'version_id', 'account_id', 'event_date',
        'original_description', 'calculated_category', 'country_code',
        'country_name', 'reporting_category', 'decision_reference', 'evidence',
        'qualification', 'approval_provenance', 'reviewed'}
    required.add('reporting_mapping_complete')
    for raw in raw_decisions:
        if not isinstance(raw, dict) or set(raw) != required:
            raise InterestClassificationInputError('Interest decision shape is invalid')
        source = SourceRef(str(raw['canonical_id']), str(raw['version_id']))
        if source in seen:
            raise InterestClassificationInputError('Duplicate interest classification source')
        seen.add(source)
        fact, event = facts.get(source), events.get(source)
        if fact is None or event is None:
            raise InterestClassificationInputError('Interest decision references an unexpected source')
        description = dict(event.attributes).get('description', '')
        event_date = _day(raw['event_date'])
        if (event.broker_type != 'Broker Interest Received' or
                raw['reviewed'] is not True or raw['account_id'] != event.account_id or
                event_date != event.event_date or
                raw['original_description'] != description or
                raw['calculated_category'] != fact.category):
            raise InterestClassificationInputError(
                'Interest decision disagrees with immutable source evidence')
        if (fact.category not in
                (ORDINARY_INTEREST, SECURITIES_LENDING_INTEREST) or
                raw['reporting_category'] not in (UK_INTEREST, FOREIGN_INTEREST, FOREIGN_MISCELLANEOUS) or
                (raw['reporting_category'] == FOREIGN_MISCELLANEOUS and fact.category != SECURITIES_LENDING_INTEREST) or
                (raw['reporting_category'] == UK_INTEREST and
                 raw['country_code'] != 'GB') or
                (raw['reporting_category'] in (FOREIGN_INTEREST, FOREIGN_MISCELLANEOUS) and
                 raw['country_code'] == 'GB')):
            raise InterestClassificationInputError(
                'Interest reporting category disagrees with reviewed source category')
        text_fields = ('country_name', 'decision_reference', 'evidence',
                       'qualification', 'approval_provenance')
        if any(not isinstance(raw[name], str) or not raw[name].strip()
               for name in text_fields):
            raise InterestClassificationInputError(
                'Interest classification provenance is incomplete')
        if type(raw['reporting_mapping_complete']) is not bool:
            raise InterestClassificationInputError(
                'Interest reporting-mapping status is invalid')
        decisions.append(InterestReportingDecision(source,
            interest_result.tax_year_start, raw['country_code'],
            raw['country_name'], raw['reporting_category'],
            raw['decision_reference'], True, raw['account_id'], event_date,
            description, fact.category, raw['evidence'], raw['qualification'],
            raw['approval_provenance'], raw['reporting_mapping_complete']))
    if seen != set(facts):
        raise InterestClassificationInputError(
            'Every taxable interest source requires one reviewed classification')
    return tuple(sorted(decisions, key=lambda item: item.source))
