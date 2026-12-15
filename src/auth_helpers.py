"""Who is calling: a signed-in person (admin or manager) or a kiosk tablet.

Person tokens carry the user id as their identity. Kiosk tokens carry 'kiosk:<device id>'
and a 'scope': 'kiosk' claim; src/__init__.py stops them at every endpoint except the
few a door tablet needs.
"""
from functools import wraps

from flask import jsonify
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request

from src.extention import db

KIOSK_SCOPE = 'kiosk'


def is_kiosk_token():
    return get_jwt().get('scope') == KIOSK_SCOPE


def kiosk_device_id():
    """Device id of the calling kiosk token, or None."""
    identity = str(get_jwt_identity() or '')
    if not identity.startswith('kiosk:'):
        return None
    try:
        return int(identity.split(':', 1)[1])
    except ValueError:
        return None


def current_user():
    """The signed-in User, or None for kiosk tokens and deleted accounts."""
    from src.models.user_model import User
    if is_kiosk_token():
        return None
    try:
        user_id = int(get_jwt_identity())
    except (TypeError, ValueError):
        return None
    return db.session.get(User, user_id)


def admin_required(fn):
    """Allow only signed-in admins."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request()
        user = current_user()
        if not user or user.role != 'admin':
            return jsonify({'error': 'Only an admin can do this.'}), 403
        return fn(*args, **kwargs)
    return wrapper
