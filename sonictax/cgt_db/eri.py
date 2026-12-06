"""Dated fund-list evidence and investor ERI decisions, independent of broker records."""
import json
from datetime import date
from decimal import Decimal, InvalidOperation

from .repository import transaction


EDITION_SQL = """CREATE TABLE hmrc_fund_editions (
    id INTEGER PRIMARY KEY, published TEXT, checked TEXT NOT NULL,
    digest TEXT, message TEXT NOT NULL, matches TEXT NOT NULL
)"""

PERIOD_SQL = """CREATE TABLE eri_periods (
    id INTEGER PRIMARY KEY, isin TEXT NOT NULL, period_end TEXT NOT NULL,
    state TEXT NOT NULL, per_unit TEXT, currency TEXT NOT NULL,
    income_type TEXT NOT NULL, country TEXT NOT NULL, standard_terms INTEGER NOT NULL,
    provider TEXT NOT NULL, note TEXT NOT NULL,
    supersedes INTEGER UNIQUE REFERENCES eri_periods(id)
)"""


def _exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def edition(db):
    if _exists(db, 'hmrc_fund_editions'):
        row = db.execute('SELECT published,checked,digest,message,matches FROM hmrc_fund_editions '
                         'ORDER BY id DESC LIMIT 1').fetchone()
        if row:
            return dict(published=row[0], checked=row[1], digest=row[2], message=row[3], matches=json.loads(row[4]))
    return None


def period_rows(db):
    if not _exists(db, 'eri_periods'):
        return ()
    cursor = db.execute('SELECT p.* FROM eri_periods p WHERE NOT EXISTS '
                        '(SELECT 1 FROM eri_periods n WHERE n.supersedes=p.id) ORDER BY p.isin,p.period_end')
    columns = [col[0] for col in cursor.description]
    return tuple(dict(zip(columns, row)) for row in cursor)


def period_input(isin, day, state, amount, currency, income_type, country, standard_terms, provider, note):
    try:
        day = date.fromisoformat(day)
    except (TypeError, ValueError):
        raise ValueError('Enter the reporting period end shown in the fund report.') from None
    if day > date.today() or state not in ('amount', 'zero', 'open'):
        raise ValueError('Choose a completed reporting period and an entry type.')
    currency, country = (currency or '').strip().upper(), (country or '').strip().upper()
    if state == 'amount':
        if not isinstance(amount, (str, Decimal)):
            raise ValueError('Enter the fund’s excess income per unit as a decimal amount.')
        try:
            value = Decimal(amount)
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError('Enter the fund’s positive excess income per unit.') from None
        if (not value.is_finite() or value <= 0 or value.adjusted() > 18 or value.as_tuple().exponent < -18
                or len(currency) != 3 or not currency.isascii() or not currency.isalpha()):
            raise ValueError('Enter a positive amount per unit and its three-letter currency.')
        amount = format(value, 'f')
    else:
        amount = '0' if state == 'zero' else None
    if income_type not in ('', 'dividend', 'interest') or (country and (
            len(country) != 2 or not country.isascii() or not country.isalpha())):
        raise ValueError('Check the income type and two-letter source country.')
    return dict(isin=isin, period_end=day.isoformat(), state=state, per_unit=amount, currency=currency,
                income_type=income_type, country=country, standard_terms=int(standard_terms is True),
                provider=provider.strip(), note=note.strip())


def save_period(directory, revision, security_key, isin, day, state, amount, currency,
                income_type='', country='', standard_terms=False, provider='', note=''):
    from application_store import application_connection
    from .application import investments
    from pathlib import Path
    if revision.store != str(Path(directory).resolve()):
        raise ValueError('Reopen the fund from the current investor store.')
    entry = period_input(isin, day, state, amount, currency, income_type, country, standard_terms, provider, note)
    with application_connection(directory, writable=True) as db, transaction(db, expected_revision=revision.digest):
        item = next((i for i in investments(db) if i['security_key'] == security_key), None)
        if not item or item['asset_category'] not in ('STK', 'FUND', 'MF') or item['isins'] != (isin,) or not valid_isin(isin):
            raise ValueError('Identify one exact imported fund share class before saving.')
        old = next((r for r in period_rows(db) if (r['isin'], r['period_end']) == (isin, entry['period_end'])), None)
        if old and all(old[k] == v for k, v in entry.items()):
            return
        if not _exists(db, 'eri_periods'):
            db.execute(PERIOD_SQL)
        db.execute('INSERT INTO eri_periods (' + ','.join(entry) + ',supersedes) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (*entry.values(), old['id'] if old else None))


def valid_isin(value):
    if not (isinstance(value, str) and len(value) == 12 and value.isascii() and value[:2].isalpha()
            and value.isalnum() and value == value.upper() and value[-1].isdigit()):
        return False
    digits = ''.join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in value)
    products = (int(ch) * (2 if index % 2 else 1) for index, ch in enumerate(reversed(digits)))
    return sum(n // 10 + n % 10 for n in products) % 10 == 0


def hmrc_status(item, day, *, distinguish_no_active_match=False):
    """An effective exact-ISIN match can establish reporting-fund status."""
    if item.get('asset_category') not in ('STK', 'FUND', 'MF') or 'hmrc_edition' not in item:
        return None
    entries = item['hmrc_rows']
    hints = set(item['subcategories'])
    if not entries and item['asset_category'] == 'STK' and not hints.intersection(('ETF', 'FUND', 'MUTUAL', 'MUTUALFUND')):
        return None
    if not item['hmrc_edition'] or len(item['isins']) != 1 or not valid_isin(item['isins'][0]):
        return 'unresolved'
    when = day.isoformat()
    if any(not start or end == '?' or not ref for start, end, ref, _ in entries):
        return 'unresolved'
    active = {ref for start, end, ref, _ in entries if start <= when and (not end or when < end)}
    if len(active) == 1:
        return 'reporting_fund'
    if not active and distinguish_no_active_match:
        return None
    return 'unresolved'
