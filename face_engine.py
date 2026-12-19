"""Server-side face detection and recognition for the attendance application.

MTCNN detects faces. OpenCV LBPH performs identity matching; MTCNN itself is
not a face-recognition/identity model.
"""
import base64
import binascii
import hashlib
import json
import threading
from io import BytesIO

from PIL import Image, UnidentifiedImageError
import cv2
import numpy as np
from mtcnn import MTCNN

# Process-local caches: each Gunicorn worker maintains one detector and one
# trained LBPH model. A content fingerprint invalidates the model whenever
# enrolled face data changes in the database.
_detector = None
_detector_lock = threading.Lock()
_detector_inference_lock = threading.Lock()
_model_lock = threading.RLock()
_cached_model_fingerprint = None
_cached_recognizer = None
_cached_students_by_id = {}


def _get_detector():
    global _detector
    if _detector is None:
        with _detector_lock:
            if _detector is None:
                _detector = MTCNN()
    return _detector


def _get_trained_recognizer(students):
    global _cached_model_fingerprint
    global _cached_recognizer
    global _cached_students_by_id

    # Hash the stored enrollment payloads without parsing/rebuilding LBPH
    # samples on every camera frame.
    digest = hashlib.sha256()
    for student in students:
        # Include identity fields because the cached result map also carries
        # the display name and roll number returned to administrators.
        for value in (
            student["id"],
            student.get("name", ""),
            student.get("roll_no", ""),
            student["face_embeddings"],
        ):
            digest.update(str(value).encode("utf-8"))
            digest.update(b"\\0")
    fingerprint = digest.hexdigest()

    with _model_lock:
        if (
            _cached_recognizer is not None
            and fingerprint == _cached_model_fingerprint
        ):
            return _cached_recognizer, _cached_students_by_id

        training_faces, labels = [], []
        student_by_id = {}
        for student in students:
            try:
                stored = json.loads(student["face_embeddings"])
                if stored.get("algorithm") != "opencv-lbph-v1":
                    continue
                for sample in stored.get("samples", []):
                    array = np.asarray(sample, dtype=np.uint8)
                    if array.shape == (100, 100):
                        training_faces.append(array)
                        labels.append(int(student["id"]))
                        student_by_id[int(student["id"])] = student
            except (ValueError, TypeError, AttributeError):
                continue

        if not training_faces:
            _cached_model_fingerprint = fingerprint
            _cached_recognizer = None
            _cached_students_by_id = {}
            raise ValueError(
                "No students are enrolled with the new Python face-recognition system. "
                "Re-register their face samples."
            )

        if not hasattr(cv2, "face") or not hasattr(cv2.face, "LBPHFaceRecognizer_create"):
            raise RuntimeError(
                "OpenCV contrib face-recognition module is unavailable. "
                "Check the opencv-contrib-python-headless installation."
            )

        recognizer = cv2.face.LBPHFaceRecognizer_create()
        recognizer.train(training_faces, np.asarray(labels, dtype=np.int32))

        _cached_model_fingerprint = fingerprint
        _cached_recognizer = recognizer
        _cached_students_by_id = student_by_id
        return recognizer, student_by_id


def decode_image(data_url):
    if not isinstance(data_url, str) or not data_url:
        raise ValueError("An image frame is required.")

    encoded = data_url.split(",", 1)[1] if "," in data_url else data_url
    # Reject oversized frames before decoding or allocating image buffers.
    if len(encoded) > 1_500_000:
        raise ValueError("The camera image is too large. Please retry with a smaller frame.")

    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("The submitted camera image is invalid.") from exc

    if len(raw) > 1_000_000:
        raise ValueError("The camera image is too large. Please retry with a smaller frame.")

    # Inspect image headers before OpenCV allocates the decoded pixel buffer.
    # This prevents small, highly-compressed images with huge dimensions
    # from causing disproportionate memory use during decode.
    try:
        with Image.open(BytesIO(raw)) as image_header:
            image_format = image_header.format
            width, height = image_header.size
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError("The submitted camera image is invalid.") from exc

    if image_format not in ("JPEG", "PNG"):
        raise ValueError("Only JPEG or PNG camera images are supported.")
    if width > 1280 or height > 720:
        raise ValueError("Camera image dimensions must not exceed 1280 x 720.")

    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("The submitted camera image could not be decoded.")
    return image

def extract_face(image):
    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    # Keras/TensorFlow-backed MTCNN inference is shared within a worker;
    # serialize access to avoid concurrent calls into the same model instance.
    with _detector_inference_lock:
        detections = _get_detector().detect_faces(rgb)
    if not detections:
        raise ValueError("No face detected. Move into the camera frame and try again.")
    detections.sort(key=lambda item: item.get("confidence", 0), reverse=True)
    face = detections[0]
    if face.get("confidence", 0) < 0.90:
        raise ValueError("Face detection confidence is low. Improve lighting and try again.")
    x, y, width, height = [int(v) for v in face["box"]]
    x, y = max(0, x), max(0, y)
    crop = image[y:y + height, x:x + width]
    if crop.size == 0:
        raise ValueError("Could not extract the detected face. Please try again.")
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, (100, 100), interpolation=cv2.INTER_AREA)
    return cv2.equalizeHist(gray)


def prepare_face_samples(image_data_urls, minimum=3):
    if not isinstance(image_data_urls, list) or len(image_data_urls) < minimum:
        raise ValueError(f"Capture at least {minimum} face samples.")
    if len(image_data_urls) > 8:
        raise ValueError("Capture no more than 8 face samples.")
    samples = []
    for frame in image_data_urls:
        face = extract_face(decode_image(frame))
        samples.append(face.tolist())
    return {"algorithm": "opencv-lbph-v1", "samples": samples}


def recognize_face(image_data_url, students, threshold=75.0):
    """Return the best matching student or None, plus the LBPH distance."""
    recognizer, student_by_id = _get_trained_recognizer(students)
    probe = extract_face(decode_image(image_data_url))
    # Serialize predict calls for safe use if a worker handles concurrent requests.
    with _model_lock:
        label, distance = recognizer.predict(probe)
    if label not in student_by_id or float(distance) > threshold:
        return None, float(distance)
    return student_by_id[label], float(distance)
