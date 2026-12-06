# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from ibkr_flex import FlexParseError, parse_bytes


def trade(**changes):
    values = dict(accountId='U1', levelOfDetail='EXECUTION', transactionID='T1',
                  tradeID='E1', ibOrderID='O1', currency='GBP',
                  dateTime='01-Jan-2612:00:00', quantity='1.000', tradePrice='12.3400')
    values.update(changes)
    return ET.Element('Trade', values)


def cash(**changes):
    values = dict(accountId='U1', levelOfDetail='DETAIL', transactionID='C1',
                  currency='GBP', dateTime='01-Jan-2612:00:00', amount='-2.5000')
    values.update(changes)
    return ET.Element('CashTransaction', values)


def action(**changes):
    values = dict(accountId='U1', levelOfDetail='DETAIL', transactionID='A1', actionID='G1',
                  currency='GBP', dateTime='01-Jan-2612:00:00', quantity='-10.000')
    values.update(changes)
    return ET.Element('CorporateAction', values)


def statement(account='U1', from_date='01-Jan-26', to_date='31-Mar-26'):
    result = ET.Element('FlexStatement', dict(accountId=account, fromDate=from_date,
                                            toDate=to_date, period=''))
    for tag in ('Trades', 'CashTransactions', 'CorporateActions'):
        ET.SubElement(result, tag)
    return result


def document(*statements):
    root = ET.Element('FlexQueryResponse', dict(type='AF', queryName='synthetic'))
    container = ET.SubElement(root, 'FlexStatements', dict(count=str(len(statements))))
    container.extend(statements)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


class ParserTests(unittest.TestCase):
    def test_empty_sections_have_zero_counts_and_account(self):
        result = parse_bytes(document(statement()))
        expected = dict(trade=0, order=0, cash=0, corporate_action=0)
        self.assertEqual(result.counts, expected)
        self.assertEqual(result.counts_by_account, {'U1': expected})

    def test_all_record_kinds_and_exact_attributes(self):
        source = statement()
        source.find('Trades').append(trade(extraUnknown='keep', description='A & B'))
        source.find('CashTransactions').append(cash())
        source.find('CorporateActions').append(action())
        result = parse_bytes(document(source))
        self.assertEqual(result.counts, dict(trade=1, order=0, cash=1, corporate_action=1))
        self.assertEqual(dict(result.records[0].attributes), source.find('Trades/Trade').attrib)

    def test_multi_account_and_reporting_periods(self):
        first, second = statement(), statement('U2', '01-Apr-26', '30-Jun-26')
        first.find('Trades').append(trade())
        second.find('Trades').append(trade(accountId='U2'))
        result = parse_bytes(document(first, second))
        self.assertEqual(set(result.counts_by_account), {'U1', 'U2'})
        self.assertEqual(result.counts_by_account['U2']['trade'], 1)
        self.assertEqual(result.statements[1].attributes['fromDate'], '01-Apr-26')
        self.assertEqual(len(set(r.locator for r in result.records)), 2)

    def test_same_account_multiple_periods_retains_occurrences(self):
        first, second = statement(), statement(to_date='30-Jun-26')
        first.find('Trades').append(trade())
        second.find('Trades').append(trade())
        result = parse_bytes(document(first, second))
        self.assertEqual(result.counts_by_account['U1']['trade'], 2)
        self.assertEqual([r.statement_index for r in result.records], [1, 2])

    def test_trade_order_level_is_separate_from_execution(self):
        source = statement()
        source.find('Trades').extend([trade(), trade(levelOfDetail='ORDER', transactionID='')])
        result = parse_bytes(document(source))
        self.assertEqual(result.counts['trade'], 1)
        self.assertEqual(result.counts['order'], 1)

    def test_explicit_order_element_is_retained(self):
        source = statement()
        order = trade(levelOfDetail='ORDER')
        order.tag = 'Order'
        del order.attrib['transactionID']
        source.find('Trades').append(order)
        parsed = parse_bytes(document(source)).records[0]
        self.assertEqual(parsed.kind, 'order')
        self.assertEqual(dict(parsed.attributes), order.attrib)

    def test_book_trade_with_empty_execution_id_is_valid(self):
        source = statement()
        source.find('Trades').append(trade(ibExecID='', transactionType='BookTrade', notes='Ep'))
        self.assertEqual(parse_bytes(document(source)).counts['trade'], 1)

    def test_option_indicators_preserved_without_interpretation(self):
        source = statement()
        for indicator in ('Ep', 'A', 'Ex', 'E', 'A;P'):
            source.find('Trades').append(trade(notes=indicator, assetCategory='OPT',
                                               expiry='16-Oct-26', putCall='P', strike='12.500'))
        result = parse_bytes(document(source))
        self.assertEqual([r.attributes['notes'] for r in result.records], ['Ep', 'A', 'Ex', 'E', 'A;P'])
        self.assertTrue(all(r.attributes['strike'] == '12.500' for r in result.records))

    def test_corporate_action_legs_are_not_merged(self):
        source = statement()
        source.find('CorporateActions').extend([action(), action(transactionID='A2', quantity='20')])
        rows = parse_bytes(document(source)).records
        self.assertEqual(len(rows), 2)
        self.assertEqual([r.attributes['actionID'] for r in rows], ['G1', 'G1'])
        self.assertEqual([r.attributes['quantity'] for r in rows], ['-10.000', '20'])

    def test_decimal_strings_preserved(self):
        source = statement()
        amount = '-00012345678901234567890.123456789012345678900'
        source.find('CashTransactions').append(cash(amount=amount, fxRateToBase='1E-20'))
        row = parse_bytes(document(source)).records[0]
        self.assertEqual(row.attributes['amount'], amount)
        self.assertEqual(row.attributes['fxRateToBase'], '1E-20')

    def test_missing_identifiers_all_supported_record_types(self):
        for factory, section, keys in (
            (trade, 'Trades', ('transactionID',)),
            (cash, 'CashTransactions', ('transactionID',)),
            (action, 'CorporateActions', ('transactionID', 'actionID'))):
            for key in keys:
                for value in (None, '', ' '):
                    with self.subTest(factory=factory.__name__, key=key, value=value):
                        source, row = statement(), factory()
                        if value is None:
                            del row.attrib[key]
                        else:
                            row.set(key, value)
                        source.find(section).append(row)
                        with self.assertRaisesRegex(FlexParseError, key):
                            parse_bytes(document(source))

    def test_missing_order_identifier(self):
        source = statement()
        row = trade(levelOfDetail='ORDER')
        del row.attrib['ibOrderID']
        source.find('Trades').append(row)
        with self.assertRaisesRegex(FlexParseError, 'orderID'):
            parse_bytes(document(source))

    def test_missing_metadata(self):
        for key in ('accountId', 'fromDate', 'toDate'):
            with self.subTest(key=key):
                source = statement()
                del source.attrib[key]
                with self.assertRaisesRegex(FlexParseError, key):
                    parse_bytes(document(source))

    def test_missing_sections_are_not_empty_sections(self):
        for tag in ('Trades', 'CashTransactions', 'CorporateActions'):
            with self.subTest(tag=tag):
                source = statement()
                source.remove(source.find(tag))
                with self.assertRaisesRegex(FlexParseError, 'missing sections'):
                    parse_bytes(document(source))

    def test_malformed_and_truncated_xml(self):
        for xml in (b'', b'<broken>', document(statement())[:-20], b'<x a="1" a="2"/>'):
            with self.subTest(xml=xml[:20]):
                with self.assertRaises(FlexParseError):
                    parse_bytes(xml)

    def test_wrong_root_namespace_and_error_response(self):
        for xml in (b'<FlexStatement/>', b'<FlexStatementResponse><Status>Fail</Status></FlexStatementResponse>',
                    document(statement()).replace(b'<FlexQueryResponse ', b'<FlexQueryResponse xmlns="urn:unknown" ')):
            with self.subTest(xml=xml[:40]):
                with self.assertRaises(FlexParseError):
                    parse_bytes(xml)

    def test_statement_count_mismatch_or_empty(self):
        for xml in (document(), document(statement()).replace(b'count="1"', b'count="2"'),
                    document(statement()).replace(b'count="1"', b'count="many"')):
            with self.assertRaises(FlexParseError):
                parse_bytes(xml)

    def test_unknown_section_and_nested_relevant_record_rejected(self):
        for tag in ('UnknownTransactions', 'UnsupportedPositions'):
            with self.subTest(tag=tag):
                source = statement()
                ET.SubElement(source, tag).append(trade())
                with self.assertRaisesRegex(FlexParseError, 'unsupported statement section'):
                    parse_bytes(document(source))

    def test_unknown_record_or_summary_level_rejected(self):
        for factory, section in ((trade, 'Trades'), (cash, 'CashTransactions'),
                                 (action, 'CorporateActions')):
            for mode in ('tag', 'detail', 'missing_detail'):
                with self.subTest(section=section, mode=mode):
                    source, row = statement(), factory()
                    if mode == 'tag':
                        row.tag = 'UnexpectedRecord'
                    elif mode == 'detail':
                        row.set('levelOfDetail', 'SUMMARY')
                    else:
                        del row.attrib['levelOfDetail']
                    source.find(section).append(row)
                    with self.assertRaises(FlexParseError):
                        parse_bytes(document(source))

    def test_duplicate_section_rejected(self):
        source = statement()
        ET.SubElement(source, 'Trades')
        with self.assertRaisesRegex(FlexParseError, 'duplicate section'):
            parse_bytes(document(source))

    def test_wrong_account_rejected(self):
        source = statement()
        source.find('Trades').append(trade(accountId='U2'))
        with self.assertRaisesRegex(FlexParseError, 'accountId'):
            parse_bytes(document(source))

    def test_nested_record_content_and_unexpected_text_rejected(self):
        for mode in ('child', 'text', 'tail'):
            source, row = statement(), trade()
            if mode == 'child':
                ET.SubElement(row, 'Trade')
            elif mode == 'text':
                row.text = 'unexpected'
            else:
                row.tail = 'unexpected'
            source.find('Trades').append(row)
            with self.assertRaises(FlexParseError):
                parse_bytes(document(source))

    def test_missing_financial_fields_or_bad_numeric_values(self):
        for field, value in (('quantity', ''), ('tradePrice', 'NaN'), ('quantity', '1,000'),
                             ('currency', ''), ('dateTime', '')):
            with self.subTest(field=field, value=value):
                source = statement()
                source.find('Trades').append(trade(**{field: value}))
                with self.assertRaisesRegex(FlexParseError, field):
                    parse_bytes(document(source))

    def test_ancillary_records_retained_and_not_counted_as_transactions(self):
        source = statement()
        ET.SubElement(source, 'AccountInformation', dict(accountId='U1', currency='GBP'))
        funds = ET.SubElement(source, 'StmtFunds', dict(custom='keep'))
        row = ET.SubElement(funds, 'StatementOfFundsLine', dict(accountId='U1', amount='2.000'))
        rates = ET.SubElement(source, 'ConversionRates')
        ET.SubElement(rates, 'ConversionRate', dict(rate='1.00000'))
        parsed = parse_bytes(document(source))
        self.assertEqual(len(parsed.statements[0].ancillary_records), 2)
        self.assertEqual(sum(parsed.counts.values()), 0)
        self.assertEqual(dict(parsed.statements[0].ancillary_records[0].attributes), row.attrib)
        self.assertEqual(parsed.statements[0].section_attributes['StmtFunds']['custom'], 'keep')

    def test_unknown_ancillary_child_is_not_silently_ignored(self):
        source = statement()
        ET.SubElement(source, 'StmtFunds').append(trade())
        with self.assertRaisesRegex(FlexParseError, 'unsupported ancillary record'):
            parse_bytes(document(source))

    def test_declarations_and_processing_instructions_rejected(self):
        valid = document(statement()).split(b'?>', 1)[1]
        for prefix in (b'<!DOCTYPE FlexQueryResponse [<!ENTITY x "expanded">]>',
                       b'<!DOCTYPE FlexQueryResponse SYSTEM "file:///never-read">',
                       b'<?processing unsupported?>'):
            with self.subTest(prefix=prefix):
                with self.assertRaises(FlexParseError):
                    parse_bytes(prefix + valid)

    def test_input_bytes_and_original_xml_preservation(self):
        xml = document(statement())
        self.assertEqual(parse_bytes(xml).original_xml, xml)
        with self.assertRaises(TypeError):
            parse_bytes(xml.decode('utf-8'))

    def test_result_attributes_are_read_only(self):
        source = statement()
        source.find('Trades').append(trade())
        result = parse_bytes(document(source))
        with self.assertRaises(TypeError):
            result.records[0].attributes['quantity'] = '2'

    def test_parser_has_no_database_access(self):
        source = statement()
        source.find('Trades').append(trade())
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite access forbidden')):
            self.assertEqual(parse_bytes(document(source)).counts['trade'], 1)

    def test_declared_section_count_mismatch_rejected(self):
        source = statement()
        source.find('Trades').set('count', '2')
        source.find('Trades').append(trade())
        with self.assertRaisesRegex(FlexParseError, 'count'):
            parse_bytes(document(source))

    def test_unknown_encoding_reported_as_parse_error(self):
        xml = document(statement()).replace(b'utf-8', b'unsupported-encoding')
        with self.assertRaises(FlexParseError):
            parse_bytes(xml)

    def test_utf16_declaration_cannot_bypass_doctype_rejection(self):
        body = document(statement()).split(b'?>', 1)[1].decode('utf-8')
        xml = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE FlexQueryResponse>' + body
        with self.assertRaisesRegex(FlexParseError, 'DOCTYPE'):
            parse_bytes(xml.encode('utf-16'))


if __name__ == '__main__':
    unittest.main()
