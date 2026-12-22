"""
Face recognition routes using InsightFace (ArcFace).
Falls back to OpenCV + DeepFace if insightface not available.
"""
from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required
from src.extention import db
from src.models.worker_model import Worker
from src.models.attendance_model import AttendanceRecord, day_total_hours, current_open_session
import os, base64, json, threading
import numpy as np
from datetime import date, datetime
from src.apptime import now as app_now, today as app_today

face_bp = Blueprint('face', __name__)

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), '..', '..', 'uploads', 'workers')
SNAPSHOT_DIR = os.path.join(os.path.dirname(__file__), '..', '..', 'uploads', 'snapshots')
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

# ---------- AI Engine Init ----------
_face_engine = None
_use_insightface = False
# The server handles requests on several threads now. Loading guards against two threads
# each building a model; inference is serialised because one frame already saturates the
# CPU, and running two at once only makes both slower while starving other requests.
_load_lock = threading.Lock()
_infer_lock = threading.Lock()

# A kiosk in Live Mode posted a frame every few seconds whether or not the last one had
# finished, and each waiting frame parked a server thread on these locks with no limit.
# Once the few threads were all parked, every other request - logins included - queued
# behind them and the API went silent. Waits are now bounded, and a frame that cannot get
# the engine promptly is turned away with a retryable status instead of holding a thread.
RECOGNIZE_WAIT_SECONDS = float(os.environ.get('FACE_BUSY_WAIT', '2'))
REGISTER_WAIT_SECONDS = float(os.environ.get('FACE_REGISTER_WAIT', '15'))


class EngineBusy(Exception):
    """Another frame held the engine for longer than the caller was willing to wait."""


class EngineLoading(Exception):
    """The model is still loading, as it is for a minute or so after the server starts."""


def _busy_response(message, loading=False):
    """429 while another frame is processed, 503 while loading; both are safe to retry."""
    resp = jsonify({'error': message, 'match': False, 'busy': not loading, 'loading': loading})
    resp.status_code = 503 if loading else 429
    resp.headers['Retry-After'] = '5' if loading else '2'
    return resp


def _get_engine(wait=True):
    """Return (engine, use_insightface), loading the model on first use.

    With wait=False, a load already under way in another thread raises EngineLoading
    rather than parking this thread until the model is ready.
    """
    global _face_engine, _use_insightface
    if _face_engine is not None:
        return _face_engine, _use_insightface

    if not _load_lock.acquire(blocking=wait):
        raise EngineLoading()
    try:
        if _face_engine is not None:
            return _face_engine, _use_insightface

        try:
            import insightface
            from insightface.app import FaceAnalysis
            app = FaceAnalysis(name='buffalo_sc', providers=['CPUExecutionProvider'])
            app.prepare(ctx_id=0, det_size=(320, 320))
            _face_engine = app
            _use_insightface = True
            print("[FACE] Using InsightFace engine")
            return _face_engine, _use_insightface
        except Exception as e:
            print(f"[FACE] InsightFace not available ({e}), trying DeepFace...")

        try:
            from deepface import DeepFace
            _face_engine = DeepFace
            _use_insightface = False
            print("[FACE] Using DeepFace engine")
            return _face_engine, _use_insightface
        except Exception as e:
            print(f"[FACE] DeepFace also failed ({e}). Face recognition unavailable.")
            return None, False
    finally:
        _load_lock.release()


def warm_engine():
    """Load the model ahead of the first request (gunicorn calls this after each worker starts)."""
    engine, use_insight = _get_engine()
    kind = 'insightface' if use_insight else ('deepface' if engine else 'none')
    print(f"[FACE] Warm-up finished: engine={kind}")


def _b64_to_np(b64_str):
    """Convert base64 image to numpy array."""
    import cv2
    if ',' in b64_str:
        b64_str = b64_str.split(',')[1]
    img_bytes = base64.b64decode(b64_str)
    np_arr = np.frombuffer(img_bytes, np.uint8)
    img = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    return img


def _largest_face(faces):
    """The person closest to the camera, not a colleague passing behind them."""
    return max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))


def _extract_embedding(img_np, wait_seconds=RECOGNIZE_WAIT_SECONDS):
    """Extract embedding from numpy image, return list of floats or None.

    Raises EngineBusy if the engine stays occupied for more than wait_seconds, and
    EngineLoading if the model is still being loaded.
    """
    engine, use_insight = _get_engine(wait=False)
    if engine is None:
        return None

    if use_insight:
        if not _infer_lock.acquire(timeout=wait_seconds):
            raise EngineBusy()
        try:
            faces = engine.get(img_np)
        finally:
            _infer_lock.release()
        if not faces:
            return None
        return _largest_face(faces).embedding.tolist()
    else:
        import cv2, tempfile
        from deepface import DeepFace
        tmp = tempfile.NamedTemporaryFile(suffix='.jpg', delete=False)
        cv2.imwrite(tmp.name, img_np)
        try:
            emb = DeepFace.represent(img_path=tmp.name, model_name='Facenet512',
                                     enforce_detection=True, detector_backend='opencv')
            return emb[0]['embedding']
        except Exception:
            return None
        finally:
            os.unlink(tmp.name)


def _cosine_similarity(a, b):
    a = np.array(a)
    b = np.array(b)
    dot = np.dot(a, b)
    norm = np.linalg.norm(a) * np.linalg.norm(b)
    return float(dot / (norm + 1e-10))


# ---------- Routes ----------

@face_bp.route('/register', methods=['POST'])
@jwt_required()
def register_face():
    """
    Register face embeddings for a worker.
    Expects: { worker_id, frames: [base64, ...] }  (5-10 frames)
    """
    data = request.get_json(silent=True) or {}
    worker_id = data.get('worker_id')
    frames = data.get('frames', [])

    if not worker_id or not frames:
        return jsonify({'error': 'worker_id and frames required'}), 400

    worker = Worker.query.get(worker_id)
    if not worker:
        return jsonify({'error': 'Worker not found'}), 404

    try:
        engine, _ = _get_engine(wait=False)
    except EngineLoading:
        return _busy_response('Face recognition is still starting up. Please try again in a minute.', loading=True)
    if engine is None:
        return jsonify({'error': 'Face recognition engine not available'}), 503

    print(f"[FACE] Registering face for worker {worker_id}...")
    embeddings = []
    for i, frame in enumerate(frames):
        try:
            img_np = _b64_to_np(frame)
            emb = _extract_embedding(img_np, wait_seconds=REGISTER_WAIT_SECONDS)
            if emb:
                embeddings.append(emb)
                print(f"[FACE] Frame {i+1} embedding extracted")
            else:
                print(f"[FACE] Frame {i+1} NO face detected")
        except EngineLoading:
            return _busy_response('Face recognition is still starting up. Please try again in a minute.', loading=True)
        except EngineBusy:
            return _busy_response('The scanner is busy with a check-in. Please try saving again.')
        except Exception as ex:
            print(f"[FACE] Frame {i+1} error: {ex}")

    if len(embeddings) < 1:
        print("[FACE] ERROR: No face embeddings collected")
        return jsonify({'error': 'No valid faces detected in provided frames'}), 422

    # Average the embeddings for robustness
    avg_embedding = np.mean(embeddings, axis=0).tolist()

    # The same face on two worker profiles makes scans jump between them: checked in as one,
    # then "checked in" again as the other instead of out.
    for other in Worker.query.filter(Worker.id != worker.id, Worker.is_active == True,
                                     Worker.face_embedding.isnot(None)).all():
        if _cosine_similarity(avg_embedding, other.get_embedding()) >= MATCH_THRESHOLD:
            return jsonify({'error': f'This face is already registered to {other.name} '
                                     f'({other.worker_code}). Delete that worker first if it is '
                                     'a duplicate.'}), 409

    worker.set_embedding(avg_embedding)
    print(f"[FACE] SUCCESS: Saved average embedding (length {len(avg_embedding)}) to worker {worker.worker_code}")

    # Save first good frame as photo if not set
    if not worker.photo_path and frames:
        try:
            img_np = _b64_to_np(frames[0])
            import cv2
            path = os.path.join(UPLOAD_DIR, f'{worker.worker_code}.jpg')
            cv2.imwrite(path, img_np)
            worker.photo_path = path
        except Exception:
            pass

    db.session.commit()
    return jsonify({
        'message': f'Face registered with {len(embeddings)} frames',
        'worker': worker.to_dict()
    }), 200


# A worker who stays in front of the camera, or turns back at the door, would otherwise be
# checked out seconds after checking in. Scans this soon after the worker's last check-in
# or check-out are answered but change nothing.
SCAN_COOLDOWN_MINUTES = float(os.environ.get('SCAN_COOLDOWN_MINUTES', '10'))
MATCH_THRESHOLD = float(os.environ.get('FACE_MATCH_THRESHOLD', '0.65'))


def _public_worker(worker):
    """What a scan result shows: enough to greet the worker, nothing private."""
    return {
        'id': worker.id,
        'name': worker.name,
        'worker_code': worker.worker_code,
        'plant_name': worker.plant.name if worker.plant else None,
    }


def _public_record(record):
    record.calculate_hours()
    return {
        'id': record.id,
        'date': record.date.isoformat() if record.date else None,
        'checkin_time': record.checkin_time.strftime('%H:%M') if record.checkin_time else None,
        'checkout_time': record.checkout_time.strftime('%H:%M') if record.checkout_time else None,
        'total_hours': record.total_hours,
        'live_status': record.live_status,
    }


def _save_snapshot(worker, img_np):
    try:
        import cv2
        ts = app_now().strftime('%Y%m%d_%H%M%S')
        path = os.path.join(SNAPSHOT_DIR, f'{worker.worker_code}_{ts}.jpg')
        if cv2.imwrite(path, img_np):
            return path
    except Exception:
        pass
    return None


@face_bp.route('/recognize', methods=['POST'])
@jwt_required()
def recognize():
    """
    Face-based attendance.
    Expects: { frame: base64, mode: 'auto' | 'checkin' | 'checkout' }

    'auto' (the default) is the plant's rule: a worker's first scan checks them in and the
    next one checks them out, at any time of day. 'checkin' and 'checkout' force a
    direction for the staff check-in page.
    """
    data = request.get_json(silent=True) or {}
    frame_b64 = data.get('frame')
    mode = data.get('mode') or 'auto'

    if not frame_b64 or not isinstance(frame_b64, str):
        return jsonify({'error': 'frame required'}), 400
    if mode not in ('auto', 'checkin', 'checkout'):
        return jsonify({'error': "mode must be 'auto', 'checkin' or 'checkout'"}), 400

    try:
        engine, _ = _get_engine(wait=False)
    except EngineLoading:
        return _busy_response('Face recognition is still starting up. Please try again in a minute.', loading=True)
    if engine is None:
        return jsonify({'error': 'Face recognition engine not available'}), 503

    # Extract embedding from incoming frame
    try:
        img_np = _b64_to_np(frame_b64)
        if img_np is None:
            return jsonify({'error': 'Could not read the camera image', 'match': False}), 422
        query_emb = _extract_embedding(img_np)
    except EngineLoading:
        return _busy_response('Face recognition is still starting up. Please try again in a minute.', loading=True)
    except EngineBusy:
        return _busy_response('The scanner is busy with another face. Please try again.')
    except Exception as ex:
        print(f"[FACE] Could not process frame: {ex}")
        return jsonify({'error': 'Could not read the camera image', 'match': False}), 422

    if query_emb is None:
        return jsonify({'error': 'No face detected in frame', 'match': False, 'no_face': True}), 422

    # Load all worker embeddings and find best match
    workers = Worker.query.filter(Worker.face_embedding.isnot(None), Worker.is_active == True).all()
    if not workers:
        return jsonify({'error': 'No registered faces in system', 'match': False}), 404

    best_score = -1
    best_worker = None
    matches = []
    for w in workers:
        emb = w.get_embedding()
        if emb:
            score = _cosine_similarity(query_emb, emb)
            if score >= MATCH_THRESHOLD:
                matches.append(w.worker_code)
            if score > best_score:
                best_score = score
                best_worker = w

    print(f"[FACE] Best match: {best_worker.worker_code if best_worker else 'None'} (Score: {best_score:.4f})")
    if len(matches) > 1:
        print(f"[FACE] WARNING: one face matches several workers, probably duplicates: {', '.join(matches)}")
    if best_score < MATCH_THRESHOLD:
        return jsonify({
            'match': False,
            'confidence': round(best_score, 4),
            'message': 'No matching face found'
        }), 200

    # Lock the worker row so two scans arriving together cannot both check the worker in.
    # End the current transaction first: MySQL would otherwise keep showing the attendance
    # rows as they were before we waited for the lock, and miss the other scan's check-in.
    worker_id = best_worker.id
    db.session.rollback()
    worker = Worker.query.filter_by(id=worker_id).with_for_update().first()
    if not worker:
        db.session.rollback()
        return jsonify({'match': False, 'message': 'No matching face found'}), 200
    now = app_now()
    open_record = current_open_session(worker.id, now, expire=(mode != 'checkout'))

    action = mode if mode != 'auto' else ('checkout' if open_record else 'checkin')
    base = {'match': True, 'confidence': round(best_score, 4), 'worker': _public_worker(worker)}

    if action == 'checkin' and open_record:
        db.session.rollback()
        return jsonify({**base, 'action': 'none', 'already_checked_in': True,
                        'record': _public_record(open_record)}), 200
    if action == 'checkout' and not open_record:
        db.session.rollback()
        return jsonify({**base, 'action': 'none', 'not_checked_in': True}), 200

    # Double-scan guard: the worker's most recent check-in or check-out.
    if open_record:
        last_action, last_at = 'checkin', open_record.checkin_at()
    else:
        last_closed = (AttendanceRecord.query
                       .filter(AttendanceRecord.worker_id == worker.id,
                               AttendanceRecord.checkout_time.isnot(None))
                       .order_by(AttendanceRecord.id.desc()).first())
        last_action, last_at = ('checkout', last_closed.checkout_at()) if last_closed else (None, None)

    if last_at is not None:
        elapsed = (now - last_at).total_seconds()
        if 0 <= elapsed < SCAN_COOLDOWN_MINUTES * 60:
            db.session.rollback()
            return jsonify({
                **base,
                'action': 'ignored',
                'ignored': True,
                'last_action': last_action,
                'last_time': last_at.strftime('%H:%M'),
                'wait_minutes': max(1, int(-(-(SCAN_COOLDOWN_MINUTES * 60 - elapsed) // 60))),
            }), 200

    snapshot_path = _save_snapshot(worker, img_np)

    if action == 'checkin':
        record = AttendanceRecord(
            worker_id=worker.id,
            date=now.date(),
            shift_type=None,
            checkin_time=now.time().replace(microsecond=0),
            checkin_photo=snapshot_path,
            live_status='IN',
            status='Present',
        )
        db.session.add(record)
    else:
        record = open_record
        record.checkout_time = now.time().replace(microsecond=0)
        record.checkout_date = now.date()
        record.checkout_photo = snapshot_path
        record.live_status = 'OUT'
        record.calculate_hours()

    db.session.commit()
    return jsonify({
        **base,
        'action': action,
        'mode': action,
        'record': _public_record(record),
        'day_total_hours': day_total_hours(worker.id, record.date),
    }), 200


@face_bp.route('/status', methods=['GET'])
def status():
    # Never wait on a load in progress: the check-in page calls this when it opens, and a
    # status call blocked on the model is one more parked thread.
    try:
        engine, use_insight = _get_engine(wait=False)
    except EngineLoading:
        return jsonify({'available': False, 'loading': True, 'engine': 'loading'}), 200
    return jsonify({
        'available': engine is not None,
        'loading': False,
        'busy': _infer_lock.locked(),
        'engine': 'insightface' if use_insight else ('deepface' if engine else 'none'),
    }), 200
