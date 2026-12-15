from flask import Blueprint, request, jsonify, send_file, current_app
from flask_jwt_extended import jwt_required
from src.extention import db
from src.models.worker_model import Worker
from src.models.plant_model import Plant
from src.models.contractor_model import Contractor
import os, base64, binascii, io, re
from datetime import datetime

worker_bp = Blueprint('workers', __name__)

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), '..', '..', 'uploads', 'workers')
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Worker codes become file names, so they may hold only letters, digits, '-' and '_'.
WORKER_CODE_RE = re.compile(r'^[A-Za-z0-9_-]{1,20}$')
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_PER_PAGE = 200


def _save_photo(photo_b64, worker_code):
    """Decode an uploaded photo, check it is a real image, and store it as a clean JPEG.

    Re-encoding drops anything appended to the image and anything that only pretends to
    be one. Raises ValueError for data that is not a usable picture.
    """
    if not isinstance(photo_b64, str):
        raise ValueError('photo must be a base64 string')
    if ',' in photo_b64:
        photo_b64 = photo_b64.split(',', 1)[1]
    try:
        raw = base64.b64decode(photo_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError('photo is not valid base64')
    if not raw or len(raw) > MAX_PHOTO_BYTES:
        raise ValueError('photo is empty or too large')

    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(raw)) as img:
            if img.width > 4000 or img.height > 4000:
                raise ValueError('photo is too large')
            path = os.path.join(UPLOAD_DIR, f'{worker_code}.jpg')
            img.convert('RGB').save(path, 'JPEG', quality=90)
    except ValueError:
        raise
    except Exception:
        raise ValueError('photo is not a valid image')
    return path


def _photo_error():
    return jsonify({'error': 'The photo is not a valid JPEG or PNG image.'}), 400


def _next_worker_code():
    last = Worker.query.order_by(Worker.id.desc()).first()
    if last and last.worker_code:
        try:
            num = int(last.worker_code[1:]) + 1
        except Exception:
            num = 1
    else:
        num = 1
    return f'W{num:04d}'


@worker_bp.route('/', methods=['GET'])
@jwt_required()
def list_workers():
    page = request.args.get('page', 1, type=int)
    per_page = min(max(request.args.get('per_page', 50, type=int), 1), MAX_PER_PAGE)
    search = request.args.get('search', '')
    plant_id = request.args.get('plant_id', type=int)
    contractor_id = request.args.get('contractor_id', type=int)
    shift = request.args.get('shift')

    q = Worker.query.filter_by(is_active=True)
    if search:
        q = q.filter(Worker.name.ilike(f'%{search}%') | Worker.worker_code.ilike(f'%{search}%'))
    if plant_id:
        q = q.filter_by(plant_id=plant_id)
    if contractor_id:
        q = q.filter_by(contractor_id=contractor_id)
    if shift:
        q = q.filter_by(shift_type=shift)

    total = q.count()
    workers = q.order_by(Worker.id.desc()).paginate(page=page, per_page=per_page, error_out=False)
    return jsonify({
        'workers': [w.to_dict(include_today=True) for w in workers.items],
        'total': total,
        'page': page,
        'pages': workers.pages,
    }), 200


@worker_bp.route('/<int:worker_id>', methods=['GET'])
@jwt_required()
def get_worker(worker_id):
    w = Worker.query.get_or_404(worker_id)
    return jsonify({'worker': w.to_dict(include_today=True)}), 200


@worker_bp.route('/', methods=['POST'])
@jwt_required()
def create_worker():
    data = request.get_json(silent=True) or {}

    # Auto-generate worker code if not provided
    worker_code = str(data.get('worker_code') or '').strip() or _next_worker_code()
    if not WORKER_CODE_RE.match(worker_code):
        return jsonify({'error': 'Worker code may contain only letters, digits, - and _ (max 20).'}), 400
    if not str(data.get('name') or '').strip():
        return jsonify({'error': 'Worker name is required'}), 400
    if Worker.query.filter_by(worker_code=worker_code).first():
        return jsonify({'error': 'Worker code already exists'}), 409

    plant = db.session.get(Plant, data.get('plant_id')) if data.get('plant_id') else None
    contractor = db.session.get(Contractor, data.get('contractor_id')) if data.get('contractor_id') else None
    if not plant or not contractor:
        return jsonify({'error': 'Invalid plant or contractor'}), 400

    # Determine shift assignment explicitly:
    # - If the key 'shift_type' is present in payload, use its value (even if None) => explicit nil
    # - If absent, fall back to system default 'Day'
    if 'shift_type' in data:
        chosen_shift = data['shift_type']  # may be None
    else:
        chosen_shift = 'Day'

    w = Worker(
        worker_code=worker_code,
        name=str(data.get('name')).strip(),
        age=data.get('age'),
        cnic=data.get('cnic'),
        phone=data.get('phone'),
        shift_type=chosen_shift,
        plant_id=plant.id,
        contractor_id=contractor.id,
    )

    # Handle photo
    photo_b64 = data.get('photo')
    if photo_b64:
        try:
            w.photo_path = _save_photo(photo_b64, worker_code)
        except ValueError:
            return _photo_error()

    db.session.add(w)
    db.session.commit()

    # Ensure explicit nil (None) is persisted as NULL in the DB.
    # Some SQLAlchemy Enum/ORM defaults can coerce or apply defaults on insert; when the client
    # explicitly requested null, run an explicit UPDATE to set the column to NULL.
    if 'shift_type' in data and data['shift_type'] is None:
        try:
            from sqlalchemy import text
            db.session.execute(text("UPDATE workers SET shift_type = NULL WHERE id = :id"), {'id': w.id})
            db.session.commit()
        except Exception:
            # best-effort - ignore failures here but continue returning created worker
            pass

    return jsonify({'worker': w.to_dict()}), 201


@worker_bp.route('/<int:worker_id>', methods=['PUT'])
@jwt_required()
def update_worker(worker_id):
    w = Worker.query.get_or_404(worker_id)
    data = request.get_json(silent=True) or {}

    w.name = data.get('name', w.name)
    w.age = data.get('age', w.age)
    w.cnic = data.get('cnic', w.cnic)
    w.phone = data.get('phone', w.phone)

    # Track whether shift_type key was present to handle explicit nulls
    shift_present = 'shift_type' in data
    if shift_present:
        w.shift_type = data.get('shift_type')

    if data.get('plant_id'):
        if not db.session.get(Plant, data['plant_id']):
            return jsonify({'error': 'Invalid plant'}), 400
        w.plant_id = data['plant_id']
    if data.get('contractor_id'):
        if not db.session.get(Contractor, data['contractor_id']):
            return jsonify({'error': 'Invalid contractor'}), 400
        w.contractor_id = data['contractor_id']

    photo_b64 = data.get('photo')
    if photo_b64:
        if not WORKER_CODE_RE.match(w.worker_code or ''):
            return jsonify({'error': 'This worker code cannot be used as a photo name'}), 400
        try:
            w.photo_path = _save_photo(photo_b64, w.worker_code)
        except ValueError:
            return _photo_error()

    db.session.commit()

    # If client explicitly sent null for shift_type, ensure NULL is persisted in DB
    if shift_present and data.get('shift_type') is None:
        try:
            from sqlalchemy import text
            db.session.execute(text("UPDATE workers SET shift_type = NULL WHERE id = :id"), {'id': w.id})
            db.session.commit()
        except Exception:
            pass

    return jsonify({'worker': w.to_dict()}), 200


@worker_bp.route('/<int:worker_id>', methods=['DELETE'])
@jwt_required()
def delete_worker(worker_id):
    w = Worker.query.get_or_404(worker_id)
    w.is_active = False
    db.session.commit()
    return jsonify({'message': 'Worker deactivated'}), 200


@worker_bp.route('/<int:worker_id>/photo', methods=['GET'])
@jwt_required()
def get_photo(worker_id):
    # Face photos are biometric data: only signed-in staff may load them.
    w = Worker.query.get_or_404(worker_id)
    if w.photo_path and os.path.isfile(w.photo_path):
        return send_file(w.photo_path, mimetype='image/jpeg', max_age=0)
    return jsonify({'error': 'No photo'}), 404


@worker_bp.route('/meta', methods=['GET'])
@jwt_required()
def meta():
    plants = Plant.query.all()
    contractors = Contractor.query.all()
    return jsonify({
        'plants': [p.to_dict() for p in plants],
        'contractors': [c.to_dict() for c in contractors],
    }), 200
