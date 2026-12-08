# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""The shared format for bundled U.S. Treasury Fiscal Data evidence."""
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
import json
import re

from .runner import _object


API_ROOT = 'https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/'
LEGACY_FEED = 'auctions_query'
UPDATED_FEED = 'treasury_securities_auctions_v2'
FEEDS = (LEGACY_FEED, UPDATED_FEED)
CATALOGUE = 'fiscal-data-catalogue.json'
MANIFEST = 'fiscal-data-manifest.json'
FORMAT = 1
VERSION = r'\d{4}-\d{2}-\d{2}\.[1-9]\d*'
CUSIP = r'[0-9A-Z]{9}'
SOURCE = re.compile(rf'{re.escape(API_ROOT)}(?:{"|".join(FEEDS)})'
                    rf'\?filter=cusip:eq:({CUSIP}),issue_date:eq:(\d{{4}}-\d{{2}}-\d{{2}})'
                    rf'&page%5Bsize%5D=1#catalogue=({VERSION})')
STATUSES = {
    'conflicting': 'Official Treasury auction records conflict for this bill. Review the original terms.',
    'reopening_only': 'The catalogue contains reopenings but lacks the original Treasury auction for this bill.',
    'incomplete': 'The original Treasury auction lacks published price or award evidence. Review the original terms.',
}


def date_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Expected an ISO calendar date')
    return date.fromisoformat(value)


def retrieval_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', value):
        raise ValueError('Expected a UTC retrieval timestamp')
    return datetime.fromisoformat(value).date()


def price_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value):
        raise ValueError('Expected an exact Treasury auction price')
    price = Decimal(value)
    if not 0 < price <= 100:
        raise ValueError('Treasury auction price is outside the supported range')
    return price


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def fiscal_data_url(feed, cusip, issue_date, version):
    url = (f'{API_ROOT}{feed}?filter=cusip:eq:{cusip},issue_date:eq:{issue_date}'
           f'&page%5Bsize%5D=1#catalogue={version}')
    if SOURCE.fullmatch(url) is None:
        raise ValueError('Invalid U.S. Treasury Fiscal Data source')
    return url


def fiscal_data_source(source, cusip, issue):
    match = SOURCE.fullmatch(source) if isinstance(source, str) else None
    return match is not None and match.group(1, 2) == (cusip, issue.isoformat())


def published_original(record, retrieved):
    """Check the publisher's final auction fields before using the original price."""
    issue = date_value(record['issue_date'])
    maturity = date_value(record['maturity_date'])
    auction = date_value(record['auction_date'])
    if (record['reopening'] != 'No' or record['original_issue_date'] not in (None, record['issue_date'])
            or not auction <= min(issue, retrieved) or not 0 < (maturity - issue).days <= 366
            or record['pricing_method'] != 'single-price' or Decimal(record['price_basis'] or '0') != 100
            or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', record['awarded'] or '')
            or Decimal(record['awarded']) <= 0):
        raise ValueError('The original Treasury auction terms are incomplete')
    price_value(record['price'])


@lru_cache(maxsize=2)
def read_catalogue(manifest_bytes, data):
    manifest = json.loads(manifest_bytes, object_pairs_hook=_object)
    if (type(manifest['format_version']) is not int or manifest['format_version'] != FORMAT
            or manifest['sha256'] != sha256(data).hexdigest()):
        raise ValueError('Treasury catalogue integrity check failed')
    catalogue = json.loads(data, object_pairs_hook=_object)
    if (type(catalogue['format_version']) is not int or catalogue['format_version'] != FORMAT
            or re.fullmatch(VERSION, catalogue['version']) is None
            or not all(isinstance(catalogue[key], dict) and catalogue[key]
                       for key in ('sources', 'securities', 'coverage'))):
        raise ValueError('Invalid Treasury catalogue')
    return catalogue
