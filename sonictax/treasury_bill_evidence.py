"""Read-only evidence for the Treasury bill review form."""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from cgt_matching.database import _decimal
from cgt_matching.runner import _object
from cgt_matching.treasury_catalogue import (
    CATALOGUE, MANIFEST, STATUSES, fiscal_data_url, price_value, published_original, read_catalogue, retrieval_date,
)


REFERENCE = Path(__file__).resolve().parent / 'reference' / 'treasury-auctions'
DOCUMENT = r'https://www\.treasurydirect\.gov/instit/annceresult/press/preanre/\d{4}/([AR]_\d{8}_\d+\.pdf)'


@dataclass(frozen=True)
class TreasuryAuction:
    issue_date: str
    maturity_date: str
    price_per_100: str
    offering_url: str
    result_url: str
    catalogue_version: str = ''


def reviewed_pdf_auction(cusip, read):
    try:
        contents, _ = read('index.json')
    except FileNotFoundError:
        return None
    manifest = json.loads(contents, object_pairs_hook=_object)
    if type(manifest['format_version']) is not int or manifest['format_version'] != 1:
        raise ValueError('Unknown reference format')
    entry = manifest['auctions'].get(cusip)
    if entry is None:
        return None
    issue = date.fromisoformat(entry['issue_date'])
    maturity = date.fromisoformat(entry['maturity_date'])
    raw_price = entry['price_per_100']
    price_value(raw_price)
    if not issue < maturity:
        raise ValueError('Invalid auction terms')
    for key, prefix in (('offering', 'A_'), ('result', 'R_')):
        source = entry[key]
        name = re.fullmatch(DOCUMENT, source['url'])
        if name is None or not name[1].startswith(prefix):
            raise ValueError('Invalid TreasuryDirect document URL')
        document, digest = read(name[1])
        if not document.startswith(b'%PDF-') or digest != source['sha256']:
            raise ValueError('TreasuryDirect document does not match its recorded hash')
    return TreasuryAuction(issue.isoformat(), maturity.isoformat(), raw_price,
                           entry['offering']['url'], entry['result']['url'])


def fiscal_data_auction(cusip, read):
    manifest, _ = read(MANIFEST)
    data, _ = read(CATALOGUE)
    catalogue = read_catalogue(manifest, data)
    security = catalogue['securities'].get(cusip)
    if security is None:
        return None, ''
    if security['status'] != 'available':
        return None, security['status']
    original, = (event for event in security['auctions'] if event['reopening'] == 'No')
    source = catalogue['sources'][original['source']]
    published_original(original, retrieval_date(source['retrieved_at']))
    if original['issue_date'] != security['original_issue_date']:
        raise ValueError('The catalogue original issue dates do not agree')
    url = fiscal_data_url(source['endpoint'], cusip, original['issue_date'], catalogue['version'])
    return TreasuryAuction(original['issue_date'], original['maturity_date'], original['price'],
                           '', url, catalogue['version']), ''


def local_treasury_auction(candidate, *, input_hashes=None, resources=None):
    """Resolve original issuer evidence entirely from installed resources."""
    resources = {} if resources is None else resources

    def read(name):
        path = REFERENCE / name
        if path not in resources:
            try:
                contents = path.read_bytes()
            except OSError as error:
                resources[path] = error
            else:
                resources[path] = contents, hashlib.sha256(contents).hexdigest()
        resource = resources[path]
        if isinstance(resource, OSError):
            if input_hashes is not None:
                input_hashes[str(path)] = None
            raise resource
        if input_hashes is not None:
            input_hashes[str(path)] = resource[1]
        return resource

    pdf, api = None, None
    pdf_message, api_message = '', ''
    try:
        pdf = reviewed_pdf_auction(candidate.cusip, read)
    except FileNotFoundError:
        pdf_message = 'A local TreasuryDirect reference file is missing. Verify the terms directly.'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        pdf_message = 'Local TreasuryDirect evidence could not be verified. Verify the terms directly.'
    try:
        api, status = fiscal_data_auction(candidate.cusip, read)
        if status == 'conflicting':
            return None, STATUSES[status]
        if status:
            api_message = STATUSES[status]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        api_message = 'The local Treasury Fiscal Data catalogue could not be verified. Review the original terms.'

    if pdf and api and (pdf.issue_date, pdf.maturity_date, Decimal(pdf.price_per_100)) != (
            api.issue_date, api.maturity_date, Decimal(api.price_per_100)):
        return None, 'The Treasury Fiscal Data and reviewed TreasuryDirect PDFs disagree on the original terms.'
    auction = pdf or api
    if auction is None:
        return None, (api_message or pdf_message or 'No verified local auction evidence is available for this bill.')
    maturity = date.fromisoformat(auction.maturity_date)
    if maturity != candidate.broker_report_date or not 0 <= (maturity - candidate.broker_action_date).days <= 1:
        return auction, 'The retained TreasuryDirect maturity conflicts with the broker action or report date.'
    return auction, ''


def treasury_broker_amounts(candidate, sources):
    """Read gross values from the same versions named in the review."""
    purchase = sources.get(candidate.purchase, {}).get('attrs', {})
    redemption = sources.get(candidate.redemption, {}).get('attrs', {})
    try:
        paid = abs(_decimal(purchase, 'tradeMoney', signed=True))
        purchase_amount = (paid if purchase.get('currency') == 'USD' and paid > 0
                           and _decimal(purchase, 'proceeds', signed=True) == -paid else None)
    except ValueError:
        purchase_amount = None
    try:
        received = _decimal(redemption, 'proceeds', signed=True)
        face = _decimal(purchase, 'quantity', signed=True)
        redemption_amount = (received if redemption.get('currency') == 'USD' and face > 0 and received == face
                             and _decimal(redemption, 'quantity', signed=True) == -face else None)
    except ValueError:
        redemption_amount = None
    return purchase_amount, redemption_amount
