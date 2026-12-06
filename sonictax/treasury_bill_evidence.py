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


REFERENCE = Path(__file__).resolve().parent / 'reference' / 'treasury-auctions'
DOCUMENT = r'https://www\.treasurydirect\.gov/instit/annceresult/press/preanre/\d{4}/([AR]_\d{8}_\d+\.pdf)'


@dataclass(frozen=True)
class TreasuryAuction:
    issue_date: str
    maturity_date: str
    price_per_100: str
    offering_url: str
    result_url: str


def local_treasury_auction(candidate, *, input_hashes=None):
    """Read the curated original offering and result without using the network."""
    def read(path):
        try:
            contents = path.read_bytes()
        except OSError:
            if input_hashes is not None:
                input_hashes[str(path)] = None
            raise
        digest = hashlib.sha256(contents).hexdigest()
        if input_hashes is not None:
            input_hashes[str(path)] = digest
        return contents, digest

    try:
        contents, _ = read(REFERENCE / 'index.json')
        manifest = json.loads(contents.decode('utf-8'), object_pairs_hook=_object)
        if type(manifest['format_version']) is not int or manifest['format_version'] != 1:
            raise ValueError('Unknown reference format')
        entry = manifest['auctions'].get(candidate.cusip)
        if entry is None:
            return None, 'No verified local auction evidence is available for this bill.'
        issue = date.fromisoformat(entry['issue_date'])
        maturity = date.fromisoformat(entry['maturity_date'])
        raw_price = entry['price_per_100']
        if (not issue < maturity or not isinstance(raw_price, str)
                or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', raw_price) or not 0 < Decimal(raw_price) <= 100):
            raise ValueError('Invalid auction terms')
        for key, prefix in (('offering', 'A_'), ('result', 'R_')):
            source = entry[key]
            name = re.fullmatch(DOCUMENT, source['url'])
            if name is None or not name[1].startswith(prefix):
                raise ValueError('Invalid TreasuryDirect document URL')
            document, digest = read(REFERENCE / name[1])
            if not document.startswith(b'%PDF-') or digest != source['sha256']:
                raise ValueError('TreasuryDirect document does not match its recorded hash')
        auction = TreasuryAuction(issue.isoformat(), maturity.isoformat(), raw_price,
                                  entry['offering']['url'], entry['result']['url'])
    except FileNotFoundError:
        return None, 'A local TreasuryDirect reference file is missing. Verify the terms directly.'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        return None, 'Local TreasuryDirect evidence could not be verified. Verify the terms directly.'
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
