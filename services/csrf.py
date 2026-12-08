"""Session-bound CSRF tokens for server-rendered forms."""
from hmac import compare_digest
from secrets import token_hex

from flask import abort, request, session


def csrf_token(session_key):
    if session_key not in session:
        session[session_key] = token_hex(32)
    return session[session_key]


def protect_write(session_key):
    expected = session.get(session_key, "")
    submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not expected or not submitted.isascii() or not compare_digest(expected, submitted):
        abort(403)
