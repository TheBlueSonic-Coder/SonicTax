# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Pin independently available annual components for an application operation."""
from dataclasses import dataclass

from annual_policy_store import legacy_liability_binding, read_store, saved_policy
from cgt_db.tax_policy_store import ResolvedLiability, resolve_liability
from cgt_matching.annual_return_policy import ReturnPolicy, resolve_return_policy, validate_sa108_references


@dataclass(frozen=True)
class AnnualPolicies:
    year: int
    liability: ResolvedLiability | None
    reporting: ReturnPolicy | None
    liability_error: str
    reporting_error: str


def resolve_annual_policies(directory, year):
    liability = reporting = None
    liability_error = reporting_error = ''
    try:
        store = read_store(directory) if directory is not None else None
    except (ValueError, OSError) as error:
        message = 'Local annual policies could not be read. ' + str(error)
        return AnnualPolicies(year, None, None, message, message)
    try:
        selected = store.active(year, 'liability') if store is not None else None
        if selected is None:
            liability = resolve_liability(directory, year)
        else:
            _, _, values = saved_policy(selected, year, 'liability')
            liability = ResolvedLiability(values, legacy_liability_binding(selected))
    except (ValueError, OSError) as error:
        liability_error = str(error)
    try:
        selected = store.active(year, 'reporting') if store is not None else None
        if selected is None:
            reporting = resolve_return_policy(year)
        else:
            _, _, reporting = saved_policy(selected, year, 'reporting')
        validate_sa108_references(reporting)
    except (ValueError, OSError) as error:
        reporting = None
        reporting_error = str(error)
    return AnnualPolicies(year, liability, reporting, liability_error, reporting_error)
