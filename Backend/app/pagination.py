"""Signed, scoped keyset cursors. Tokens never grant authorization."""
import base64
from datetime import timezone
import hashlib
import hmac
import json

from fastapi import HTTPException
from sqlalchemy import func, select

from .clock import utcnow
from .config import settings


def fail(code='CURSOR_INVALID', status=400):
    raise HTTPException(status, detail={'code': code})


def scope_hash(scope):
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def encode_cursor(scope, **values):
    payload = dict(v=1, scope=scope_hash(scope), exp=int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 3600, **values)
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).rstrip(b'=')
    signature = hmac.new(settings().jwt_secret.encode(), b'agrivalue-pagination-v1:' + body, hashlib.sha256).hexdigest()
    return body.decode() + '.' + signature


def decode_cursor(token, scope):
    try:
        if len(token) > 4096:
            raise ValueError()
        body, signature = token.split('.')
        expected = hmac.new(settings().jwt_secret.encode(), b'agrivalue-pagination-v1:' + body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        payload = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        if (payload['v'] != 1 or payload['scope'] != scope_hash(scope)
                or type(payload['exp']) is not int or payload['exp'] <= utcnow().replace(tzinfo=timezone.utc).timestamp()):
            raise ValueError()
        return payload
    except (ValueError, KeyError, TypeError, UnicodeError):
        fail()


def record_page(db, response, model, query, serialize, *, kind, user, limit, offset, pagination, cursor, descending=False):
    """Legacy arrays are bounded; opt-in cursors return metadata envelopes.

    Authorization must already be expressed in query and is re-evaluated on
    every page. The ID fence is not a frozen permission/data snapshot.
    """
    use_cursor = pagination == 'cursor' or cursor is not None
    if use_cursor and offset:
        fail()
    scope = dict(kind=kind, user=user.id, role=user.role, limit=limit, descending=descending)
    if use_cursor:
        if cursor:
            payload = decode_cursor(cursor, scope)
            last, fence = payload.get('last'), payload.get('fence')
            if type(last) is not int or type(fence) is not int or not 0 <= last <= fence:
                fail()
            query = query.where(model.id < last if descending else model.id > last)
        else:
            fence = db.scalar(query.with_only_columns(func.max(model.id)).order_by(None)) or 0
        query = query.where(model.id <= fence)
    order = model.id.desc() if use_cursor and descending else model.id.asc()
    rows = list(db.scalars(query.order_by(order).offset(0 if use_cursor else offset).limit(limit + 1)))
    has_more = len(rows) > limit
    selected = rows[:limit]
    items = serialize(selected)
    response.headers['X-Has-More'] = str(has_more).lower()
    if not use_cursor:
        if has_more:
            response.headers['X-Next-Offset'] = str(offset + limit)
            response.headers['Link'] = f'</api/v1/{kind}?limit={limit}&offset={offset + limit}>; rel="next"'
        return items
    next_cursor = encode_cursor(scope, last=selected[-1].id, fence=fence) if has_more else None
    return dict(items=items, limit=limit, offset=0, has_more=has_more, next_cursor=next_cursor, pagination='cursor')
