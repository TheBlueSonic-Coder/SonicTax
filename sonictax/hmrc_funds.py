# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Refresh the official list on import; only public GOV.UK URLs leave the device."""
import hashlib
import io
import json
import os
import tempfile
import urllib.request
import zipfile
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from application_store import application_connection
from cgt_db.application import investments
from cgt_db.eri import EDITION_SQL, edition, valid_isin
from cgt_db.repository import StaleRevision, database_revision, transaction
from cgt_matching.database import _verify_files

PUBLICATION = 'https://www.gov.uk/api/content/government/publications/approved-offshore-reporting-funds'
TABLE = '{urn:oasis:names:tc:opendocument:xmlns:table:1.0}'
TEXT = '{urn:oasis:names:tc:opendocument:xmlns:text:1.0}'
HEADERS = ('Parent Fund', 'Sub Fund Name', 'ISIN No', 'Reporting Fund, with effect from', 'Ceased to be an RF on')
_PREPARE_REFERENCE = Lock()


def fetch(url):
    hosts = ('www.gov.uk', 'assets.publishing.service.gov.uk')
    def official(address):
        parts = urlsplit(address)
        if parts.scheme != 'https' or parts.netloc not in hosts:
            raise ValueError('Unexpected HMRC publication address.')
    official(url)
    with urllib.request.urlopen(url, timeout=15) as response:
        official(response.geturl())
        raw = response.read(24 * 1024 * 1024 + 1)
    if len(raw) > 24 * 1024 * 1024:
        raise ValueError('HMRC publication exceeds the supported download size.')
    return raw


def _date(text):
    for fmt in ('%d/%m/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return ''


def match_list(raw, isins=None):
    """Prepare all published share classes, or match a requested set directly."""
    matches = {} if isins is None else {isin: [] for isin in isins}
    header = None
    identified_rows = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if (archive.read('mimetype') != b'application/vnd.oasis.opendocument.spreadsheet'
                or archive.getinfo('content.xml').file_size > 320 * 1024 * 1024):
            raise ValueError('Unexpected HMRC spreadsheet format.')
        with archive.open('content.xml') as stream:
            for _, row in ET.iterparse(stream, events=('end',)):
                if row.tag != TABLE + 'table-row':
                    continue
                cells = []
                for cell in row:
                    if cell.tag not in (TABLE + 'table-cell', TABLE + 'covered-table-cell'):
                        continue
                    value = ' '.join(''.join(p.itertext()) for p in cell.findall(TEXT + 'p')).strip()
                    repeat = int(cell.get(TABLE + 'number-columns-repeated', '1'))
                    cells.extend([value] * min(repeat, 32 - len(cells)))
                    if len(cells) >= 32:
                        break
                row.clear()
                if all(name in cells for name in HEADERS):
                    header = [cells.index(name) for name in HEADERS]
                    ref = next(i for i,s in enumerate(cells) if s.startswith('HMRC Share Class Ref'))
                    continue
                if header is None or len(cells) <= max(*header, ref):
                    continue
                parent, name, isin, start, end = (cells[i] for i in header)
                isin = isin.strip().upper()
                if not valid_isin(isin):
                    continue
                identified_rows += 1
                if isins is None or isin in matches:
                    until = '' if end.lower() in ('', 'no data') else (_date(end) or '?')
                    matches.setdefault(isin, []).append([_date(start), until, cells[ref], ' · '.join(dict.fromkeys(
                        n for n in (parent, name) if n))])
    if not header or not identified_rows:
        raise ValueError('The HMRC workbook has no recognisable reporting-fund list.')
    return matches


def _reference_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def _save_reference(path, raw):
    path.parent.mkdir(exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temporary = Path(tmp.name)
            tmp.write(raw)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _edition_matches(cache, digest, raw, isins):
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Cached HMRC file differs from the saved edition.')
    index = cache / (digest + '.share-classes-v1.json')
    with _PREPARE_REFERENCE:
        try:
            saved = json.loads(index.read_bytes())
            payload = saved['publication']
            if (payload['source_sha256'] != digest or not isinstance(payload['rows'], dict)
                    or not payload['rows'] or saved['sha256'] != hashlib.sha256(_reference_bytes(payload)).hexdigest()):
                raise ValueError('Prepared HMRC reference differs from its source or checksum.')
            rows = payload['rows']
        except (OSError, ValueError, TypeError, KeyError):
            rows = match_list(raw)
            payload = {'source_sha256': digest, 'rows': rows}
            _save_reference(index, _reference_bytes({
                'publication': payload, 'sha256': hashlib.sha256(_reference_bytes(payload)).hexdigest()}))
    return {isin: rows.get(isin, []) for isin in isins}


def refresh(directory, *, retrieve=fetch, today=None, force=False):
    today = today or date.today()
    with application_connection(directory) as db:
        previous = edition(db)
        revision = database_revision(db)
        accounts = {r[0] for r in db.execute('SELECT broker_account_id FROM accounts')}
        periods, documents, _ = _verify_files(db, accounts)
        latest = max((end for spans in periods.values() for _, end in spans), default=None)
        isins = {isin for item in investments(db, verified_documents=documents)
                 for isin in item['isins'] if valid_isin(isin)}
    if latest is None:
        return 'Import a statement with a verified end date to check the list.'
    old = previous or dict(published=None, checked=None, digest=None, message='', matches={})
    published, digest, matches = old['published'], old['digest'], old['matches']
    checked, message = old['checked'], old['message']
    cache = Path(directory) / 'hmrc-fund-lists'
    cached = cache / (digest + '.ods') if digest else None
    due = not published or (latest - date.fromisoformat(published)).days > 28
    new_identity = not isins.issubset(matches)
    if not force and (not due or checked == today.isoformat()) and not (published and new_identity):
        return message or 'The saved HMRC list covers the statement date.'
    try:
        raw = None
        if force or (due and checked != today.isoformat()) or not cached or not cached.is_file():
            checked = today.isoformat()
            metadata = json.loads(retrieve(PUBLICATION))
            release = date.fromisoformat(metadata['public_updated_at'][:10]).isoformat()
            if published and release < published:
                raise ValueError('The publication predates the saved edition.')
            if not published or release > published or not cached or not cached.is_file():
                attachments = [a['url'] for a in metadata['details']['attachments']
                    if a.get('content_type') == 'application/vnd.oasis.opendocument.spreadsheet'
                    and urlsplit(a['url']).netloc == 'assets.publishing.service.gov.uk']
                if len(attachments) != 1:
                    raise ValueError('The official publication has no unique fund spreadsheet.')
                raw = retrieve(attachments[0])
                new_digest = hashlib.sha256(raw).hexdigest()
                fresh = _edition_matches(cache, new_digest, raw, isins)
                _save_reference(cache / (new_digest + '.ods'), raw)
                published, digest, matches = release, new_digest, fresh
        if raw is None and new_identity and cached:
            matches = _edition_matches(cache, digest, cached.read_bytes(), isins)
        message = 'HMRC list checked.'
    except (OSError, ValueError, TypeError, KeyError, StopIteration, ET.ParseError, zipfile.BadZipFile) as exc:
        message = 'HMRC check unavailable. ' + ('Using the last saved list. ' if digest else '') + str(exc)
        if new_identity and cached and cached.is_file():
            try:
                matches = _edition_matches(cache, digest, cached.read_bytes(), isins)
            except (OSError, ValueError, KeyError, StopIteration, ET.ParseError, zipfile.BadZipFile):
                pass  # Keep the previously checked matches.
    with application_connection(directory, writable=True) as db:
        try:
            with transaction(db, expected_revision=revision):
                if previous is None:
                    db.execute(EDITION_SQL.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1))
                db.execute('INSERT INTO hmrc_fund_editions(published,checked,digest,message,matches) VALUES(?,?,?,?,?)',
                           (published, checked or today.isoformat(), digest, message, json.dumps(matches, sort_keys=True)))
        except StaleRevision:
            return 'Another change occurred during the HMRC check. Check again.'
    return message


def check_now(directory):
    return refresh(directory, force=True)
