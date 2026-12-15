from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import create_access_token, jwt_required
from src.extention import db
from src.models.user_model import User
from src.auth_helpers import current_user, admin_required
from src.rate_limit import (
    login_limiter, client_ip, MAX_FAILURES_PER_EMAIL, MAX_FAILURES_PER_IP,
)
import bcrypt

auth_bp = Blueprint('auth', __name__)

MIN_PASSWORD_LENGTH = 8
# Compared against when the email is unknown, so a wrong email takes as long as a wrong
# password and the response time does not reveal which accounts exist.
_DUMMY_HASH = bcrypt.hashpw(b'not-a-real-password', bcrypt.gensalt()).decode()


def _too_many_attempts(seconds):
    minutes = max(1, round(seconds / 60))
    resp = jsonify({'error': f'Too many failed sign-in attempts. Try again in about {minutes} minute(s).'})
    resp.status_code = 429
    resp.headers['Retry-After'] = str(seconds)
    return resp


@auth_bp.route('/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email') or '').strip()
    password = str(data.get('password') or '').strip()

    if not email or not password:
        return jsonify({'error': 'Email and password required'}), 400

    email_key = f'email:{email.lower()}'
    ip_key = f'ip:{client_ip(request)}'
    wait = max(login_limiter.retry_after(email_key, MAX_FAILURES_PER_EMAIL),
               login_limiter.retry_after(ip_key, MAX_FAILURES_PER_IP))
    if wait:
        return _too_many_attempts(wait)

    user = User.query.filter_by(email=email).first()
    stored = user.password if user else _DUMMY_HASH
    try:
        ok = bcrypt.checkpw(password.encode(), stored.encode())
    except ValueError:
        ok = False
    if not user or not ok:
        login_limiter.record_failure(email_key)
        login_limiter.record_failure(ip_key)
        current_app.logger.warning('[AUTH] Failed sign-in from %s', client_ip(request))
        return jsonify({'error': 'Invalid credentials'}), 401

    login_limiter.reset(email_key)
    token = create_access_token(identity=str(user.id))
    return jsonify({
        'token': token,
        'user': user.to_dict()
    }), 200


@auth_bp.route('/me', methods=['GET'])
@jwt_required()
def me():
    user = current_user()
    if not user:
        return jsonify({'error': 'User not found'}), 404
    return jsonify({'user': user.to_dict()}), 200


@auth_bp.route('/change-password', methods=['POST'])
@jwt_required()
def change_password():
    """Let a signed-in person replace their own password."""
    user = current_user()
    if not user:
        return jsonify({'error': 'User not found'}), 404

    data = request.get_json(silent=True) or {}
    current_pw = str(data.get('current_password') or '')
    new_pw = str(data.get('new_password') or '')

    key = f'change-password:{user.id}'
    wait = login_limiter.retry_after(key, MAX_FAILURES_PER_EMAIL)
    if wait:
        return _too_many_attempts(wait)
    if not bcrypt.checkpw(current_pw.encode(), user.password.encode()):
        login_limiter.record_failure(key)
        return jsonify({'error': 'Your current password is not correct.'}), 400
    if len(new_pw) < MIN_PASSWORD_LENGTH:
        return jsonify({'error': f'The new password must be at least {MIN_PASSWORD_LENGTH} characters.'}), 400
    if new_pw == current_pw:
        return jsonify({'error': 'The new password must be different from the current one.'}), 400

    login_limiter.reset(key)
    user.password = bcrypt.hashpw(new_pw.encode(), bcrypt.gensalt()).decode()
    db.session.commit()
    return jsonify({'message': 'Password changed.'}), 200


@auth_bp.route('/register', methods=['POST'])
@admin_required
def register():
    """Admin-only: create admin or manager accounts."""
    data = request.get_json(silent=True) or {}
    email = str(data.get('email') or '').strip()
    password = str(data.get('password') or '').strip()
    role = data.get('role', 'manager')
    name = str(data.get('name') or '').strip()

    if not email or '@' not in email or not name:
        return jsonify({'error': 'Name and a valid email are required'}), 400
    if role not in ('admin', 'manager'):
        return jsonify({'error': 'Role must be admin or manager'}), 400
    if len(password) < MIN_PASSWORD_LENGTH:
        return jsonify({'error': f'Password must be at least {MIN_PASSWORD_LENGTH} characters'}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'Email already exists'}), 409

    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    user = User(email=email, password=hashed, role=role, name=name)
    db.session.add(user)
    db.session.commit()
    return jsonify({'user': user.to_dict()}), 201
