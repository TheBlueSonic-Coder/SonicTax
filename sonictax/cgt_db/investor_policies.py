"""Investor-selected application assumptions in the existing profile payload.

No broker records, schema, tax arithmetic or source-bound exceptions are changed.
"""
import json
from datetime import date

from review_notes import NO_SUPPORTING_NOTE
from .repository import StaleRevision, database_revision, transaction


POLICY_KEY = 'investor_policies'
LEGACY_ETF_KEYS = {'sales': 'etf_non_reporting_default', 'payments': 'etf_income_default'}
KINDS = {'distribution': ('full_gross_foreign_dividend', 'fund_interest', 'uk_reit_pid', 'source_review'),
         'pil': ('full_gross_foreign_dividend', 'fund_interest', 'uk_reit_pid', 'source_review'),
         'syep': ('securities_lending_interest', 'source_review')}
_DEFAULT_INCOME_POLICY_REASON = 'Investor selected reusable treatment'


def require_fund_income_reference(reason):
    """Require the investor to identify dated evidence for a fund income decision."""
    normalised = ' '.join(reason.casefold().strip().rstrip('.').split()) if isinstance(reason, str) else ''
    if not any(ch.isalnum() for ch in normalised) or normalised in {
            NO_SUPPORTING_NOTE.casefold().rstrip('.'), _DEFAULT_INCOME_POLICY_REASON.casefold(),
            'investor confirmed', 'investor reviewed', 'confirm', 'confirmed', 'reviewed',
            'none', 'n/a', 'not applicable', 'unknown', 'tbc'}:
        raise ValueError('Reference dated evidence for the exact fund share class and the UK treatment of its payment.')


def _payload(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='share_confirmations' AND type='table'").fetchone() is None:
        return None
    row = db.execute('SELECT payload FROM share_confirmations WHERE id=1').fetchone()
    return json.loads(row[0]) if row else None


def load_policy_settings(db):
    payload = _payload(db)
    value = payload.get(POLICY_KEY) if payload else None
    if value is None:
        return dict(format_version=1, income=[])
    if (not isinstance(value, dict) or not {'format_version', 'income'} <= set(value)
            or set(value) - {'format_version', 'income', 'treaty_context', 'treaty_overrides', 'interest_reporting_rules', *LEGACY_ETF_KEYS.values()}
            or type(value['format_version']) is not int or value['format_version'] != 1
            or any(type(value[key]) is not bool for key in LEGACY_ETF_KEYS.values() if key in value)
            or not isinstance(value['income'], list)):
        raise ValueError('Unsupported investor policy settings')
    ids, replaced = set(), set()
    for p in value['income']:
        if (not isinstance(p, dict) or set(p) != {'id', 'kind', 'security_key', 'effective_from',
                'effective_to', 'treatment', 'reason', 'supersedes'} or type(p['id']) is not int or p['id'] in ids):
            raise ValueError('Invalid stored investor income policy')
        _validate(p['kind'], p['security_key'], p['effective_from'], p['effective_to'], p['treatment'], p['reason'])
        if p['supersedes'] is not None:
            old = next((r for r in value['income'] if r['id'] == p['supersedes'] and r['id'] in ids), None)
            if old is None or old['id'] in replaced or (old['kind'], old['security_key']) != (p['kind'], p['security_key']):
                raise ValueError('Invalid investor policy revision history')
            replaced.add(old['id'])
        ids.add(p['id'])
    current = [p for p in value['income'] if p['id'] not in replaced]
    for n, p in enumerate(current):
        if any((p['kind'], p['security_key']) == (q['kind'], q['security_key']) and
               p['effective_from'] <= (q['effective_to'] or '9999-12-31') and
               q['effective_from'] <= (p['effective_to'] or '9999-12-31') for q in current[n + 1:]):
            raise ValueError('Overlapping stored investor policy periods')
    from .treaty_defaults import validate_local
    validate_local(value)
    return value


def legacy_etf_opt_outs(settings):
    return tuple(kind for kind, key in LEGACY_ETF_KEYS.items() if settings.get(key) is False)


def automatic_fund_treatment(settings, kind):
    """Reuse the investor's existing switches, defaulting to the established policy."""
    return settings.get(LEGACY_ETF_KEYS[kind], True)


def _validate(kind, key, start, end, treatment, reason):
    if kind not in KINDS or treatment not in KINDS[kind] or not isinstance(key, str) or not isinstance(reason, str) or not reason.strip():
        raise ValueError('Choose a supported investor treatment')
    if (kind != 'syep' and not key) or (kind == 'syep' and key):
        raise ValueError('Fund payments need a security; SYEP policy covers identified broker lending interest')
    if date.fromisoformat(start).isoformat() != start or (end is not None and
            (date.fromisoformat(end).isoformat() != end or end < start)):
        raise ValueError('Policy dates must be ordered calendar dates')


def _save(db, settings):
    payload = _payload(db)
    if payload is None:
        raise ValueError('Save investor account scope before application policies')
    payload[POLICY_KEY] = settings
    db.execute('UPDATE share_confirmations SET payload=? WHERE id=1', (json.dumps(payload, sort_keys=True),))


def save_automatic_fund_treatments(db, sales, payments, *, expected_revision):
    if type(sales) is not bool or type(payments) is not bool:
        raise ValueError('Choose whether to use each automatic fund policy.')
    with transaction(db, expected_revision=expected_revision):
        settings = load_policy_settings(db)
        changed = {LEGACY_ETF_KEYS[kind]: value for kind, value in (('sales', sales), ('payments', payments))
                   if value != automatic_fund_treatment(settings, kind)}
        if changed:
            _save(db, {**settings, **changed})


def adopt_automatic_etf_treatment(db, *, expected_revision):
    """Retire legacy opt-outs after the investor explicitly switches treatments."""
    with transaction(db, expected_revision=expected_revision):
        settings = load_policy_settings(db)
        if legacy_etf_opt_outs(settings):
            for key in LEGACY_ETF_KEYS.values():
                settings.pop(key, None)
            _save(db, settings)


def save_income_policy(db, kind, security_key, effective_from, effective_to, treatment,
                       reason=_DEFAULT_INCOME_POLICY_REASON, supersedes=None, *, expected_revision=None):
    from .application import decision_history, investments
    if type(effective_from) is not date or effective_to is not None and type(effective_to) is not date:
        raise ValueError('Use calendar policy dates')
    start, end = effective_from.isoformat(), effective_to.isoformat() if effective_to else None
    _validate(kind, security_key, start, end, treatment, reason)
    with transaction(db):
        if expected_revision is not None and database_revision(db) != expected_revision:
            raise StaleRevision('Saved inputs changed. Reopen the policy before saving again.')
        if kind != 'syep':
            investment = next((i for i in investments(db) if i['security_key'] == security_key
                               and i['asset_category'] == 'STK'), None)
            if investment is None:
                raise ValueError('Choose an imported stable share/fund security')
        settings = load_policy_settings(db)
        history = settings['income']
        replaced = {p['supersedes'] for p in history}
        current = [p for p in history if p['id'] not in replaced]
        if supersedes is not None:
            old = next((p for p in current if p['id'] == supersedes and p['kind'] == kind
                        and p['security_key'] == security_key), None)
            if type(supersedes) is not int or old is None:
                raise ValueError('Revise a current policy of the same kind and security')
            if (old['effective_from'], old['effective_to'], old['treatment'], old['reason']) == (start, end, treatment, reason):
                return old['id']
        if treatment == 'fund_interest':
            decisions = decision_history(db, security_key)
            superseded_decisions = {d['supersedes'] for d in decisions}
            fund = investment.get('fund_candidate', False) or any(
                d['id'] not in superseded_decisions and d['offshore_fund_status'] in ('reporting_fund', 'non_reporting_fund')
                and start <= (d['effective_to'] or '9999-12-31') and d['effective_from'] <= (end or '9999-12-31')
                for d in decisions)
            if not fund:
                raise ValueError('Choose an identified fund for a fund savings treatment.')
            if end is None or effective_to == date.max:
                raise ValueError('Use an effective end date covered by the fund savings evidence.')
            require_fund_income_reference(reason)
        if any(p['id'] != supersedes and (p['kind'], p['security_key']) == (kind, security_key) and
                start <= (p['effective_to'] or '9999-12-31') and p['effective_from'] <= (end or '9999-12-31') for p in current):
            raise ValueError('Overlapping investor income policy period')
        identifier = max((p['id'] for p in history), default=0) + 1
        history.append(dict(id=identifier, kind=kind, security_key=security_key, effective_from=start,
            effective_to=end, treatment=treatment, reason=reason, supersedes=supersedes))
        _save(db, settings)
        return identifier


def income_policy_at(settings, kind, security_key, day):
    replaced = {p['supersedes'] for p in settings['income']}
    return next((p for p in settings['income'] if p['id'] not in replaced and p['kind'] == kind and
        p['security_key'] == security_key and p['effective_from'] <= day.isoformat() <= (p['effective_to'] or '9999-12-31')), None)
