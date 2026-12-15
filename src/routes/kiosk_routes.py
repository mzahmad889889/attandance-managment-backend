"""Door tablets (kiosks).

An admin signs in on the tablet once and activates it. The tablet then holds a kiosk
token that can only scan faces, so a tablet left at the door cannot open worker records,
reports or settings. A lost tablet is switched off by revoking it.
"""
from datetime import timedelta

from flask import Blueprint, request, jsonify
from flask_jwt_extended import create_access_token, jwt_required

from src.extention import db
from src.models.kiosk_model import KioskDevice
from src.auth_helpers import KIOSK_SCOPE, admin_required, current_user, is_kiosk_token, kiosk_device_id

kiosk_bp = Blueprint('kiosk', __name__)

# Revocation, not expiry, ends a kiosk token: a door tablet that stopped working after a
# year without warning would be worse than one an admin can switch off at any time.
KIOSK_TOKEN_LIFETIME = timedelta(days=3650)


@kiosk_bp.route('/devices', methods=['GET'])
@admin_required
def list_devices():
    devices = KioskDevice.query.order_by(KioskDevice.id.desc()).all()
    return jsonify({'devices': [d.to_dict() for d in devices]}), 200


@kiosk_bp.route('/devices', methods=['POST'])
@admin_required
def create_device():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()[:100]
    if not name:
        return jsonify({'error': 'Give the tablet a name, for example "Main gate".'}), 400

    device = KioskDevice(name=name, created_by=current_user().id)
    db.session.add(device)
    db.session.commit()

    token = create_access_token(
        identity=f'kiosk:{device.id}',
        additional_claims={'scope': KIOSK_SCOPE},
        expires_delta=KIOSK_TOKEN_LIFETIME,
    )
    return jsonify({'device': device.to_dict(), 'token': token}), 201


@kiosk_bp.route('/devices/<int:device_id>/revoke', methods=['POST'])
@admin_required
def revoke_device(device_id):
    device = db.session.get(KioskDevice, device_id)
    if not device:
        return jsonify({'error': 'Tablet not found'}), 404
    device.revoked = True
    db.session.commit()
    return jsonify({'device': device.to_dict()}), 200


@kiosk_bp.route('/me', methods=['GET'])
@jwt_required()
def kiosk_me():
    """Lets the tablet confirm its token still works when the kiosk screen opens."""
    if not is_kiosk_token():
        return jsonify({'error': 'Not a kiosk token'}), 403
    device = db.session.get(KioskDevice, kiosk_device_id())
    return jsonify({'device': device.to_dict()}), 200
