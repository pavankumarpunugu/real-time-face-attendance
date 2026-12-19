"""Fast server-side face localization and identity matching.

OpenCV Haar cascade locates the face; OpenCV LBPH performs identity matching.
The detector and matcher are intentionally CPU/memory-light for small hosts.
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
# OpenCV's bundled Haar cascade avoids loading a TensorFlow-backed detector on the
# 512 MB Render instance. LBPH remains the identity matcher; the cascade is
# only the fast face-localization stage.
_detector = None
_detector_lock = threading.Lock()
_detector_inference_lock = threading.Lock()
_model_lock = threading.RLock()
_cached_model_fingerprint = None
_cached_recognizer = None
_cached_students_by_id = {}


def invalidate_recognizer_cache():
    """Force the next recognition request to rebuild after enrollment changes."""
    global _cached_model_fingerprint, _cached_recognizer, _cached_students_by_id
    with _model_lock:
        _cached_model_fingerprint = None
        _cached_recognizer = None
        _cached_students_by_id = {}


def recognizer_is_ready():
    with _model_lock:
        return _cached_recognizer is not None


def _get_detector():
    global _detector
    if _detector is None:
        with _detector_lock:
            if _detector is None:
                cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
                _detector = cv2.CascadeClassifier(cascade_path)
                if _detector.empty():
                    raise RuntimeError("OpenCV face detector could not be loaded.")
    return _detector


def _get_trained_recognizer(students):
    global _cached_model_fingerprint
    global _cached_recognizer
    global _cached_students_by_id

    with _model_lock:
        # Normal attendance requests pass None and reuse the process-local
        # model without loading/hashing all students' large face JSON payloads.
        if students is None:
            if _cached_recognizer is None:
                raise ValueError("The face model needs to be initialized. Retry shortly.")
            return _cached_recognizer, _cached_students_by_id

        # Compute a fingerprint only when a caller explicitly supplies the
        # enrollment list (initial build or refresh), never on each frame.
        digest = hashlib.sha256()
        for student in students:
            for value in (
                student["id"], student.get("name", ""),
                student.get("roll_no", ""), student["face_embeddings"]
            ):
                digest.update(str(value).encode("utf-8"))
                digest.update(b"\\0")
        fingerprint = digest.hexdigest()

        if _cached_recognizer is not None and fingerprint == _cached_model_fingerprint:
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
    if image is None or not isinstance(image, np.ndarray) or image.size == 0:
        raise ValueError("The camera image is empty.")

    # Detect on a smaller grayscale frame: this is much cheaper than running
    # a neural-network detector on every enrollment/attendance request.
    height, width = image.shape[:2]
    scale = min(1.0, 480.0 / max(width, height))
    if scale < 1.0:
        detection_image = cv2.resize(
            image, (max(1, int(width * scale)), max(1, int(height * scale))),
            interpolation=cv2.INTER_AREA
        )
    else:
        detection_image = image

    gray = cv2.cvtColor(detection_image, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)
    with _detector_inference_lock:
        detections = _get_detector().detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5,
            flags=cv2.CASCADE_SCALE_IMAGE, minSize=(48, 48)
        )

    if len(detections) == 0:
        raise ValueError("No face detected. Face the camera and improve the lighting.")

    # Use the largest detected face, then map its box back to original pixels.
    x, y, box_width, box_height = max(
        detections, key=lambda box: int(box[2]) * int(box[3])
    )
    if scale < 1.0:
        x, y = int(x / scale), int(y / scale)
        box_width, box_height = int(box_width / scale), int(box_height / scale)

    # Include a modest forehead/chin margin for more stable LBPH features.
    pad_x = int(box_width * 0.16)
    pad_top = int(box_height * 0.20)
    pad_bottom = int(box_height * 0.12)
    left = max(0, x - pad_x)
    top = max(0, y - pad_top)
    right = min(width, x + box_width + pad_x)
    bottom = min(height, y + box_height + pad_bottom)
    crop = image[top:bottom, left:right]
    if crop.size == 0:
        raise ValueError("Could not extract the detected face. Please try again.")

    face_gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    face_gray = cv2.resize(face_gray, (100, 100), interpolation=cv2.INTER_AREA)
    return cv2.equalizeHist(face_gray)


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


def recognize_face(image_data_url, students=None, threshold=75.0):
    """Return the best matching student or None, plus the LBPH distance."""
    recognizer, student_by_id = _get_trained_recognizer(students)
    probe = extract_face(decode_image(image_data_url))
    # Serialize predict calls for safe use if a worker handles concurrent requests.
    with _model_lock:
        label, distance = recognizer.predict(probe)
    if label not in student_by_id or float(distance) > threshold:
        return None, float(distance)
    return student_by_id[label], float(distance)
