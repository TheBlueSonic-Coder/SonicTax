"""Official monthly reference files; existing reviewed inputs always take precedence."""
import calendar
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from decimal import Decimal

from .preparation import decode_source_attributes

HOST = 'https://www.trade-tariff.service.gov.uk'
LIMIT = 2_000_000
_PROGRESS = ContextVar('hmrc_download_progress', default=None)


class HmrcRateError(ValueError):
    pass


@contextmanager
def download_progress(callback):
    token = _PROGRESS.set(callback)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


def cache_directory():
    explicit = os.environ.get('UK_CGT_HMRC_CACHE_DIRECTORY')
    return Path(explicit) if explicit else Path(os.environ.get('LOCALAPPDATA', Path.home() / '.cache')) / 'UKInvestmentTaxCalculator' / 'hmrc-monthly'


def _bounds(month):
    if not isinstance(month, str) or not re.fullmatch(r'\d{4}-\d{2}', month):
        raise HmrcRateError('Invalid HMRC calendar month')
    year, number = map(int, month.split('-'))
    start = date(year, number, 1)
    return start, date(year, number, calendar.monthrange(year, number)[1])


def _official_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'www.trade-tariff.service.gov.uk'
            or parsed.username or parsed.password):
        raise HmrcRateError('HMRC reference URL is not on the official Trade Tariff service')
    return url


def _fetch(url):
    request = urllib.request.Request(_official_url(url), headers={'User-Agent': 'UKInvestmentTaxCalculator HMRC monthly reference'})
    with urllib.request.urlopen(request, timeout=15) as response:
        _official_url(response.geturl())
        data = response.read(LIMIT + 1)
    if not data or len(data) > LIMIT:
        raise HmrcRateError('HMRC reference file is empty or exceeds the size limit')
    return data


def parse_rates(data, month, extension):
    """Validate publication dates and exact foreign-units-per-GBP strings."""
    start, end = _bounds(month)
    if extension == 'xml':
        if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
            raise HmrcRateError('Unsupported declarations in HMRC XML')
        root = ET.fromstring(data)
        if root.tag != 'exchangeRateMonthList':
            raise HmrcRateError('Not an HMRC monthly XML publication')
        expected = '{} to {}'.format(start.strftime('%d/%b/%Y'), end.strftime('%d/%b/%Y'))
        if root.get('Period') != expected:
            raise HmrcRateError('HMRC XML effective month disagrees with the requested month')
        rows = [(r.findtext('countryName'), r.findtext('currencyCode'), r.findtext('rateNew')) for r in root.findall('exchangeRate')]
    elif extension == 'csv':
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('cp1252')
        reader = csv.DictReader(io.StringIO(text))
        required = {'Country/Territories', 'Currency', 'Currency Code', 'Currency Units per £1', 'Start date', 'End date'}
        if set(reader.fieldnames or ()) != required:
            raise HmrcRateError('Not an HMRC monthly CSV publication')
        rows = []
        for row in reader:
            if (datetime.strptime(row['Start date'], '%d/%m/%Y').date() != start or
                    datetime.strptime(row['End date'], '%d/%m/%Y').date() != end):
                raise HmrcRateError('HMRC CSV effective dates disagree with the requested month')
            rows.append((row['Country/Territories'], row['Currency Code'], row['Currency Units per £1']))
    else:
        raise HmrcRateError('Unsupported HMRC file format')
    rates, countries = {}, set()
    for country, currency, raw in rows:
        if (not country or not isinstance(currency, str) or not re.fullmatch('[A-Z]{3}', currency)
                or not isinstance(raw, str) or not re.fullmatch(r'\d+(?:\.\d+)?', raw) or len(raw) > 100):
            raise HmrcRateError('Invalid HMRC currency or exact rate string')
        value = Decimal(raw)
        if not value.is_finite() or value <= 0 or (currency == 'GBP' and value != 1):
            raise HmrcRateError('HMRC rate must be a positive finite Decimal')
        if (country, currency) in countries:
            raise HmrcRateError('Duplicate HMRC country/currency row')
        countries.add((country, currency))
        # Several territories legitimately publish the same currency.
        if currency in rates and rates[currency] != value:
            raise HmrcRateError('Conflicting HMRC rates for ' + currency)
        rates[currency] = value
    if not rates:
        raise HmrcRateError('HMRC monthly publication contains no rates')
    return rates


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.urls.extend(value for key, value in attrs if key == 'href' and value)


def _download(month):
    year, number = map(int, month.split('-'))
    base = HOST + '/api/v2/exchange_rates/files/'
    candidates = [(base + f'monthly_{ext}_{year}-{number}.{ext}', ext) for ext in ('xml', 'csv')]
    errors = []
    for url, ext in candidates:
        try:
            raw = _fetch(url)
            return raw, url, ext, parse_rates(raw, month, ext)
        except (OSError, ValueError, ET.ParseError) as error:
            errors.append(str(error))
    # Discover changed download names on the official year listing. Never scrape
    # displayed rates or borrow a neighbouring month/daily broker rate.
    try:
        listing = HOST + f'/exchange_rates/monthly?year={year}'
        parser = _Links()
        parser.feed(_fetch(listing).decode('utf-8'))
        for link in parser.urls:
            url = urljoin(listing, link)
            if not re.search(r'\.(xml|csv)(?:\?|$)', url):
                continue
            _official_url(url)
            if '/exchange_rates/files/' not in urlsplit(url).path or (url, urlsplit(url).path.rsplit('.', 1)[-1]) in candidates:
                continue
            # Restrict discovery to the requested month; effective dates inside
            # the downloaded publication remain authoritative.
            if not re.search(rf'{year}-0?{number}(?!\d)', url):
                continue
            ext = urlsplit(url).path.rsplit('.', 1)[-1]
            raw = _fetch(url)
            return raw, url, ext, parse_rates(raw, month, ext)
    except (OSError, ValueError, ET.ParseError) as error:
        errors.append(str(error))
    raise HmrcRateError(f'Official HMRC monthly rates for {month} are unavailable. Connect to download this missing month, or retry when HMRC publishes it. No substitute rate was used. ' + '; '.join(errors[-2:]))


def _atomic(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _prepared_rates(record, rates):
    rows = {currency: str(rate) for currency, rate in rates.items()}
    return dict(record, rates=rows, rates_sha256=_rates_hash(record, rows))


def _rates_hash(record, rows):
    binding = [record[field] for field in ('month', 'url', 'extension', 'sha256')]
    return hashlib.sha256(json.dumps([binding, rows], sort_keys=True).encode('ascii')).hexdigest()


def _read_cached_month(month, manifest):
    metadata = manifest.read_bytes()
    record = json.loads(metadata)
    if (record['month'] != month or record['extension'] not in ('xml', 'csv') or
            not re.fullmatch('[0-9a-f]{64}', record['sha256'])):
        raise ValueError('Invalid manifest fields')
    _official_url(record['url'])
    original = manifest.parent / (record['sha256'] + '.' + record['extension'])
    raw = original.read_bytes()
    if hashlib.sha256(raw).hexdigest() != record['sha256']:
        raise ValueError('Original file SHA-256 mismatch')
    return metadata, record, original, raw


def prepare_cached_publications():
    """Backfill older official cache manifests before serving ordinary calculations."""
    for manifest in cache_directory().glob('????-??.json'):
        try:
            month = manifest.stem
            _bounds(month)
            _, record, _, raw = _read_cached_month(month, manifest)
            if 'rates' not in record and 'rates_sha256' not in record:
                rates = parse_rates(raw, month, record['extension'])
                _atomic(manifest, json.dumps(_prepared_rates(record, rates), sort_keys=True).encode('utf-8'))
        except (OSError, ValueError, KeyError, TypeError, ET.ParseError):
            # Leave invalid evidence in place. Its normal lookup reports the error.
            continue


def load_month(month, *, allow_download=True):
    """Verify the original and read the rates, optionally using local evidence only."""
    _bounds(month)
    folder = cache_directory()
    manifest = folder / (month + '.json')
    if not manifest.exists():
        if not allow_download:
            raise HmrcRateError(f'No verified HMRC monthly FX publication is available locally for {month}.')
        callback = _PROGRESS.get()
        if callback:
            callback('Downloading official HMRC monthly exchange rates: ' + month)
        raw, url, ext, rates = _download(month)
        digest = hashlib.sha256(raw).hexdigest()
        folder.mkdir(parents=True, exist_ok=True)
        original = folder / (digest + '.' + ext)
        if original.exists() and original.read_bytes() != raw:
            raise HmrcRateError('HMRC cached original file disagrees with its SHA-256')
        if not original.exists():
            _atomic(original, raw)
        record = dict(month=month, url=url, extension=ext, sha256=digest,
            downloaded_utc=datetime.now(timezone.utc).isoformat())
        _atomic(manifest, json.dumps(_prepared_rates(record, rates), sort_keys=True).encode('utf-8'))
    try:
        metadata, record, original, raw = _read_cached_month(month, manifest)
        if 'rates' not in record and 'rates_sha256' not in record:
            rates = parse_rates(raw, month, record['extension'])  # Legacy command-line callers.
        else:
            rows = record['rates']
            if (not isinstance(rows, dict) or not rows or record['rates_sha256'] != _rates_hash(record, rows)
                    or any(not re.fullmatch('[A-Z]{3}', currency) or not isinstance(rate, str)
                           or not re.fullmatch(r'\d+(?:\.\d+)?', rate) or len(rate) > 100
                           or Decimal(rate) <= 0 or (currency == 'GBP' and Decimal(rate) != 1)
                           for currency, rate in rows.items())):
                raise ValueError('Prepared rates differ from their verified publication proof')
            rates = {currency: Decimal(rate) for currency, rate in rows.items()}
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as error:
        raise HmrcRateError(f'Cached HMRC monthly evidence for {month} is invalid: {error}. The original was not silently replaced.') from error
    from .preparation import MonthlyFxRate
    provenance = f"Official HMRC monthly publication {record['url']}; SHA-256 {record['sha256']}"
    values = {(currency, month): MonthlyFxRate(currency, month, rate, provenance, True) for currency, rate in rates.items()}
    files = ((str(manifest.resolve()), hashlib.sha256(metadata).hexdigest()),
             (str(original.resolve()), record['sha256']))
    return values, files


def reference_files_current(result):
    try:
        return all(hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
                   for path, digest in getattr(result, 'hmrc_monthly_files', ()))
    except OSError:
        return False


def prepare_application_references(db, profile, year):
    """Fill only missing references in this calculation's ephemeral profile."""
    from .database import _day, _timestamp_day, DatabaseAdapterError
    from .source_resolution import application_versions
    from .preparation import _source_snapshot_for
    state = _source_snapshot_for(db)
    if (state is None or profile is None or not profile.taxable_accounts or
            not profile.all_accounts_included or not profile.uk_resident_confirmed):
        return
    try:
        (selected, _), _ = application_versions(db, profile, omit_pending=True)
    except DatabaseAdapterError:
        # Retain the existing source-conflict review path before attempting any
        # reference download. Do not turn an unresolved source choice into FX.
        return
    scopes = dict(db.execute('SELECT t.id,a.broker_account_id FROM broker_transactions t JOIN accounts a ON a.id=t.account_id'))
    kinds = dict(db.execute('SELECT id,kind FROM broker_transactions'))
    needed = set()
    from .preparation import ShareDistribution
    # Supported reviewed non-cash acquisitions select their effective month,
    # exactly as the existing database adapter does (never their daily override).
    for item in profile.corporate_action_reviews:
        if isinstance(item, ShareDistribution) and item.source_currency != 'GBP':
            needed.add((item.source_currency, item.effective_date.strftime('%Y-%m')))
    for request in profile.reviewed_requests.values():
        needed.update((item.source_currency, item.effective_date.strftime('%Y-%m'))
            for item in request.share_distributions if item.source_currency != 'GBP'
            and (item.source_currency, item.effective_date.strftime('%Y-%m')) not in request.monthly_fx_rates)
    for identifier, (version, payload, action) in selected.items():
        if scopes[identifier] not in profile.taxable_accounts:
            continue
        attrs = decode_source_attributes(payload)
        if attrs.get('assetCategory') in ('FUT', 'FOP'):
            continue  # Futures obtain independently qualified rates in their own replay.
        if kinds[identifier] == 'trade':
            if attrs.get('assetCategory') == 'BILL':
                continue  # DDS uses dated spot evidence in either application FX mode.
            raw = attrs.get('tradeDate')
            if not raw:
                continue
            day = _day(raw, 'trade date')
            currencies = (attrs.get('currency'), attrs.get('ibCommissionCurrency'))
            if day > profile.complete_through:
                continue
        elif kinds[identifier] == 'cash':
            raw = attrs.get('dateTime') or attrs.get('reportDate')
            if not raw:
                continue
            day = _day(raw, 'cash date') if len(raw) == 9 else _timestamp_day(raw, 'cash date')
            if not date(year, 4, 6) <= day <= min(profile.complete_through, date(year+1, 4, 5)):
                continue
            currencies = (attrs.get('currency'),)
        else:
            continue
        needed.update((currency, day.strftime('%Y-%m')) for currency in currencies if currency not in (None, '', 'GBP'))
    reviewed = dict(profile.monthly_fx_rates)
    # A reviewed share request owns its own rates. It must not mask missing
    # references in the separate option/income pathways. reference_profile
    # preserves those request-specific values when filling missing inputs.
    missing = needed - reviewed.keys()
    official, files = {}, []
    for month in sorted({month for currency, month in missing}):
        rates, evidence = load_month(month)
        absent = sorted(currency for currency, m in missing if m == month and (currency, m) not in rates)
        if absent:
            raise HmrcRateError(f"HMRC {month} does not publish a rate for {', '.join(absent)}. No substitute rate was used.")
        official.update({key: value for key, value in rates.items() if key in missing})
        files.extend(evidence)
    state['hmrc_monthly_rates'] = official
    state['hmrc_monthly_files'] = tuple(files)


def reference_profile(db, profile):
    from .preparation import _source_snapshot_for
    state = _source_snapshot_for(db)
    rates = state.get('hmrc_monthly_rates', {}) if state is not None else {}
    if not rates:
        return profile
    requests = {year: replace(request, monthly_fx_rates={**rates, **request.monthly_fx_rates})
                for year, request in profile.reviewed_requests.items()}
    return replace(profile, monthly_fx_rates={**rates, **profile.monthly_fx_rates}, reviewed_requests=requests)


def add_futures_references(db, monthly, needed):
    """Record verified official monthly references for the current futures scope."""
    from .preparation import _source_snapshot_for
    state = _source_snapshot_for(db)
    if state is None:
        return monthly
    official = state.setdefault('hmrc_monthly_rates', {})
    references = {**official, **monthly}
    files = dict(state.get('hmrc_monthly_files', ()))
    missing = needed - references.keys()
    for month in sorted({month for _, month in missing}):
        rates, evidence = load_month(month)
        required = {key for key in missing if key[1] == month}
        absent = sorted(currency for currency, _ in required - rates.keys())
        if absent:
            raise HmrcRateError(f"HMRC {month} does not publish a rate for {', '.join(absent)}.")
        official.update({key: rates[key] for key in required})
        references.update({key: rates[key] for key in required})
        files.update(evidence)
        state['hmrc_monthly_files'] = tuple(files.items())
    return references
