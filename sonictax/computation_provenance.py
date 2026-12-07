# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Opaque reference shared by exports of a validated calculation."""
import hashlib
import json
from pathlib import Path


def computation_snapshot(result):
    """Fingerprint captured calculation evidence and the scope of its replay."""
    if result is None:
        return None

    def file_digests(files):
        return sorted((Path(path).name, digest or '') for path, digest in files)

    option = result.option_calculation
    provisional_options = option.provisional if option is not None else None
    income = result.investment_income.result
    binding = {
        'year': result.tax_year_start,
        'fx_method': result.fx_method,
        # A verified rebind retains the calculation and the evidence actually
        # replayed. The export freshness gates check the current store separately.
        'evidence': result.database_sha256,
        'code': result.code_hashes,
        'reference_files': file_digests(result.hmrc_monthly_files),
        'income_files': file_digests(getattr(income, 'reporting_input_hashes', ())),
        'auction_files': file_digests(getattr(income, 'treasury_auction_input_hashes', ())),
        'futures_reviews': result.futures_reviews_revision,
        'scope': {
            'income_through': result.observed_through,
            'share_window': result.provisional_share_window,
            'partial_share_pools': result.partial_share_pools,
            'partial_coverage': result.partial_coverage,
            'provisional_options': result.provisional_options_enabled,
            'option_coverage': (provisional_options.statement_through, provisional_options.purchased_matching_through)
            if provisional_options is not None else None,
            'category_statuses': [getattr(result, category).status for category in (
                'shares', 'written_options', 'purchased_options', 'offshore_income_gains', 'investment_income', 'futures')],
        },
    }
    return _digest('SonicTax calculation snapshot v1', binding)


def computation_reference(snapshot, personal_raw, policies, report):
    """Bind the replay evidence to the effective annual policies and export scope."""
    if snapshot is None:
        return None
    binding = {
        'source': snapshot,
        'personal_inputs': hashlib.sha256(personal_raw).hexdigest() if personal_raw is not None else None,
        'form_policy': policies.reporting.identity.sha256 if policies.reporting is not None else None,
        'liability_policy': policies.liability.snapshot()['sha256'] if policies.liability is not None else None,
        'annual_projection': bool(report.get('sa106')),
        'scoped_annual_projection': bool(report.get('scoped_partial')),
        'tax_basis_estimate': bool(report.get('tax_basis_needs_review')),
    }
    if policies.qualifications:
        binding['policy_qualifications'] = policies.qualifications
    return 'STC1-' + _digest('SonicTax computation v1', binding)[:32].upper()


def _digest(domain, binding):
    # Dates are captured calculation cutoffs. No local path, record identifier
    # or underlying digest is printed on the reports.
    encoded = json.dumps(binding, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(domain.encode('ascii') + b'\0' + encoded).hexdigest()
