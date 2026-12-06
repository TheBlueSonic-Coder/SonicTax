# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Investor-facing wording for fund settings and review notices."""
from application_review import issue_family


FUND_SALE_EVIDENCE = ('For disposals, SonicTax checks the exact share class and effective dates against the saved HMRC list. '
                      'Eligible offshore ETFs can use the configured non-reporting assumption. '
                      'Use Investments & Funds to review exceptions or record supporting evidence.')
FUND_PAYMENT_EVIDENCE = ('Eligible fund payments can use the configured dividend assumption. '
                         'A supported savings treatment takes precedence. An offshore fund’s qualifying investments '
                         'test can affect the treatment. Saved investor decisions apply within their recorded scope.')
FUND_SALE_QUESTION = 'Does any undistributed income apply to this sale?'
FUND_SALE_GUIDANCE = ('This sale uses reporting-fund treatment. Check the fund’s UK investor report for '
                      '“excess reportable income”. Any amount that applies to the units you sold increases '
                      'their cost for tax. '
                      'Enter the amount per unit in Investments & Funds, or confirm zero for this sale if none applies.')


def corporate_review_explanation(event, *, include_context=True):
    kind = event['kind']
    route = event['route']
    if event.get('rights'):
        rights = event['rights']
        description = f'The broker recorded {rights.allocated} rights.'
        action = 'Check the issuer terms and broker records to establish which rights were sold, exercised or expired, and the dates and amounts involved.'
    elif route == 'removal' or kind == 'Broker removal':
        quantity = next((attrs['quantity'].lstrip('-') for _, attrs in event['legs'] if attrs.get('quantity')), '')
        description = f'The broker removed {quantity} shares from the account.' if quantity else 'The broker removed the holding from the account.'
        action = 'Check whether ownership rights and the existing tax cost continued after the removal. Use separate evidence for any later dissolution.'
    elif route == 'merger':
        removed = next((attrs['quantity'].lstrip('-') for _, attrs in event['legs']
                        if attrs.get('quantity', '').startswith('-')), '')
        delivered = next((attrs['quantity'] for _, attrs in event['legs']
                          if attrs.get('quantity') and not attrs['quantity'].startswith('-')), '')
        description = (f'The broker recorded {removed} shares surrendered and {delivered} shares received.'
                       if removed and delivered and len(event['legs']) == 2 else 'The broker recorded an exchange of shares.')
        action = 'Check the merger terms, the shares delivered and any cash or fractional settlement so SonicTax can establish the UK treatment.'
    elif route == 'spinoff' or kind == 'Spin-off / share distribution':
        quantity = next((attrs['quantity'] for _, attrs in event['legs']
                         if attrs.get('quantity') and not attrs['quantity'].startswith('-')), '')
        description = (f'The broker recorded a distribution of {quantity} shares.' if quantity else
                       'The broker recorded a distribution of shares.')
        action = 'Establish the UK treatment using the issuer terms and supply the valuation and exchange-rate evidence that applies.'
    elif kind in ('Stock split', 'Consolidation'):
        description = f'The broker recorded a {kind.lower()}.'
        if event['legs'][0][1].get('assetCategory') == 'OPT':
            action = 'Check the broker’s contract adjustment and supply the records that link the old and new contracts and quantities.'
        else:
            action = 'Check the issuer ratio and the broker quantities before and after the change. Supply the missing statement or issuer evidence if they cannot be reconciled.'
    elif kind == 'Treasury bill maturity':
        description = 'The broker recorded a Treasury bill redemption.'
        action = 'Check the original issue terms and the dates and amounts for your purchase and redemption.'
    else:
        description = f'The broker recorded this event as {kind.lower()}.'
        action = 'Check the issuer terms and broker records to establish what changed in the holding and whether any cash or new securities were received.'
    context = f"{event['label']} · {event['day']:%d %b %Y}. " if include_context else ''
    return f'{context}{description} {action}'


def review_wording(issue):
    """Keep routing and original calculation evidence independent of display text."""
    route, title, guidance = issue_family(issue.code, issue.message)
    message = issue.message
    if route == 'conflict' or issue.code == 'share_fee_policy':
        return route, title, guidance
    if issue.code in ('fund_eri_conflict', 'fund_eri_period'):
        title = 'Check the zero saved for this sale' if issue.code == 'fund_eri_conflict' else 'Check the fund reporting period'
        return route, title, message
    if issue.code == 'share_eri_basis' and issue.source_refs:
        return route, FUND_SALE_QUESTION, FUND_SALE_GUIDANCE
    if issue.code == 'income_classification' and message.startswith('PIL requires review: '):
        reason = message.removeprefix('PIL requires review: ')
        if reason == 'the applicable saved policy requires individual source review':
            reason = 'Your saved policy asks you to check each payment.'
        else:
            reason = reason[:1].upper() + reason[1:].rstrip('.') + '.'
        return route, 'How should this payment in lieu of a dividend be taxed?', (
            reason + ' Check the broker record and choose the treatment for this payment.')
    if issue.code == 'income_classification' and message.startswith('Confirm full-source UK treatment for distribution;'):
        return route, 'How should this distribution be taxed?', (
            'Check the payment description and the issuer’s information, then choose its UK tax treatment.')
    if issue.code == 'withholding_attribution':
        message = message.replace('Import the missing distribution or review its UK period/exclusion; '
                                  'changing ETF treatment will not resolve this.',
                                  'Import the missing payment or check which UK tax year it belongs to '
                                  'and whether it should be excluded.')
    return route, title, message
