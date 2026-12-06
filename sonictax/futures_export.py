# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""CSV evidence for the available futures result, without recalculation."""
import csv
from io import StringIO
import json

from share_export import ShareCsvUnavailable, validate_snapshot
from application_presenter import plain


def futures_rows(category):
    data = category.result
    if data is None:
        return ()
    details = {}
    for event in data.events:
        if event.disposal_key:
            details.setdefault(event.disposal_key, []).append(event)
    return tuple(dict(row_type='disposal', disposal_id=fact.disposal_id,
        disposal_date=fact.tax_date, contract=details[fact.disposal_id][0].contract.symbol,
        contracts=fact.quantity, proceeds_gbp=fact.proceeds_gbp, total_cost_gbp=fact.allowable_costs_gbp,
        gain_loss_gbp=fact.gain_gbp, source_references=json.dumps(plain(fact.source_refs)),
        qualifications=' | '.join(issue.message for issue in category.requirements + category.qualifications),
        evidence=json.dumps(plain(details[fact.disposal_id]), ensure_ascii=False)) for fact in data.rows)


def futures_computation_csv(directory, year, method, result):
    validate_snapshot(directory, year, method, result)
    category = getattr(result, 'futures', None)
    if not category or not category.result:
        raise ShareCsvUnavailable('A futures calculation is unavailable. See Results & Review.')
    records = list(futures_rows(category))
    occurrences = dict(category.result.source_occurrences)
    for record, fact in zip(records, category.result.rows):
        record['broker_occurrences'] = json.dumps(plain([(ref, occurrences[ref]) for ref in fact.source_refs
                                                         if ref in occurrences]))
    for event in category.result.events:
        if not event.disposal_key or event.exempt:
            records.append(dict(row_type=event.kind, disposal_date=event.day, contract=event.contract.symbol,
                                contracts=event.quantity, evidence=json.dumps(plain(event), ensure_ascii=False),
                                broker_occurrences=json.dumps(plain([(ref, occurrences[ref]) for ref in event.sources
                                                                     if ref in occurrences]))))
    for lot in category.result.positions:
        records.append(dict(row_type='open_position', contract=lot.contract.symbol,
                            contracts=lot.quantity, evidence=json.dumps(plain(lot), ensure_ascii=False),
                            broker_occurrences=json.dumps(plain(occurrences.get(lot.source, ())))))
    for issue in category.requirements + category.qualifications:
        records.append(dict(row_type='review', qualifications=issue.message,
                            source_references=json.dumps(plain(issue.source_refs)),
                            broker_occurrences=json.dumps(plain([(ref, occurrences[ref]) for ref in issue.source_refs
                                                                 if ref in occurrences]))))
    if not records:
        raise ShareCsvUnavailable('No futures events or open positions are available for this year.')
    output = StringIO(newline='')
    writer = csv.DictWriter(output, ('row_type', 'disposal_id', 'disposal_date', 'contract', 'contracts',
        'proceeds_gbp', 'total_cost_gbp', 'gain_loss_gbp', 'source_references', 'broker_occurrences',
        'qualifications', 'evidence'))
    writer.writeheader()
    writer.writerows(records)
    validate_snapshot(directory, year, method, result)
    return output.getvalue().encode('utf-8-sig')
