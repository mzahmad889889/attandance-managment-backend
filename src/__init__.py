from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import JWTManager, get_jwt, verify_jwt_in_request
from src.extention import db
from src.db_ssl import connect_args
from src.apptime import now as app_now
from sqlalchemy import inspect, text
import logging
import os
import secrets

log = logging.getLogger(__name__)

# The only endpoints a door tablet's kiosk token may call.
KIOSK_ENDPOINTS = {'face.recognize', 'face.status', 'kiosk.kiosk_me'}

# Browsers may call the API only from these sites. Override with CORS_ORIGINS
# (comma-separated) when the frontend moves to another domain.
DEFAULT_CORS_ORIGINS = (
    'https://dyneaattendence.online,https://www.dyneaattendence.online,'
    'http://localhost:3000,http://127.0.0.1:3000'
)

def create_app():
    app = Flask(__name__)

    # Config
    app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
        'DATABASE_URL',
        "mysql+pymysql://root:@localhost/attandance_management_system"
    )
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db_connect_args = dict(connect_args())
    if app.config['SQLALCHEMY_DATABASE_URI'].startswith('mysql'):
        # PyMySQL waits forever on a socket read by default, so a MySQL server that accepts
        # the connection and then stalls would hang the request and every request queued
        # behind it. Fail fast; pool_pre_ping then hands out a fresh connection next time.
        db_connect_args.setdefault('connect_timeout', int(os.environ.get('DB_CONNECT_TIMEOUT', '10')))
        db_connect_args.setdefault('read_timeout', int(os.environ.get('DB_READ_TIMEOUT', '30')))
        db_connect_args.setdefault('write_timeout', int(os.environ.get('DB_WRITE_TIMEOUT', '30')))
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'connect_args': db_connect_args,
        # The database is a separate container that can restart under us; without this
        # the first query on a stale pooled connection fails instead of reconnecting.
        'pool_pre_ping': True,
    }
    jwt_secret = os.environ.get('JWT_SECRET', '').strip()
    if not jwt_secret:
        # A fixed fallback published in the source would let anyone mint admin tokens.
        # A random one is safe; the cost is that sign-ins end when the API restarts.
        jwt_secret = secrets.token_urlsafe(48)
        log.warning('[STARTUP] JWT_SECRET is not set; using a random key. Everyone, '
                    'kiosk tablets included, must sign in again after each restart. '
                    'Set JWT_SECRET to keep sign-ins across restarts.')
    app.config['JWT_SECRET_KEY'] = jwt_secret
    app.config['JWT_ACCESS_TOKEN_EXPIRES'] = 86400  # 24 hours
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max upload

    # Extensions
    db.init_app(app)
    JWTManager(app)
    origins = [o.strip() for o in os.environ.get('CORS_ORIGINS', DEFAULT_CORS_ORIGINS).split(',') if o.strip()]
    # The frontend sends a bearer token, never cookies, so credentials stay off.
    CORS(app, resources={r"/api/*": {"origins": origins}})

    @app.before_request
    def _confine_kiosk_tokens():
        """Keep door-tablet tokens to face scanning, and honour revocation."""
        if request.method == 'OPTIONS' or not request.headers.get('Authorization', '').startswith('Bearer '):
            return None
        try:
            verify_jwt_in_request(optional=True)
        except Exception:
            return None  # the endpoint's own @jwt_required reports the bad token
        if get_jwt().get('scope') != 'kiosk':
            return None
        if request.endpoint not in KIOSK_ENDPOINTS:
            return jsonify({'error': 'A kiosk tablet cannot open this page.'}), 403

        from src.auth_helpers import kiosk_device_id
        from src.models.kiosk_model import KioskDevice
        device = db.session.get(KioskDevice, kiosk_device_id())
        if not device or device.revoked:
            return jsonify({'error': 'This tablet has been switched off by an admin.',
                            'kiosk_revoked': True}), 401
        now = app_now()
        if not device.last_seen_at or (now - device.last_seen_at).total_seconds() > 300:
            device.last_seen_at = now
            db.session.commit()
        return None

    # Register blueprints
    from src.routes.auth_routes import auth_bp
    from src.routes.worker_routes import worker_bp
    from src.routes.attendance_routes import attendance_bp
    from src.routes.face_routes import face_bp
    from src.routes.report_routes import report_bp
    from src.routes.plant_routes import plant_bp
    from src.routes.shift_routes import shift_bp
    from src.routes.kiosk_routes import kiosk_bp
    from src.routes.machine_routes import hik_bp, machine_bp

    app.register_blueprint(auth_bp, url_prefix='/api/auth')
    app.register_blueprint(worker_bp, url_prefix='/api/workers')
    app.register_blueprint(attendance_bp, url_prefix='/api/attendance')
    app.register_blueprint(face_bp, url_prefix='/api/face')
    app.register_blueprint(report_bp, url_prefix='/api/reports')
    app.register_blueprint(plant_bp, url_prefix='/api/plants')
    app.register_blueprint(shift_bp, url_prefix='/api/shifts')
    app.register_blueprint(kiosk_bp, url_prefix='/api/kiosk')
    app.register_blueprint(machine_bp, url_prefix='/api/machines')
    app.register_blueprint(hik_bp, url_prefix='/api/hik')

    @app.route('/')
    def root():
        """Every route lives under /api, so without this the container answers 404 at '/'
        and a reverse-proxy health check marks it unhealthy and drops it from the pool."""
        return {'service': 'attendance-api', 'status': 'ok'}

    @app.route('/api/health')
    def health():
        """Unauthenticated probe reporting API and database state.

        Also completes the schema setup if it could not run at startup, so the app
        recovers on its own once the database becomes reachable.
        """
        try:
            db.session.execute(db.text('SELECT 1'))
        except Exception as exc:
            return {
                'status': 'degraded',
                'database': f'{type(exc).__name__}: {exc}',
                'startup_error': app.config.get('DB_INIT_ERROR'),
            }, 503

        if app.config.get('DB_INIT_ERROR'):
            _init_database(app)
        if app.config.get('DB_INIT_ERROR'):
            return {'status': 'degraded', 'database': 'connected',
                    'startup_error': app.config['DB_INIT_ERROR']}, 503
        return {'status': 'ok', 'database': 'connected'}

    with app.app_context():
        _init_database(app)

    return app


def _init_database(app):
    """Create tables, migrate, and seed reference data, recording failure instead of raising.

    Letting this raise would abort the import and take down the whole container, so
    an unreachable database becomes an unreachable API and the real error is visible
    only in container logs. Recording it keeps the app serving and lets /api/health
    report the cause.
    """
    try:
        db.create_all()
        _ensure_attendance_checkout_date()
        _ensure_attendance_shift_optional()
        _seed_initial_data()
        app.config['DB_INIT_ERROR'] = None
    except Exception as exc:
        app.config['DB_INIT_ERROR'] = f'{type(exc).__name__}: {exc}'
        app.logger.error('[STARTUP] Database initialisation failed: %s', exc)
        db.session.rollback()


def _ensure_attendance_checkout_date():
    """Add the checkout date to existing installations created before it existed."""
    if 'checkout_date' not in {column['name'] for column in inspect(db.engine).get_columns('attendance')}:
        db.session.execute(text('ALTER TABLE attendance ADD COLUMN checkout_date DATE NULL'))
        db.session.commit()


def _ensure_attendance_shift_optional():
    """Let new sessions be saved without a shift.

    Older installations created attendance.shift_type as NOT NULL, so a check-in for a
    worker without a shift failed with a database error.
    """
    if db.engine.dialect.name != 'mysql':
        return
    column = next((c for c in inspect(db.engine).get_columns('attendance') if c['name'] == 'shift_type'), None)
    if column is not None and not column.get('nullable', True):
        db.session.execute(text("ALTER TABLE attendance MODIFY shift_type ENUM('Day','Night','Rest') NULL"))
        db.session.commit()


def _seed_initial_data():
    """Seed initial admin user and reference data."""
    from src.models.user_model import User
    from src.models.plant_model import Plant
    from src.models.contractor_model import Contractor
    from src.models.worker_model import Worker
    import bcrypt

    # First admin, only on an empty database and only with credentials from the
    # environment. A built-in default password is the first thing an attacker tries.
    if User.query.count() == 0:
        admin_email = os.environ.get('ADMIN_EMAIL', '').strip()
        admin_password = os.environ.get('ADMIN_PASSWORD', '')
        if admin_email and len(admin_password) >= 8:
            hashed = bcrypt.hashpw(admin_password.encode(), bcrypt.gensalt()).decode()
            db.session.add(User(email=admin_email, password=hashed, role='admin', name='System Admin'))
        else:
            log.warning('[STARTUP] No users exist. Set ADMIN_EMAIL and ADMIN_PASSWORD '
                        '(8+ characters) and restart to create the first admin.')

    # Consolidate legacy and previously seeded aliases without losing workers.
    contractor_names = {
        'Fawad Ali': ['Fawad', 'fawad ali'],
        'Muhammad Zaman': ['Zaman', 'muhammad zama'],
    }
    for canonical_name, aliases in contractor_names.items():
        candidates = Contractor.query.filter(
            Contractor.name.in_([canonical_name, *aliases])
        ).order_by(Contractor.id).all()
        canonical = next((c for c in candidates if c.name == canonical_name), None)
        if canonical is None:
            canonical = candidates[0] if candidates else Contractor(name=canonical_name)
            if canonical not in candidates:
                db.session.add(canonical)
        canonical.name = canonical_name

        for duplicate in candidates:
            if duplicate.id == canonical.id:
                continue
            Worker.query.filter_by(contractor_id=duplicate.id).update(
                {'contractor_id': canonical.id}, synchronize_session=False
            )
            db.session.delete(duplicate)

    # Seed 4 plants
    plant_names = ['Plant A', 'Plant B', 'Plant C', 'Plant D']
    for i, pname in enumerate(plant_names, 1):
        if not Plant.query.filter_by(name=pname).first():
            db.session.add(Plant(name=pname, location=f'Section {chr(64+i)}', capacity=90))

    db.session.commit()