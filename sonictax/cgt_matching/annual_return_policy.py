"""Bundled form mappings for the existing Self Assessment reporting model."""

from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Mapping

from .annual_policy_data import (LEGACY_REPORTING_YEARS, PolicyIdentity, bundled_document, bundled_years,
                                 definition_parts, load_bundled_policies, require_fields, string_list,
                                 verify_bundled_resource)
from .sa108_reporting import SA108_CATEGORIES, Sa108TaxYearPolicy, sa108_from_definition


_REQUIRED_ENTRIES = (
    'uk_interest', 'uk_dividends', 'pid', 'pid_tax', 'foreign_dividends', 'actual_foreign_tax',
    'treaty_tax', 'group_treaty_tax', 'foreign_savings', 'ftcr', 'confirmed_ftcr', 'overseas_savings_total',
    'offshore_income_gain',
)
CAPITAL_FIELDS = ('disposal_count', 'gross_proceeds_gbp', 'allowable_costs_gbp',
                  'gross_gains_gbp', 'gross_losses_gbp')
_LEGACY_FILING = {
    'personal_reliefs': {'pension': 'TR4 1', 'gift_aid': 'TR4 5'},
    'foreign_dividends': {'claim': 'F3 E', 'taxable': 'F3 F',
                          'total': ['F3 6', 'Total taxable foreign dividends']},
    'fund_savings': {'gross': 'F2 B', 'taxable': 'F3 F'},
}


@dataclass(frozen=True)
class ReturnPolicy:
    identity: PolicyIdentity
    references: tuple[str, ...] = field(compare=False)
    entries: Mapping[str, tuple[str, str, str]]
    country_codes: Mapping[str, str]
    pid_includes_reviewed_lending: bool
    pid_description: str
    dds_overseas_savings: bool
    capital_page: str
    capital_section_pages: Mapping[str, str]
    capital_fields: Mapping[str, tuple[str, str]]
    capital_loss_rows: tuple[tuple[str, str], ...]
    capital_adjustment: tuple[str, str, str] | None
    capital: Sa108TaxYearPolicy
    filing: Mapping
    explicit_filing: bool

    def page_for(self, category):
        return self.capital_section_pages.get(category, self.capital_page)


def _row(values, count):
    row = string_list(values, 'reporting row', count=count)
    if row[-1] not in ('down', 'up') or (count == 3 and not (
            row[0] == 'Online foreign tax' or re.fullmatch(r'(?:TR|CG|F)[0-9]+(?: [0-9A-Z]+)?', row[0]))):
        raise ValueError('Unsupported box or rounding mode')
    return row


def _load_return_policy(year):
    document = bundled_document('reporting', year)
    result = return_from_definition(*definition_parts(document), references=document.get('references', ()))
    validate_sa108_references(result)
    return result


def filing_definition(policy):
    """Editable JSON for the filing layout, including layouts of legacy definitions."""
    result = {name: dict(group) if group is not None else None for name, group in policy.filing.items()}
    if result['foreign_dividends'] is not None:
        result['foreign_dividends']['total'] = list(result['foreign_dividends']['total'])
    return result


def capital_policy_mismatch(liability, reporting):
    if liability is None or reporting is None:
        return ''
    if liability.annual_exemption != reporting.capital.annual_exempt_amount_individual:
        return 'The liability and reporting policies have different individual CGT exemptions.'
    if liability.cgt_change != reporting.capital.rate_change_review_from:
        return 'The liability and reporting policies have different CGT rate-change dates.'
    return ''


def _box(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('Unsupported annual filing box or column.')
    return value


def _filing_layout(raw, entry_boxes):
    require_fields(raw, _LEGACY_FILING, 'Annual filing layout')
    layout = {}
    patterns = {'personal_reliefs': r'TR[0-9]+ [0-9]+',
                'foreign_dividends': r'F[0-9]+ [A-Z]', 'fund_savings': r'F[0-9]+ [A-Z]'}
    for name, pattern in patterns.items():
        group = raw[name]
        if group is None:
            layout[name] = None
            continue
        require_fields(group, _LEGACY_FILING[name], name)
        boxes = {field: _box(value, pattern) for field, value in group.items() if field != 'total'}
        if len(set(boxes.values())) != len(boxes):
            raise ValueError('Conflicting annual filing boxes or columns.')
        if name == 'personal_reliefs' and set(boxes.values()) & set(entry_boxes):
            raise ValueError('Personal reliefs conflict with other SA100 entries.')
        if name == 'foreign_dividends':
            if set(boxes.values()) & set(entry_boxes):
                raise ValueError('Dividend claim or taxable columns conflict with other SA106 entries.')
            total, label = string_list(group['total'], 'foreign dividend total', count=2)
            _box(total, r'F[0-9]+ [0-9]+')
            if total in entry_boxes:
                raise ValueError('The foreign dividend total conflicts with another SA106 entry.')
            boxes['total'] = total, label
        layout[name] = MappingProxyType(boxes)
    return MappingProxyType(layout)


def return_from_definition(identity, values, *, references=()):
    required = ('entries', 'country_codes', 'pid_includes_reviewed_lending',
                             'dds_overseas_savings', 'pid_description', 'sa108', 'capital_page',
                             'capital_fields', 'capital_loss_rows', 'capital_adjustment')
    if 'capital_section_pages' in values:
        required += ('capital_section_pages',)
    if 'filing' in values or identity.tax_year_start not in LEGACY_REPORTING_YEARS:
        required += ('filing',)
    require_fields(values, required, 'Return policy')
    capital = sa108_from_definition(identity, values)
    legacy_lending = values['pid_includes_reviewed_lending']
    dds = values['dds_overseas_savings']
    if type(legacy_lending) is not bool or type(dds) is not bool:
        raise ValueError('Unsupported return routing')
    required_entries = _REQUIRED_ENTRIES if legacy_lending else (*_REQUIRED_ENTRIES, 'foreign_lending')
    if isinstance(values['entries'], dict) and 'taxed_uk_interest' in values['entries']:
        required_entries = (*required_entries, 'taxed_uk_interest')
    require_fields(values['entries'], required_entries, 'Return entries')
    # A null lending destination keeps source amounts visible outside the paper boxes.
    entries = {key: _row(value, 3) for key, value in values['entries'].items()
               if key != 'foreign_lending' or value is not None}
    # Existing portable definitions predate this entry. These editions of
    # SA100 all use TR3 box 1 for the net amount of taxed UK interest.
    if identity.tax_year_start in LEGACY_REPORTING_YEARS:
        entries.setdefault('taxed_uk_interest', ('TR3 1', 'Taxed UK interest (after tax)', 'down'))
    # Repeated boxes represent claim states, grouping views or distinct SA106 tables.
    independent_boxes = [row[0] for key, row in entries.items()
                         if key not in ('confirmed_ftcr', 'foreign_savings', 'group_treaty_tax')]
    if (len(independent_boxes) != len(set(independent_boxes))
            or entries['confirmed_ftcr'][0] != entries['ftcr'][0]
            or entries['group_treaty_tax'][0] != entries['treaty_tax'][0]
            or entries['foreign_savings'][0] != entries['foreign_dividends'][0]):
        raise ValueError('Conflicting return entry boxes')
    if entries['confirmed_ftcr'][2] != 'down':
        raise ValueError('A paper FTCR claim must not round above the confirmed amount')
    countries = values['country_codes']
    if (not isinstance(countries, dict) or not countries or any(
            not re.fullmatch(r'[A-Z]{2}', key) or not isinstance(value, str)
            or not re.fullmatch(r'[A-Z]{3}', value) for key, value in countries.items())
            or len(countries) != len(set(countries.values()))):
        raise ValueError('Invalid reporting country codes')
    description = values['pid_description']
    page = values['capital_page']
    if not isinstance(description, str) or not description.strip() or (
            not isinstance(page, str) or not re.fullmatch(r'CG[0-9]+', page)):
        raise ValueError('Invalid return descriptions or capital page')
    pages = values.get('capital_section_pages', {})
    if (not isinstance(pages, dict) or pages.keys() - set(SA108_CATEGORIES)
            or any(not isinstance(value, str) or not re.fullmatch(r'CG[0-9]+', value) for value in pages.values())):
        raise ValueError('Invalid SA108 section pages')
    require_fields(values['capital_fields'], CAPITAL_FIELDS, 'Capital fields')
    capital_fields = {key: _row(value, 2) for key, value in values['capital_fields'].items()}
    if capital_fields['disposal_count'][1] != 'down':
        raise ValueError('Invalid rounding mode for the disposal count')
    raw_losses = values['capital_loss_rows']
    if not isinstance(raw_losses, list) or len(raw_losses) != len(capital.brought_forward_loss_boxes):
        raise ValueError('Capital loss rows disagree with form boxes')
    losses = tuple(_row(value, 2) for value in raw_losses)
    raw_adjustment = values['capital_adjustment']
    if (raw_adjustment is None) != (capital.rate_change_adjustment_box is None):
        raise ValueError('Capital adjustment disagrees with form boxes')
    adjustment = _row(raw_adjustment, 3) if raw_adjustment is not None else None
    if adjustment is not None and identity.tax_year_start != 2024:
        raise ValueError('This reporting model supports the calculated CGT rate adjustment only for 2024/25.')
    historic_layout = _LEGACY_FILING
    if tuple(entries[key][0] for key in ('foreign_dividends', 'treaty_tax', 'ftcr')) != ('F2 B', 'F2 C', 'F1 2'):
        historic_layout = _LEGACY_FILING | {'foreign_dividends': None}
    filing = _filing_layout(values.get('filing', historic_layout), independent_boxes)
    return ReturnPolicy(identity, tuple(references), MappingProxyType(entries), MappingProxyType(countries),
                        legacy_lending, description, dds, page, MappingProxyType(pages.copy()), MappingProxyType(capital_fields),
                        losses, adjustment, capital, filing, 'filing' in values)


def resolve_return_policy(year):
    if type(year) is not int or year not in RETURN_POLICIES:
        if type(year) is int and year in bundled_years('reporting'):
            raise ValueError('The bundled Self Assessment reporting policy is incompatible for this tax year.')
        raise ValueError('Self Assessment reporting policy is missing for this tax year.')
    verify_bundled_resource('reporting', year)
    return RETURN_POLICIES[year]


def validate_sa108_references(policy):
    """An official SA108 PDF cited for a mapping must cover the selected year."""
    references = getattr(policy, 'references', ()) or getattr(policy, 'form_urls', ())
    for reference in references:
        match = re.fullmatch(r'https://assets\.publishing\.service\.gov\.uk/.*/(sa108[^/?#]*\.pdf)(?:[?#].*)?',
                             reference, re.IGNORECASE)
        if match is None:
            continue
        edition = re.search(r'(?<!\d)20\d{2}(?!\d)', match[1])
        if edition is not None and int(edition[0]) != policy.capital.tax_year_start + 1:
            raise ValueError('The selected reporting policy cites an SA108 form or notes for a different tax year. '
                             'Annual return figures require the applicable edition.')


RETURN_POLICIES = MappingProxyType(load_bundled_policies('reporting', _load_return_policy))
