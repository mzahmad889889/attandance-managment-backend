from src.extention import db
import os
from datetime import datetime, timedelta
from src.apptime import now as app_now, today as app_today

# A session still open after this long is a forgotten check-out: the worker's next scan
# starts a new day instead of closing it. Below this, the next scan is always a check-out.
MISSED_CHECKOUT_HOURS = float(os.environ.get('MISSED_CHECKOUT_HOURS', '18'))


class AttendanceRecord(db.Model):
    """One work session: a check-in and, once the worker leaves, its check-out.

    A session belongs to the day it started (`date`), even when it ends after midnight
    (`checkout_date`). A worker can have several sessions on one day; the day's working
    time is the sum of them (see day_total_hours).
    """
    __tablename__ = 'attendance'

    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('workers.id'), nullable=False)
    date = db.Column(db.Date, nullable=False, default=app_today)
    checkout_date = db.Column(db.Date)

    # Kept for older records. The plant no longer works to shifts, so new sessions leave it
    # empty; src/__init__.py relaxes the old NOT NULL constraint on existing databases.
    shift_type = db.Column(db.Enum('Day', 'Night', 'Rest'), nullable=True)
    checkin_time = db.Column(db.Time)
    checkout_time = db.Column(db.Time)
    checkin_photo = db.Column(db.String(500))   # path to check-in snapshot
    checkout_photo = db.Column(db.String(500))

    # Calculated fields
    total_hours = db.Column(db.Float, default=0.0)
    overtime_hours = db.Column(db.Float, default=0.0)

    live_status = db.Column(db.Enum('IN', 'OUT'), default='OUT')
    status = db.Column(db.Enum('Present', 'Late', 'Absent', 'On Leave'), default='Absent')

    created_at = db.Column(db.DateTime, default=app_now)

    def checkin_at(self):
        """Full local datetime of the check-in, or None."""
        if not (self.date and self.checkin_time):
            return None
        return datetime.combine(self.date, self.checkin_time)

    def checkout_at(self):
        """Full local datetime of the check-out, or None while the worker is still in.

        Records made before checkout_date existed only hold a time; a check-out time
        earlier than the check-in then means the session ran past midnight.
        """
        if not self.checkout_time:
            return None
        end = datetime.combine(self.checkout_date or self.date or app_today(), self.checkout_time)
        start = self.checkin_at()
        if start and end < start:
            end += timedelta(days=1)
        return end

    @property
    def missed_checkout(self):
        """Closed without a check-out time because the worker forgot to scan out."""
        return self.live_status == 'OUT' and bool(self.checkin_time) and not self.checkout_time

    def calculate_hours(self, reference_time=None):
        """Elapsed working time; an open session counts up to now."""
        start = self.checkin_at()
        if not start:
            return
        if self.missed_checkout:
            # Nobody knows when the worker left; count nothing until an admin sets it.
            self.total_hours = 0.0
            self.overtime_hours = 0.0
            return
        end = self.checkout_at() or reference_time or app_now()
        if end < start:
            end = start
        total_minutes = round((end - start).total_seconds() / 60)
        overtime_minutes = max(0, total_minutes - 8 * 60)
        self.total_hours = round(total_minutes / 60, 2)
        self.overtime_hours = round(overtime_minutes / 60, 2)

    @property
    def overtime_minutes(self):
        return round((self.overtime_hours or 0) * 60)

    def to_dict(self):
        if self.checkin_time and (self.checkout_time or self.live_status == 'IN'):
            self.calculate_hours()
        w = self.worker
        return {
            'id': self.id,
            'worker_id': self.worker_id,
            'worker_code': w.worker_code if w else None,
            'worker_name': w.name if w else None,
            'plant_name': w.plant.name if w and w.plant else None,
            'contractor_name': w.contractor.name if w and w.contractor else None,
            'date': self.date.isoformat() if self.date else None,
            'checkin_date': self.date.isoformat() if self.date else None,
            'checkout_date': self.checkout_date.isoformat() if self.checkout_date else (
                self.date.isoformat() if self.checkout_time and self.date else None
            ),
            'shift_type': self.shift_type,
            'checkin_time': self.checkin_time.strftime('%H:%M') if self.checkin_time else None,
            'checkout_time': self.checkout_time.strftime('%H:%M') if self.checkout_time else None,
            'total_hours': self.total_hours,
            'overtime_hours': self.overtime_hours,
            'overtime_minutes': self.overtime_minutes,
            'live_status': self.live_status,
            'missed_checkout': self.missed_checkout,
            'status': self.status,
            'photo_url': f'/api/attendance/{self.id}/checkin-photo' if self.checkin_photo else None,
        }


def current_open_session(worker_id, now, expire=True):
    """The session the worker is in right now, or None.

    Any older session left open is marked as a missed check-out, so one forgotten scan
    cannot turn every later check-out into a check-in. With expire=False the newest open
    session is returned however old it is (someone explicitly asked to check out).

    Call with the worker row locked. The caller commits.
    """
    open_records = (AttendanceRecord.query
                    .filter_by(worker_id=worker_id, live_status='IN')
                    .order_by(AttendanceRecord.id.desc()).all())
    current = open_records[0] if open_records else None
    if current and expire:
        start = current.checkin_at()
        if not start or (now - start).total_seconds() > MISSED_CHECKOUT_HOURS * 3600:
            current = None
    for record in open_records:
        if record is not current:
            record.live_status = 'OUT'
            record.calculate_hours()
    return current


def sum_hours(records):
    """Total working hours of the given sessions (open ones count up to now)."""
    total = 0.0
    for r in records:
        if r.checkin_time:
            r.calculate_hours()
            total += r.total_hours or 0
    return round(total, 2)


def day_total_hours(worker_id, day):
    """A worker's total working hours for the sessions that started on `day`."""
    records = AttendanceRecord.query.filter_by(worker_id=worker_id, date=day).all()
    return sum_hours(records)


def daily_totals(records):
    """Group sessions by (worker_id, date) and sum each group.

    Returns {(worker_id, date): {'sessions': n, 'total_hours': h}}.
    """
    groups = {}
    for r in records:
        groups.setdefault((r.worker_id, r.date), []).append(r)
    return {
        key: {'sessions': len(items), 'total_hours': sum_hours(items)}
        for key, items in groups.items()
    }


def format_hours(hours):
    """7.5 -> '7h 30m'."""
    minutes = int(round((hours or 0) * 60))
    return f'{minutes // 60}h {minutes % 60:02d}m'
