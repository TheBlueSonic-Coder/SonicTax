"""Source-bound rights lifecycles shared by preparation and Corporate Actions."""
from dataclasses import dataclass, replace
from decimal import Context, Decimal, InvalidOperation, localcontext
import re

from .preparation import decode_source_attributes
from .models import SourceRef


@dataclass(frozen=True)
class RightsLeg:
    ref: SourceRef
    kind: str
    role: str
    attrs: dict


@dataclass(frozen=True)
class RightsLifecycle:
    allocation: RightsLeg
    legs: tuple
    parent_conids: tuple
    parent_isins: tuple
    allocated: Decimal
    sold: Decimal
    exercised: Decimal
    lapsed: Decimal
    issues: tuple

    @property
    def refs(self):
        return frozenset(leg.ref for leg in self.legs)

    @property
    def outstanding(self):
        return self.allocated - self.sold - self.exercised - self.lapsed

    @property
    def id(self):
        return 'ca_' + '_'.join(r.canonical_id + '_' + r.version_id for r in sorted(self.refs))


def _role(kind, attrs, allocation):
    if kind == 'corporate_action':
        code = attrs.get('type')
        if code in ('DW', 'ED') and attrs.get('conid') == allocation.get('conid'):
            return 'lapse'
        if code == 'SR':
            if attrs.get('conid') == allocation.get('conid'):
                return 'exercise'
            return 'warrant' if attrs.get('subCategory') in ('WAR', 'WARRANT') or attrs.get('assetCategory') == 'WAR' else 'delivery'
    if kind == 'trade' and attrs.get('conid') == allocation.get('conid'):
        return 'sale' if attrs.get('buySell') == 'SELL' else 'unclassified'
    if kind == 'cash':
        return 'cash'
    return 'unclassified'


def _quantity(leg):
    try:
        number = Decimal(leg.attrs.get('quantity') or '0')
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def _action_keys(attrs):
    return {attrs.get('actionID'), attrs.get('positionActionID')} - {None, ''}


def _linked(allocation, candidate, kind):
    if not allocation.get('accountId') or candidate.get('accountId') != allocation['accountId']:
        return False
    if _action_keys(allocation) & _action_keys(candidate):
        return candidate.get('type') != 'RI'
    same_right = any(allocation.get(key) and allocation[key] == candidate.get(key)
                     for key in ('conid', 'isin'))
    if not same_right:
        return False
    return kind in ('trade', 'cash') or candidate.get('type') in ('DW', 'ED', 'SR')


def rights_lifecycles(selected, kinds):
    """Link only unique broker identities. A candidate shared by allocations stays unresolved."""
    records = [(SourceRef(str(tid), str(vid)), kinds[tid], decode_source_attributes(raw))
               for tid, (vid, raw, _) in selected.items()]
    candidates = []
    by_action = {}
    for ref, kind, attrs in records:
        for action in _action_keys(attrs):
            by_action.setdefault((attrs.get('accountId'), action), []).append((ref, kind, attrs))
    for ref, kind, attrs in records:
        if kind == 'corporate_action' and attrs.get('type') == 'RI':
            legs = {other_ref: (other_ref, other_kind, other) for other_ref, other_kind, other in records
                    if other_ref != ref and _linked(attrs, other, other_kind)}
            for _, other_kind, other in tuple(legs.values()):
                if other_kind != 'corporate_action' or other.get('type') != 'SR':
                    continue
                for action in _action_keys(other):
                    for related_ref, related_kind, related in by_action[attrs['accountId'], action]:
                        if related_ref != ref and related.get('type') != 'RI':
                            legs[related_ref] = related_ref, related_kind, related
            candidates.append((RightsLeg(ref, kind, 'allocation', attrs), tuple(legs.values())))
    candidates_by_source = {}
    for allocation, legs in candidates:
        for ref, _, leg in legs:
            strength = 2 if _action_keys(allocation.attrs) & _action_keys(leg) else 1
            candidates_by_source.setdefault(ref, []).append((strength, allocation.ref))
    owners = {}
    for ref, matches in candidates_by_source.items():
        strongest = max(strength for strength, _ in matches)
        owners[ref] = {allocation for strength, allocation in matches if strength == strongest}
    result = []
    for allocation, candidates_legs in candidates:
        attrs = allocation.attrs
        issues = []
        legs = [allocation]
        for ref, kind, candidate in candidates_legs:
            if allocation.ref not in owners[ref]:
                continue
            if len(owners[ref]) != 1:
                issues.append(f'Broker source {ref.canonical_id} can belong to more than one allocation.')
                continue
            legs.append(RightsLeg(ref, kind, _role(kind, candidate, attrs), candidate))
        with localcontext(Context(prec=200)):
            sums = {role: sum((_quantity(leg) for leg in legs if leg.role == role), Decimal(0))
                    for role in ('sale', 'exercise', 'lapse')}
        if any(_quantity(leg) >= 0 for leg in legs if leg.role in sums) or _quantity(allocation) <= 0:
            issues.append('Broker quantities do not have the expected signs.')
        description = attrs.get('description', '') + ' ' + attrs.get('actionDescription', '')
        parent_isins = ({attrs.get('underlyingISIN')} |
                        set(re.findall(r'\(([A-Z]{2}[A-Z0-9]{9}[0-9])\)', description))) - {None, '', attrs.get('isin')}
        parent_conids = {attrs.get('underlyingConid')} - {None, '', attrs.get('conid')}
        parent_conids.update(a['conid'] for _, _, a in records
                             if a.get('isin') in parent_isins and a.get('conid'))
        lifecycle = RightsLifecycle(allocation, tuple(legs), tuple(sorted(parent_conids)),
                                    tuple(sorted(parent_isins)), _quantity(allocation),
                                    -sums['sale'], -sums['exercise'], -sums['lapse'], ())
        if lifecycle.outstanding:
            issues.append(f'Unreconciled rights quantity: {lifecycle.outstanding}.')
        if any(leg.role == 'unclassified' for leg in legs):
            issues.append('A linked broker record needs its role confirmed.')
        result.append(replace(lifecycle, issues=tuple(issues)))
    return tuple(result)
