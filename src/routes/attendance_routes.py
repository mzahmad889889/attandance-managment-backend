from flask import Blueprint, request, jsonify, send_file, current_app
from flask_jwt_extended import jwt_required
from src.extention import db
from src.models.attendance_model import AttendanceRecord, current_open_session, daily_totals, sum_hours
from src.models.worker_model import Worker
from src.auth_helpers import admin_required, current_user
from sqlalchemy import or_
from datetime import date, datetime, time, timedelta
from src.apptime import now as app_now, today as app_today
import os

attendance_bp = Blueprint('attendance', __name__)

# A session open longer than this is probably a forgotten check-out.
LONG_SESSION_HOURS = float(os.environ.get('LONG_SESSION_HOURS', '16'))
# How far back the dashboard looks for finished sessions that ran too long.
REVIEW_LOOKBACK_DAYS = int(os.environ.get('REVIEW_LOOKBACK_DAYS', '7'))
MAX_PER_PAGE = 200


@attendance_bp.route('/', methods=['GET'])
@jwt_required()
def list_attendance():
    page = request.args.get('page', 1, type=int)
    per_page = min(max(request.args.get('per_page', 50, type=int), 1), MAX_PER_PAGE)
    date_str = request.args.get('date')
    date_from_str = request.args.get('date_from')
    date_to_str = request.args.get('date_to')
    plant_id = request.args.get('plant_id', type=int)
    contractor_id = request.args.get('contractor_id', type=int)
    shift = request.args.get('shift')
    status = request.args.get('status')
    search = request.args.get('search', '')

    q = AttendanceRecord.query.join(Worker)

    if date_from_str or date_to_str:
        try:
            date_from = date.fromisoformat(date_from_str) if date_from_str else date.min
            date_to = date.fromisoformat(date_to_str) if date_to_str else date.max
            q = q.filter(
                AttendanceRecord.date <= date_to,
                or_(AttendanceRecord.checkout_date.is_(None), AttendanceRecord.checkout_date >= date_from),
            )
        except ValueError:
            pass
    elif date_str:
        try:
            d = date.fromisoformat(date_str)
            q = q.filter(or_(AttendanceRecord.date == d, AttendanceRecord.checkout_date == d))
        except ValueError:
            pass

    if plant_id:
        q = q.filter(Worker.plant_id == plant_id)
    if contractor_id:
        q = q.filter(Worker.contractor_id == contractor_id)
    if shift:
        q = q.filter(AttendanceRecord.shift_type == shift)
    if status:
        q = q.filter(AttendanceRecord.status == status)
    if search:
        q = q.filter(Worker.name.ilike(f'%{search}%') | Worker.worker_code.ilike(f'%{search}%'))

    total = q.count()
    records = q.order_by(AttendanceRecord.date.desc(), AttendanceRecord.checkin_time.desc()).paginate(
        page=page, per_page=per_page, error_out=False)

    # Each row also shows the worker's whole working time for that day, across all of the
    # day's sessions, not only the ones on this page.
    items = records.items
    totals = {}
    if items:
        worker_ids = {r.worker_id for r in items}
        days = {r.date for r in items}
        same_days = AttendanceRecord.query.filter(
            AttendanceRecord.worker_id.in_(worker_ids), AttendanceRecord.date.in_(days)).all()
        totals = daily_totals(same_days)

    rows = []
    for r in items:
        d = r.to_dict()
        t = totals.get((r.worker_id, r.date), {})
        d['day_total_hours'] = t.get('total_hours', r.total_hours)
        d['day_sessions'] = t.get('sessions', 1)
        rows.append(d)

    return jsonify({
        'records': rows,
        'total': total,
        'page': page,
        'pages': records.pages,
    }), 200


@attendance_bp.route('/today-stats', methods=['GET'])
@jwt_required()
def today_stats():
    today = app_today()
    total_workers = Worker.query.filter_by(is_active=True).count()
    records_today = AttendanceRecord.query.filter_by(date=today).all()
    present = len({r.worker_id for r in records_today if r.status in ('Present', 'Late')})
    live_in = (db.session.query(AttendanceRecord.worker_id)
               .filter(AttendanceRecord.live_status == 'IN').distinct().count())
    total_hours = sum_hours(records_today)
    overtime = sum(r.overtime_hours or 0 for r in records_today)

    return jsonify({
        'total_workers': total_workers,
        'present_today': present,
        'absent_today': max(0, total_workers - present),
        'live_in': live_in,
        'total_hours_today': total_hours,
        'total_overtime_hours': round(overtime, 2),
        'needs_review': len(_sessions_needing_review()),
        'date': today.isoformat(),
    }), 200


@attendance_bp.route('/checkin', methods=['POST'])
@jwt_required()
def manual_checkin():
    """Manual check-in by worker code."""
    data = request.get_json(silent=True) or {}
    worker_code = str(data.get('worker_code') or '').upper()

    worker = Worker.query.filter_by(worker_code=worker_code, is_active=True).first()
    if not worker:
        return jsonify({'error': 'Worker not found'}), 404

    # Lock the worker row so concurrent camera/manual requests cannot create
    # multiple open attendance records for the same worker.
    worker_id = worker.id
    db.session.rollback()  # so the reads below see what a concurrent scan just saved
    worker = Worker.query.filter_by(id=worker_id).with_for_update().first()
    now = app_now()
    record = current_open_session(worker.id, now)

    if record:
        return jsonify({'error': 'Already checked in', 'record': record.to_dict()}), 409

    record = AttendanceRecord(
        worker_id=worker.id,
        date=now.date(),
        shift_type=None,
        checkin_time=now.time().replace(microsecond=0),
        live_status='IN',
        status='Present',
    )
    db.session.add(record)
    db.session.commit()

    return jsonify({'message': 'Checked in', 'record': record.to_dict(), 'worker': worker.to_dict()}), 200


@attendance_bp.route('/checkout', methods=['POST'])
@jwt_required()
def manual_checkout():
    """Manual check-out by worker code."""
    data = request.get_json(silent=True) or {}
    worker_code = str(data.get('worker_code') or '').upper()

    worker = Worker.query.filter_by(worker_code=worker_code, is_active=True).first()
    if not worker:
        return jsonify({'error': 'Worker not found'}), 404

    worker_id = worker.id
    db.session.rollback()  # so the reads below see what a concurrent scan just saved
    worker = Worker.query.filter_by(id=worker_id).with_for_update().first()
    now = app_now()
    record = current_open_session(worker.id, now, expire=False)

    if not record:
        return jsonify({'error': 'Worker not checked in'}), 409

    record.checkout_time = now.time().replace(microsecond=0)
    record.checkout_date = now.date()
    record.live_status = 'OUT'
    record.calculate_hours()

    db.session.commit()
    return jsonify({'message': 'Checked out', 'record': record.to_dict(), 'worker': worker.to_dict()}), 200


def _sessions_needing_review():
    """Sessions that look like a forgotten check-out.

    Either still open after LONG_SESSION_HOURS, or already closed but longer than that,
    which is what happens when the next morning's scan closes yesterday's session.
    """
    now = app_now()
    found = []
    for r in AttendanceRecord.query.filter_by(live_status='IN').all():
        start = r.checkin_at()
        if start and (now - start).total_seconds() > LONG_SESSION_HOURS * 3600:
            found.append(r)

    # Forgotten check-outs the worker's next scan has moved past; they need a real time.
    found.extend(AttendanceRecord.query.filter(
        AttendanceRecord.live_status == 'OUT',
        AttendanceRecord.checkin_time.isnot(None),
        AttendanceRecord.checkout_time.is_(None),
    ).all())

    since = app_today() - timedelta(days=REVIEW_LOOKBACK_DAYS)
    closed = AttendanceRecord.query.filter(
        AttendanceRecord.live_status == 'OUT',
        AttendanceRecord.date >= since,
        AttendanceRecord.total_hours > LONG_SESSION_HOURS,
    ).all()
    for r in closed:
        r.calculate_hours()
        if (r.total_hours or 0) > LONG_SESSION_HOURS:
            found.append(r)
    found.sort(key=lambda r: r.checkin_at() or datetime.min)
    return found


@attendance_bp.route('/needs-review', methods=['GET'])
@jwt_required()
def needs_review():
    """Sessions an admin should check, for the dashboard warning."""
    records = _sessions_needing_review()
    return jsonify({
        'threshold_hours': LONG_SESSION_HOURS,
        'records': [r.to_dict() for r in records],
    }), 200


@attendance_bp.route('/<int:record_id>/correct', methods=['PUT'])
@admin_required
def correct_checkout(record_id):
    """Admin: set the real check-out of a session whose check-out was missed or wrong.

    Expects: { checkout_date: 'YYYY-MM-DD', checkout_time: 'HH:MM' }
    """
    record = db.session.get(AttendanceRecord, record_id)
    if not record:
        return jsonify({'error': 'Attendance record not found'}), 404

    data = request.get_json(silent=True) or {}
    try:
        out_date = date.fromisoformat(str(data.get('checkout_date') or ''))
        out_time = time.fromisoformat(str(data.get('checkout_time') or ''))
    except ValueError:
        return jsonify({'error': 'Enter the check-out date and time.'}), 400

    out_at = datetime.combine(out_date, out_time.replace(second=0, microsecond=0))
    start = record.checkin_at()
    if not start:
        return jsonify({'error': 'This record has no check-in time.'}), 400
    if out_at <= start:
        return jsonify({'error': 'Check-out must be after the check-in '
                                 f'({start.strftime("%Y-%m-%d %H:%M")}).'}), 400
    if out_at > app_now() + timedelta(minutes=1):
        return jsonify({'error': 'Check-out cannot be in the future.'}), 400

    old = record.checkout_at()
    record.checkout_date = out_at.date()
    record.checkout_time = out_at.time()
    record.live_status = 'OUT'
    record.calculate_hours()
    db.session.commit()

    admin = current_user()
    current_app.logger.info('[ATTENDANCE] Admin %s corrected record %s check-out: %s -> %s',
                            admin.id if admin else '?', record.id,
                            old.isoformat() if old else 'none', out_at.isoformat())
    return jsonify({'record': record.to_dict()}), 200


MAX_BULK_CLOSE = 500


@attendance_bp.route('/close-bulk', methods=['POST'])
@admin_required
def close_bulk():
    """Admin: close forgotten sessions with zero hours (check-out = check-in).

    For clearing test scans and old missed check-outs in one go. Only sessions without a
    check-out are touched; a session that already has a check-out keeps it.
    Expects: { ids: [record_id, ...] }
    """
    data = request.get_json(silent=True) or {}
    ids = data.get('ids')
    if not isinstance(ids, list) or not ids:
        return jsonify({'error': 'Select at least one record.'}), 400
    if len(ids) > MAX_BULK_CLOSE:
        return jsonify({'error': f'Select at most {MAX_BULK_CLOSE} records at a time.'}), 400
    try:
        ids = sorted({int(i) for i in ids})
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid record ids.'}), 400

    records = AttendanceRecord.query.filter(
        AttendanceRecord.id.in_(ids),
        AttendanceRecord.checkout_time.is_(None),
    ).all()
    closed = []
    for record in records:
        start = record.checkin_at()
        if not start:
            continue
        record.checkout_date = start.date()
        record.checkout_time = start.time()
        record.live_status = 'OUT'
        record.calculate_hours()
        closed.append(record.id)
    db.session.commit()

    admin = current_user()
    current_app.logger.info('[ATTENDANCE] Admin %s closed %d session(s) with zero hours: %s',
                            admin.id if admin else '?', len(closed), closed)
    return jsonify({'closed': len(closed), 'closed_ids': closed,
                    'skipped': len(ids) - len(closed)}), 200


@attendance_bp.route('/<int:record_id>/checkin-photo', methods=['GET'])
@jwt_required()
def checkin_photo(record_id):
    record = db.session.get(AttendanceRecord, record_id)
    if not record or not record.checkin_photo or not os.path.isfile(record.checkin_photo):
        return jsonify({'error': 'No photo'}), 404
    return send_file(record.checkin_photo, mimetype='image/jpeg', max_age=0)


@attendance_bp.route('/live-feed', methods=['GET'])
@jwt_required()
def live_feed():
    """Return recent 20 check-in/out events."""
    records = AttendanceRecord.query.filter_by(date=app_today()).order_by(
        AttendanceRecord.id.desc()
    ).limit(20).all()
    return jsonify({'records': [r.to_dict() for r in records]}), 200


@attendance_bp.route('/monitoring-active', methods=['GET'])
@jwt_required()
def monitoring_active():
    """Returns all workers currently 'IN', grouped by plant."""
    active_now = AttendanceRecord.query.filter_by(live_status='IN').all()

    plants = {}
    for r in active_now:
        p_name = r.worker.plant.name if r.worker and r.worker.plant else "Unknown"
        if p_name not in plants:
            plants[p_name] = []
        plants[p_name].append({
            'worker_name': r.worker.name,
            'worker_code': r.worker.worker_code,
            'checkin_time': r.checkin_time.strftime('%H:%M') if r.checkin_time else None,
            'contractor': r.worker.contractor.name if r.worker.contractor else None
        })

    return jsonify({'plants': plants}), 200
