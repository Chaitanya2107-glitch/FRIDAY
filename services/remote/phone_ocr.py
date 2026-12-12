"""The signed P4 photo review consumes one approval before calling M1."""

import hashlib
import json
import uuid

from services import ocr
from services.failure_log import record

from .commands import fields
from .phone_files import PhoneFiles, filename
from .phone_handoff import store
from .security import Denied
from .transport_store import identifier


def scan_args(args):
    return {'id': identifier(fields(args, ('id',))['id'])}


def confirm_args(args):
    fields(args, ('id', 'token', 'confirmed'), ('text',))
    identifier(args['id'])
    identifier(args['token'])
    if args['confirmed'] is not True:
        raise Denied('ocr_confirmation_required')
    if 'text' in args:
        try:
            ocr.confirmation_text(ocr.Draft('', 0), confirmed=True, text=args['text'])
        except ocr.OcrError as error:
            raise Denied('invalid_ocr_text') from error
    return dict(args)


def _bound(text):
    if len(json.dumps(text, ensure_ascii=True)) <= 7000:
        return text
    # The P4 outbox counts escaped JSON bytes, including surrogate pairs.
    while len(json.dumps(text, ensure_ascii=True)) > 6950:
        text = text[:len(text) * 3 // 4]
    return text + '…'


def _check(service, device, epoch, action):
    service.check(epoch, device)
    service.authorize_entry(device, service.registry.get(action))


def scan(service, device, epoch, args):
    data, owner = store(service), device['id']
    files = PhoneFiles(service, data)
    with data.db() as db:
        row = files.row(db, owner, args['id'], 'ocr')
        if not row['complete']:
            raise Denied('incomplete_file')
        if db.execute('SELECT 1 FROM outbox WHERE id=? AND device=? AND expires_at>?',
                      (row['id'], owner, data.clock())).fetchone():
            return {'queued': True}
    try:
        photo = files.quarantine(True) / (row['id'] + '-' + filename(row['name']))
        if photo.is_symlink() or getattr(photo, 'is_junction', lambda: False)() or not photo.is_file():
            raise Denied('unsafe_quarantine')
        with photo.open('rb') as source:
            image = source.read(ocr.MAX_IMAGE_BYTES + 1)
        if len(image) != row['size'] or hashlib.sha256(image).hexdigest() != row['sha256']:
            raise Denied('file_rejected')
        draft = ocr.recognize(ocr.decode(image))
        text = _bound(draft.text[:1601])
        kind = 'ocr_review'
        payload = {'text': text, 'needs_typing': draft.needs_typing or text != draft.text, 'token': uuid.uuid4().hex}
    except (OSError, ocr.OcrError) as error:
        message = str(error) if isinstance(error, ocr.OcrError) else 'The laptop could not read this quarantined photo.'
        record(None, 'ocr', 'phone image recognition', message)
        kind, payload = 'ocr_result', {'text': message + '\nRetake the photo or type the problem.'}
    with service.effects:
        _check(service, device, epoch, 'phone_ocr_scan')
        data.put(owner, kind, payload, once=row['id'])
    return {'queued': True}


def confirm(service, device, epoch, args):
    args = confirm_args(args)
    data, owner = store(service), device['id']
    with service.effects:
        _check(service, device, epoch, 'phone_ocr_confirm')
        with data.db() as db:
            row = db.execute("SELECT payload FROM outbox WHERE id=? AND device=? AND type='ocr_review' AND expires_at>?",
                             (args['id'], owner, data.clock())).fetchone()
            if row is None:
                raise Denied('ocr_review_expired')
            payload = json.loads(row['payload'])
            if payload['token'] != args['token']:
                raise Denied('ocr_review_expired')
            draft = ocr.Draft(payload['text'], 0 if payload['needs_typing'] else 100)
            try:
                ocr.confirmation_text(draft, confirmed=True, text=args.get('text'))
            except ocr.OcrError as error:
                raise Denied('ocr_text_required') from error
            db.execute("UPDATE outbox SET type='ocr_consumed', payload='{}', delivered=? WHERE id=?",
                       (data.clock(), args['id']))
    value = ocr.confirm(draft, confirmed=True, text=args.get('text'))
    with service.effects:
        _check(service, device, epoch, 'phone_ocr_confirm')
        data.put(owner, 'ocr_result', {'text': _bound(value.render()),
                                          'verification': value.verification.status if value.verification else 'unverified'})
    return {'queued': True}
