from src.extention import db
from src.apptime import now as app_now


class KioskDevice(db.Model):
    """A tablet at the door that may only scan faces.

    Its token never expires on its own, so an admin switches a lost or replaced tablet
    off by revoking it here; src/__init__.py checks this on every kiosk request.
    """
    __tablename__ = 'kiosk_devices'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=app_now)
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
