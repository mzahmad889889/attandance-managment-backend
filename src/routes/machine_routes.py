"""Hikvision face machines.

An admin adds a machine and types the address shown once into the machine's "HTTP
Listening" page. The machine recognises the worker itself and sends us the worker's code
and the time; the scan then follows the same rule as the door tablet.
"""
import secrets
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from src.apptime import now as app_now
from src.auth_helpers import admin_required, current_user
from src.extention import db
from src.hikvision import read_event, read_scan
from src.models.attendance_model import AttendanceRecord
from src.models.machine_model import FaceMachine, MachineEvent, hash_key
from src.models.worker_model import Worker
from src.scan_service import SCAN_COOLDOWN_MINUTES, apply_scan, lock_worker

machine_bp = Blueprint('machine', __name__)
hik_bp = Blueprint('hik', __name__)

MAX_EVENT_BYTES = 4 * 1024 * 1024  # an event with a face picture is a few hundred KB
MAX_CLOCK_AHEAD = timedelta(minutes=5)

# Results an admin has to look at: the scan did not change anyone's attendance.
PROBLEMS = (
    'unknown_worker',  # no active worker has this code
    'late',            # arrived after a newer scan of the same worker was already counted
    'bad_clock',       # the machine's clock is ahead of the real time
    'not_accepted',    # the machine did not report a successful check
)
PROBLEM_DAYS = 7


@machine_bp.route('/', methods=['GET'])
@admin_required
def list_machines():
    machines = FaceMachine.query.order_by(FaceMachine.id.desc()).all()
    result = []
    for m in machines:
        last = MachineEvent.query.filter_by(machine_id=m.id).order_by(MachineEvent.id.desc()).first()
        result.append({**m.to_dict(), 'last_event': last.to_dict() if last else None})
    return jsonify({'machines': result}), 200


@machine_bp.route('/', methods=['POST'])
@admin_required
def create_machine():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()[:100]
    if not name:
        return jsonify({'error': 'Give the machine a name, for example "Main gate".'}), 400

    # Hex, because someone types it on the machine's settings page.
    key = secrets.token_hex(16)
    machine = FaceMachine(name=name, key_hash=hash_key(key), created_by=current_user().id)
    db.session.add(machine)
    db.session.commit()
    return jsonify({'machine': machine.to_dict(), 'path': f'/api/hik/{key}'}), 201


@machine_bp.route('/<int:machine_id>/revoke', methods=['POST'])
@admin_required
def revoke_machine(machine_id):
    machine = db.session.get(FaceMachine, machine_id)
    if not machine:
        return jsonify({'error': 'Machine not found'}), 404
    machine.revoked = True
    db.session.commit()
    return jsonify({'machine': machine.to_dict()}), 200


@machine_bp.route('/problems', methods=['GET'])
@admin_required
def list_problems():
    """Recent scans that were received but not counted."""
    query = MachineEvent.query.filter(
        MachineEvent.result.in_(PROBLEMS),
        MachineEvent.received_at >= app_now() - timedelta(days=PROBLEM_DAYS))
    events = query.order_by(MachineEvent.id.desc()).limit(50).all()
    return jsonify({'events': [e.to_dict() for e in events], 'total': query.count(), 'days': PROBLEM_DAYS}), 200


@hik_bp.route('/<key>', methods=['POST'])
def receive_event(key):
    """A push from a machine.

    Everything understood is answered 200, counted or not, because the machine sends an
    event again until it gets one. Only a real failure on our side answers 5xx.
    """
    machine = FaceMachine.query.filter_by(key_hash=hash_key(key)).first()
    if not machine or machine.revoked:
        return jsonify({'error': 'Unknown machine'}), 401
    if (request.content_length or 0) > MAX_EVENT_BYTES:
        return jsonify({'error': 'Event too large'}), 413

    request.max_form_memory_size = MAX_EVENT_BYTES  # pictures can come as plain form parts
    machine_id, added_at = machine.id, machine.created_at
    now = app_now()
    if not machine.last_seen_at or (now - machine.last_seen_at).total_seconds() > 60:
        machine.last_seen_at = now
        db.session.commit()

    event = read_event(request)
    scan = read_scan(event) if event else None
    # Scans from before the machine was added here are its old memory, not attendance.
    if scan is None or scan.scanned_at < added_at.replace(microsecond=0):
        return jsonify({'status': 'ok'}), 200

    try:
        result = _handle_scan(machine_id, scan, now)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        # Only the unique event key means "seen before"; anything else must be sent again.
        if not _already_received(machine_id, _event_key(scan)):
            current_app.logger.exception('[MACHINE] %s: scan could not be saved', machine_id)
            return jsonify({'error': 'Try again'}), 500
        result = 'duplicate'
    except Exception:
        # Handled here because Flask's own error log would print the address, key included.
        db.session.rollback()
        current_app.logger.exception('[MACHINE] %s: scan could not be saved', machine_id)
        return jsonify({'error': 'Try again'}), 500
    current_app.logger.info('[MACHINE] %s: scan of %s at %s -> %s',
                            machine_id, scan.employee_no, scan.scanned_at, result)
    return jsonify({'status': 'ok'}), 200


def _event_key(scan):
    # The serial number restarts when the machine is reset, so the time is part of the key.
    return hash_key(f'{scan.serial_no}:{scan.employee_no}:{scan.sub_code}:{scan.scanned_at.isoformat()}')


def _already_received(machine_id, event_key):
    return db.session.query(MachineEvent.id).filter_by(machine_id=machine_id, event_key=event_key).first() is not None


def _handle_scan(machine_id, scan, now):
    """Apply one scan and log it in the same transaction. Returns the result."""
    worker = Worker.query.filter(func.lower(Worker.worker_code) == scan.employee_no.lower(),
                                 Worker.is_active == True).first()
    if worker:
        worker = lock_worker(worker.id)
    # Checked under the lock, so a resend that arrives during the first copy waits for it.
    if _already_received(machine_id, _event_key(scan)):
        db.session.rollback()
        return 'duplicate'

    record = None
    if not scan.accepted:
        result = 'not_accepted'
    elif not worker:
        result = 'unknown_worker'
    elif scan.scanned_at > now + MAX_CLOCK_AHEAD:
        result = 'bad_clock'
    elif _newer_scan_counted(worker.id, scan.scanned_at):
        # Slotting it in between would silently turn later check-ins into check-outs.
        result = 'late'
    else:
        applied = apply_scan(worker, scan.scanned_at)
        result, record = applied.action, applied.record
        db.session.flush()

    db.session.add(MachineEvent(
        machine_id=machine_id, event_key=_event_key(scan), employee_no=scan.employee_no,
        worker_id=worker.id if worker else None, attendance_id=record.id if record else None,
        sub_code=scan.sub_code, scanned_at=scan.scanned_at, received_at=now, result=result,
    ))
    return result


def _newer_scan_counted(worker_id, at):
    """Whether the worker already has a check-in or check-out clearly later than `at`."""
    since = at.date() - timedelta(days=1)
    records = AttendanceRecord.query.filter(
        AttendanceRecord.worker_id == worker_id,
        db.or_(AttendanceRecord.date >= since, AttendanceRecord.checkout_date >= since)).all()
    # The tablet's and the machine's clocks may differ a little; that is a repeat scan.
    limit = at + timedelta(minutes=SCAN_COOLDOWN_MINUTES)
    return any(t and t >= limit for r in records for t in (r.checkin_at(), r.checkout_at()))
