# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Pin independently available annual components for an application operation."""
from dataclasses import dataclass, field, replace

from annual_policy_store import active_entry, legacy_liability_binding, read_store, saved_policy
from cgt_db.tax_policy_store import ResolvedLiability, resolve_liability
from cgt_matching.annual_policy_data import PolicyIdentity, REVIEWED_YEARS, bundled_years
from cgt_matching.annual_return_policy import ReturnPolicy, resolve_return_policy, validate_sa108_references


ROUNDING_2026 = ('The 2026/27 estimate uses SonicTax’s existing rounding convention pending the '
                 'final HMRC Self Assessment tax calculation worksheet for this year.')


@dataclass(frozen=True)
class PolicyStatus:
    label: str
    detail: str = ''
    local_entry: dict | None = field(default=None, compare=False, repr=False)
    local_identity: PolicyIdentity | None = None


@dataclass(frozen=True)
class AnnualPolicies:
    year: int
    liability: ResolvedLiability | None
    reporting: ReturnPolicy | None
    liability_error: str
    reporting_error: str
    liability_status: PolicyStatus
    reporting_status: PolicyStatus
    allow_unreviewed: bool

    @property
    def qualifications(self):
        return tuple(status.detail for policy, status in (
            (self.liability, self.liability_status), (self.reporting, self.reporting_status))
            if policy is not None and status.detail)

    @property
    def development_draft(self):
        return any(policy is not None and status.label == 'Local policy — requires review' for policy, status in (
            (self.liability, self.liability_status), (self.reporting, self.reporting_status)))


def _resolve(directory, store, year, component, allow_unreviewed):
    entry = None
    default = None
    try:
        if component == 'liability':
            default = resolve_liability(None, year)
        else:
            default = resolve_return_policy(year)
            validate_sa108_references(default)
    except (ValueError, OSError) as error:
        default = None
        if year in bundled_years(component):
            unavailable = PolicyStatus('Unsupported or incompatible', str(error))
        elif year in REVIEWED_YEARS[component]:
            unavailable = PolicyStatus('Missing', 'The bundled annual policy resource is missing. Repair the installation.')
        elif (component, year) == ('reporting', 2026):
            unavailable = PolicyStatus('Not yet available', '2026/27 Self Assessment reporting awaits verified HMRC forms.')
        else:
            unavailable = PolicyStatus('Unsupported or incompatible', str(error))

    try:
        entry = active_entry(directory, store, year, component) if store is not None else None
        if entry is not None:
            _, identity, local = saved_policy(entry, year, component)
            if component == 'liability':
                local = ResolvedLiability(local, legacy_liability_binding(entry))
            if default is None or local != default:
                if component == 'reporting':
                    validate_sa108_references(local)
                kind = 'liability' if component == 'liability' else 'Self Assessment reporting'
                message = f'The local {kind} policy does not match a reviewed SonicTax definition.'
                if default is None:
                    message += ' ' + unavailable.detail
                if allow_unreviewed:
                    message += ' Development preview only. Do not use these figures for filing.'
                    if (component, year) == ('liability', 2026):
                        message += ' ' + ROUNDING_2026
                status = PolicyStatus('Local policy — requires review', message, entry, identity)
                return (local, '', status) if allow_unreviewed else (None, message, status)
            if component == 'liability' and local.legacy is not None:
                # Prior FTCR choices may refer to the exact legacy policy binding.
                default = replace(default, legacy=local.legacy)
    except (ValueError, OSError) as error:
        message = 'The selected local annual policy is incompatible. ' + str(error)
        return None, message, PolicyStatus('Unsupported or incompatible', message, entry)

    if default is None:
        return None, unavailable.detail, unavailable
    if (component, year) == ('liability', 2026):
        return default, '', PolicyStatus('Available with qualifications', ROUNDING_2026)
    return default, '', PolicyStatus('Included — reviewed SonicTax policy')


def resolve_annual_policies(directory, year, *, allow_unreviewed=False, store=None):
    try:
        if store is None and directory is not None:
            store = read_store(directory)
    except (ValueError, OSError) as error:
        message = 'Local annual policies could not be read. ' + str(error)
        status = PolicyStatus('Unsupported or incompatible', message)
        return AnnualPolicies(year, None, None, message, message, status, status, allow_unreviewed)
    liability, liability_error, liability_status = _resolve(directory, store, year, 'liability', allow_unreviewed)
    reporting, reporting_error, reporting_status = _resolve(directory, store, year, 'reporting', allow_unreviewed)
    return AnnualPolicies(year, liability, reporting, liability_error, reporting_error,
                          liability_status, reporting_status, allow_unreviewed)
