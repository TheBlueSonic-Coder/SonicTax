"""Primary local store and investment decisions; no calculation integration."""
import json
from datetime import date
from pathlib import Path

from cgt_matching.preparation import decode_source_attributes

from .database import connect
from .eri import edition, hmrc_status, valid_isin
from .repository import StaleRevision, database_revision, transaction, _text
from cgt_matching.sa108_reporting import ReportingClassification


# Assigned ISO 3166-1 alpha-2 codes from the UN M49 country/area table.
# https://unstats.un.org/unsd/methodology/m49/overview/
ISO_COUNTRY_CODES = frozenset('''
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT
JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML
MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN
PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG
TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
'''.split())


DECISION_SQL = """CREATE TABLE investment_decisions (
    id INTEGER PRIMARY KEY,
    security_key TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    tax_treatment TEXT NOT NULL,
    sa108_category TEXT,
    offshore_fund_status TEXT NOT NULL,
    provenance TEXT NOT NULL,
    independent_evidence TEXT NOT NULL,
    supersedes INTEGER UNIQUE REFERENCES investment_decisions(id)
)"""

SHARE_CONFIRMATIONS_SQL = """CREATE TABLE share_confirmations (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    payload TEXT NOT NULL
)"""

OPTION_CONFIRMATIONS_SQL = """CREATE TABLE option_confirmations (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    payload TEXT NOT NULL
)"""

INCOME_REVIEWS_SQL = """CREATE TABLE income_reviews (
    tax_year_start INTEGER PRIMARY KEY,
    payload TEXT NOT NULL
)"""


def open_application(data_directory):
    """One explicit data location, one primary file; never discover snapshots.

    This entry point installs application tables after transactional source
    schema migration. Ordinary calculation connections remain read-only.
    """
    directory = Path(data_directory)
    directory.mkdir(parents=True, exist_ok=True)
    db = connect(directory / 'application.sqlite')
    try:
        with transaction(db):
            for name, sql in (('investment_decisions', DECISION_SQL),
                              ('share_confirmations', SHARE_CONFIRMATIONS_SQL),
                              ('option_confirmations', OPTION_CONFIRMATIONS_SQL),
                              ('income_reviews', INCOME_REVIEWS_SQL)):
                row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                                 "AND name=?", (name,)).fetchone()
                if row is None:
                    db.execute(sql)
                elif ' '.join(row[0].split()) != ' '.join(sql.split()):
                    raise ValueError('Unexpected application table: ' + name)
        return db
    except BaseException:
        db.close()
        raise


def investments(db, *, verified_documents=None):
    """One prepared catalogue per verified combined calculation request."""
    from cgt_matching.preparation import _source_snapshot_for
    snapshot = _source_snapshot_for(db)
    if snapshot is None:
        return _build_investments(db, verified_documents=verified_documents)
    if snapshot['catalogue'] is None:
        snapshot['catalogue'] = _build_investments(db, verified_documents=verified_documents)
    # A caller may construct its own maps without mutating another branch.
    return tuple(dict(item) for item in snapshot['catalogue'])


def _build_investments(db, *, verified_documents=None):
    """Derived catalogue of all source versions, retaining conflicting hints.

    Broker + asset category + conid (otherwise ISIN) is the scoped identity.
    Unidentified records stay visible but cannot receive a reusable decision.
    Options use their own conid, never underlyingConid. Tickers are labels only.
    """
    result = {}
    issuer_countries = {}
    for broker, transaction_id, version_id, raw in db.execute(
            'SELECT a.broker,t.id,v.id,v.attributes_json FROM source_versions v '
            'JOIN broker_transactions t ON t.id=v.transaction_id '
            'JOIN accounts a ON a.id=t.account_id ORDER BY t.id,v.id'):
        attrs = decode_source_attributes(raw)
        isin = attrs.get('isin') or (attrs.get('securityID') if attrs.get('securityIDType') == 'ISIN' else None)
        category = attrs.get('assetCategory', '')
        if not category:
            continue
        identifier = ('conid', attrs['conid']) if attrs.get('conid') else (
            ('isin', isin) if isin else None)
        key = json.dumps([broker, category] + list(identifier), separators=(',', ':')) if identifier else None
        group = key if key else 'unidentified:{}:{}'.format(transaction_id, version_id)
        item = result.setdefault(group, dict(security_key=key, asset_category=category,
            symbols=set(), subcategories=set(), sources=[], isins=set()))
        if attrs.get('issuerCountryCode'):
            issuer_countries.setdefault(key,set()).add(attrs['issuerCountryCode'])
        item['symbols'].add(attrs.get('symbol', ''))
        if isin:
            item['isins'].add(isin)
        if attrs.get('securityIDType') == 'ISIN' and attrs.get('securityID'):
            item['isins'].add(attrs['securityID'])
        item['subcategories'].add(attrs.get('subCategory', ''))
        item['sources'].append((transaction_id, version_id))
    from .security_transfers import transfers
    for row in transfers(db, verified_documents=verified_documents):
        attrs = row.attributes
        if not attrs.get('conid'):
            continue
        key = json.dumps(['IBKR', attrs['assetCategory'], 'conid', attrs['conid']], separators=(',', ':'))
        item = result.setdefault(key, dict(security_key=key, asset_category=attrs['assetCategory'],
            symbols=set(), subcategories=set(), sources=[], isins=set()))
        item.setdefault('transfer_tokens', []).append(row.token)
        if attrs.get('issuerCountryCode'):
            issuer_countries.setdefault(key,set()).add(attrs['issuerCountryCode'])
        item['symbols'].add(attrs.get('symbol', ''))
        item['subcategories'].add(attrs.get('subCategory', ''))
        if attrs.get('isin'):
            item['isins'].add(attrs['isin'])
        if attrs.get('securityIDType') == 'ISIN' and attrs.get('securityID'):
            item['isins'].add(attrs['securityID'])
    fund_list = edition(db)
    for item in result.values():
        item['identity_conflict'] = len(item['isins']) > 1
        item['isins'] = tuple(sorted(item['isins']))
        item['symbols'] = tuple(sorted(item['symbols']))
        item['subcategories'] = tuple(sorted(item['subcategories']))
        item['sources'] = tuple(item['sources'])
        item['transfer_tokens'] = tuple(item.get('transfer_tokens', ()))
        countries = issuer_countries.get(item['security_key'], set())
        item['issuer_countries'] = tuple(sorted(countries)) if item['security_key'] else ()
        if fund_list:
            isin = item['isins'][0] if len(item['isins']) == 1 else None
            item['hmrc_list_available'] = bool(fund_list['published'] and fund_list['digest'])
            item['hmrc_edition'] = fund_list['published'] if isin in fund_list['matches'] else None
            item['hmrc_digest'] = fund_list['digest'] if item['hmrc_edition'] else None
            item['hmrc_rows'] = tuple(fund_list['matches'].get(isin, ()))
        hints = {hint for hint in item['subcategories'] if hint}
        item['fund_candidate'] = (item['asset_category'] in ('FUND', 'MF')
            or bool(item.get('hmrc_rows'))
            or item['asset_category'] == 'STK' and bool(hints & {'ETF', 'FUND', 'MUTUAL', 'MUTUALFUND'}))
        # This broker shape supports the existing provisional execution and
        # fee adapter. It does not determine the legal or tax status of a fund.
        item['routine_etf'] = (item['asset_category'] == 'STK' and hints == {'ETF'}
                               and bool(item['security_key']) and not item['identity_conflict'])
        item['default_treatment'] = ('ordinary_share' if item['asset_category'] == 'STK'
            and hints in ({'COMMON'}, {'ADR'})
            and item['security_key'] and not item['identity_conflict'] else
            'ordinary_share' if item['asset_category']=='STK' and item['security_key']
            and {hint for hint in item['subcategories'] if hint}=={'REIT'} and not item['identity_conflict']
            and len(item['isins'])==1 and item['isins'][0].startswith('GB')
            and issuer_countries.get(item['security_key'])=={'GB'} else None)
    return tuple(result[key] for key in sorted(result))


def decision_history(db, security_key):
    columns = ('id', 'security_key', 'effective_from', 'effective_to', 'tax_treatment',
               'sa108_category', 'offshore_fund_status', 'provenance',
               'independent_evidence', 'supersedes')
    return tuple(dict(zip(columns, row)) for row in db.execute(
        'SELECT * FROM investment_decisions WHERE security_key=? ORDER BY id', (security_key,)))


def save_classification(db, security_key, effective_from, effective_to,
                        tax_treatment, sa108_category, offshore_fund_status,
                        provenance='Investor confirmed', independent_evidence='',
                        supersedes=None, *, expected_revision=None):
    """Save a user decision with its effective dates and optional evidence reference.

    Revision replaces the complete effective scope of the named prior decision.
    Disjoint periods may coexist; overlapping current decisions are rejected.
    Missing numerical inputs are deliberately not represented as zero here.
    """
    _text(provenance, 'Decision provenance')
    if not isinstance(independent_evidence, str):
        raise ValueError('Independent evidence must be optional text')
    item = next((item for item in investments(db) if item['security_key'] == security_key), None)
    if security_key is None or item is None:
        raise ValueError('Choose an imported stable security identity')
    ReportingClassification(security_key, effective_from, effective_to, tax_treatment,
        sa108_category, offshore_fund_status, provenance, True)
    with transaction(db):
        if expected_revision is not None and database_revision(db) != expected_revision:
            raise StaleRevision('Saved inputs changed. Reopen the investment before saving again.')
        history = decision_history(db, security_key)
        replaced = {item['supersedes'] for item in history}
        current = [item for item in history if item['id'] not in replaced]
        if supersedes is not None and (type(supersedes) is not int or
                supersedes not in {item['id'] for item in current}):
            raise ValueError('Revision must name a current decision for this security')
        for item in current:
            if item['id'] != supersedes and effective_from.isoformat() <= (item['effective_to'] or '9999-12-31') and (
                    effective_to or date.max).isoformat() >= item['effective_from']:
                raise ValueError('Overlapping classification period')
        return db.execute('INSERT INTO investment_decisions '
            '(security_key,effective_from,effective_to,tax_treatment,sa108_category,'
            'offshore_fund_status,provenance,independent_evidence,supersedes) '
            'VALUES(?,?,?,?,?,?,?,?,?)', (security_key, effective_from.isoformat(),
            effective_to.isoformat() if effective_to else None, tax_treatment,
            sa108_category, offshore_fund_status, provenance, independent_evidence,
            supersedes)).lastrowid


def classification_at(db, security_key, day, catalogue=None):
    """Resolve saved treatment, verified status or an enabled policy for a date."""
    if type(day) is not date:
        raise ValueError('Classification date must be a date')
    history = decision_history(db, security_key)
    replaced = {item['supersedes'] for item in history}
    for item in history:
        if item['id'] not in replaced and item['effective_from'] <= day.isoformat() <= (item['effective_to'] or '9999-12-31'):
            evidence = bool(item['independent_evidence'].strip())
            state = 'unresolved' if item['tax_treatment'] == 'unresolved' else 'assumed'
            return dict(item, user_confirmed=True,
                        independent_evidence_supplied=evidence, classification_state=state)
    from .investor_policies import automatic_fund_treatment, load_policy_settings
    for item in (investments(db) if catalogue is None else catalogue):
        if security_key is not None and item['security_key'] == security_key:
            automatic_sales = (item.get('fund_candidate') and
                               automatic_fund_treatment(load_policy_settings(db), 'sales'))
            return classification_default(item, day, automatic_etf_sales=automatic_sales)
    return None


def _offshore_etf_basis(item):
    """Return usable broker cues for a policy assumption about the ETF."""
    isins = item.get('isins', ())
    if not item.get('routine_etf') or len(isins) != 1 or not valid_isin(isins[0]):
        return None
    country = isins[0][:2]
    issuer_countries = set(item.get('issuer_countries', ()))
    if country == 'GB' or country not in ISO_COUNTRY_CODES or issuer_countries != {country}:
        return None
    return 'matching overseas ISIN and broker issuer country'


def classification_default(item, day=None, *, automatic_etf_sales=True):
    """Application treatment for a catalogue item before dated overrides."""
    status = hmrc_status(item, day, distinguish_no_active_match=True) if day else None
    if status == 'reporting_fund':
        return dict(tax_treatment='capital', sa108_category='listed_shares_and_securities',
                    offshore_fund_status=status, user_confirmed=False, independent_evidence_supplied=True,
                    classification_state='verified',
                    provenance='HMRC reporting-fund list published ' + item['hmrc_edition'])
    if automatic_etf_sales and day and not (item.get('hmrc_rows') and status == 'unresolved'):
        basis = _offshore_etf_basis(item)
        if basis:
            if item.get('hmrc_edition'):
                list_evidence = f"No applicable exact share-class entry in the saved HMRC list published {item['hmrc_edition']}."
            elif item.get('hmrc_list_available'):
                list_evidence = 'The saved HMRC list has not been checked for this share class.'
            else:
                list_evidence = 'No saved HMRC reporting-fund list is available.'
            return dict(tax_treatment='offshore_income_gain', sa108_category=None,
                        offshore_fund_status='non_reporting_fund', user_confirmed=False,
                        independent_evidence_supplied=False, classification_state='assumed',
                        provenance=f'Automatic offshore ETF policy based on {basis}. {list_evidence}',
                        application_assumption='etf_non_reporting')
    if item.get('fund_candidate') or status == 'unresolved':
        return None
    if item['default_treatment'] == 'ordinary_share':
        return dict(tax_treatment='capital', sa108_category='listed_shares_and_securities',
                    offshore_fund_status='not_offshore_fund', user_confirmed=False,
                    classification_state='assumed',
                    independent_evidence_supplied=False, provenance='Broker ADR ordinary-equity default' if 'ADR' in item['subcategories'] else 'Broker UK REIT equity default' if 'REIT' in item['subcategories'] else 'Broker COMMON default')
    return None
