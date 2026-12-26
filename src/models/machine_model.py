import hashlib

from src.extention import db
from src.apptime import now as app_now


def hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


class FaceMachine(db.Model):
    """A Hikvision face terminal that pushes its scans to us.

    The terminal can only be given a host, a path and a port, so the secret that proves who
    is calling sits in the path. Only its hash is stored.
    """
    __tablename__ = 'face_machines'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    key_hash = db.Column(db.String(64), unique=True, nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=app_now, nullable=False)
    last_seen_at = db.Column(db.DateTime)
    revoked = db.Column(db.Boolean, default=False, nullable=False)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'last_seen_at': self.last_seen_at.isoformat() if self.last_seen_at else None,
            'revoked': bool(self.revoked),
        }


class MachineEvent(db.Model):
    """One scan received from a machine and what we did with it.

    The unique key makes a scan the machine sends twice count once.
    """
    __tablename__ = 'machine_events'
    __table_args__ = (db.UniqueConstraint('machine_id', 'event_key', name='uq_machine_event'),)

    id = db.Column(db.Integer, primary_key=True)
    machine_id = db.Column(db.Integer, db.ForeignKey('face_machines.id'), nullable=False)
    event_key = db.Column(db.String(64), nullable=False)
    employee_no = db.Column(db.String(64), nullable=False)
    worker_id = db.Column(db.Integer, db.ForeignKey('workers.id'))
    attendance_id = db.Column(db.Integer, db.ForeignKey('attendance.id'))
    sub_code = db.Column(db.Integer)
    scanned_at = db.Column(db.DateTime, nullable=False)    # machine's clock, plant time
    received_at = db.Column(db.DateTime, default=app_now, nullable=False)
    # checkin, checkout, ignored, or a problem (see PROBLEMS in machine_routes.py)
    result = db.Column(db.String(20), nullable=False, index=True)

    machine = db.relationship('FaceMachine')
    worker = db.relationship('Worker')

    def to_dict(self):
        return {
            'id': self.id,
            'machine_name': self.machine.name if self.machine else None,
            'employee_no': self.employee_no,
            'worker_name': self.worker.name if self.worker else None,
            'sub_code': self.sub_code,
            'scanned_at': self.scanned_at.isoformat(),
            'received_at': self.received_at.isoformat(),
            'result': self.result,
        }
