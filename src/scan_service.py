"""The plant's scan rule, shared by the door tablet and the Hikvision machines.

A worker's first scan checks them in and the next one checks them out, at any time of day.
"""
import os
from collections import namedtuple

from src.extention import db
from src.models.attendance_model import AttendanceRecord, current_open_session
from src.models.worker_model import Worker

# A worker who stays in front of the camera, or turns back at the door, would otherwise be
# checked out seconds after checking in. Scans this soon after the worker's last check-in
# or check-out are answered but change nothing.
SCAN_COOLDOWN_MINUTES = float(os.environ.get('SCAN_COOLDOWN_MINUTES', '10'))

# action: 'checkin', 'checkout', 'ignored' (repeat scan), 'already_in' or 'not_in'.
# last_action/last_at describe the scan an 'ignored' one repeated.
ScanResult = namedtuple('ScanResult', 'action record last_action last_at')


def lock_worker(worker_id):
    """Lock the worker row so two scans arriving together cannot both check the worker in.

    Ends the current transaction first: MySQL would otherwise keep showing the attendance
    rows as they were before we waited for the lock, and miss the other scan's check-in.
    """
    db.session.rollback()
    return Worker.query.filter_by(id=worker_id).with_for_update().first()


def last_scan(worker_id, open_record):
    """The worker's most recent check-in or check-out as (action, datetime)."""
    if open_record:
        return 'checkin', open_record.checkin_at()
    closed = (AttendanceRecord.query
              .filter(AttendanceRecord.worker_id == worker_id,
                      AttendanceRecord.checkout_time.isnot(None))
              .order_by(AttendanceRecord.id.desc()).first())
    return ('checkout', closed.checkout_at()) if closed else (None, None)


def apply_scan(worker, at, mode='auto', save_photo=None):
    """Check the worker in or out at `at` (plant local time).

    The caller holds the worker lock and commits, or rolls back when nothing changed.
    `save_photo` is called only if the scan counts, and returns the stored path.
    """
    open_record = current_open_session(worker.id, at, expire=(mode != 'checkout'))
    action = mode if mode != 'auto' else ('checkout' if open_record else 'checkin')
    if action == 'checkin' and open_record:
        return ScanResult('already_in', open_record, None, None)
    if action == 'checkout' and not open_record:
        return ScanResult('not_in', None, None, None)

    last_action, last_at = last_scan(worker.id, open_record)
    # Either side of the last scan: the tablet's and a machine's clocks can differ a little.
    if last_at is not None and abs((at - last_at).total_seconds()) < SCAN_COOLDOWN_MINUTES * 60:
        return ScanResult('ignored', open_record, last_action, last_at)

    photo = save_photo() if save_photo else None
    if action == 'checkin':
        record = AttendanceRecord(
            worker_id=worker.id,
            date=at.date(),
            shift_type=None,
            checkin_time=at.time().replace(microsecond=0),
            checkin_photo=photo,
            live_status='IN',
            status='Present',
        )
        db.session.add(record)
    else:
        record = open_record
        record.checkout_time = at.time().replace(microsecond=0)
        record.checkout_date = at.date()
        record.checkout_photo = photo
        record.live_status = 'OUT'
        record.calculate_hours()
    return ScanResult(action, record, last_action, last_at)
