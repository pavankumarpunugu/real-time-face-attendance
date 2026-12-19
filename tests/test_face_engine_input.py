"""Input-boundary tests for face image decoding without loading TensorFlow/OpenCV."""
import base64
import importlib.util
import io
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

from PIL import Image


class FakeImageArray:
    shape = (480, 640, 3)


class FakeTrainingArray:
    def __init__(self, value):
        self.value = value
        self.shape = (100, 100) if isinstance(value, list) and len(value) == 100 else (1,)


class FakeRecognizer:
    def __init__(self):
        self.train_calls = 0

    def train(self, faces, labels):
        self.train_calls += 1


class FaceEngineImageInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.decode_calls = []
        fake_cv2 = types.ModuleType("cv2")
        fake_cv2.IMREAD_COLOR = 1

        def imdecode(buffer, flag):
            cls.decode_calls.append((buffer, flag))
            return FakeImageArray()

        fake_cv2.imdecode = imdecode
        fake_cv2.face = types.SimpleNamespace(
            LBPHFaceRecognizer_create=lambda: new_recognizer()
        )
        cls.recognizers = []

        def new_recognizer():
            recognizer = FakeRecognizer()
            cls.recognizers.append(recognizer)
            return recognizer

        fake_numpy = types.ModuleType("numpy")
        fake_numpy.uint8 = "uint8"
        fake_numpy.int32 = "int32"
        fake_numpy.frombuffer = lambda raw, dtype: raw
        fake_numpy.asarray = lambda value, dtype=None: FakeTrainingArray(value)

        fake_mtcnn = types.ModuleType("mtcnn")
        fake_mtcnn.MTCNN = type("MTCNN", (), {})

        source = pathlib.Path(__file__).resolve().parents[1] / "face_engine.py"
        spec = importlib.util.spec_from_file_location("_face_engine_input_test", source)
        cls.engine = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            "cv2": fake_cv2,
            "numpy": fake_numpy,
            "mtcnn": fake_mtcnn,
        }):
            spec.loader.exec_module(cls.engine)

    @staticmethod
    def data_url(width, height):
        output = io.BytesIO()
        Image.new("RGB", (width, height), "white").save(output, format="JPEG")
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return "data:image/jpeg;base64," + encoded

    def setUp(self):
        self.decode_calls.clear()
        self.recognizers.clear()
        self.engine._cached_model_fingerprint = None
        self.engine._cached_recognizer = None
        self.engine._cached_students_by_id = {}

    @staticmethod
    def enrolled_student(name="Test Student", sample_value=1):
        sample = [[sample_value for _ in range(100)] for _ in range(100)]
        import json
        return {
            "id": 7,
            "name": name,
            "roll_no": "TEST-007",
            "face_embeddings": json.dumps({
                "algorithm": "opencv-lbph-v1",
                "samples": [sample],
            }),
        }

    def test_invalidate_recognizer_cache_clears_module_fingerprint(self):
        self.engine._cached_model_fingerprint = "stale-fingerprint"
        self.engine._cached_recognizer = FakeRecognizer()
        self.engine._cached_students_by_id = {7: self.enrolled_student()}

        self.engine.invalidate_recognizer_cache()

        self.assertIsNone(self.engine._cached_model_fingerprint)
        self.assertIsNone(self.engine._cached_recognizer)
        self.assertEqual(self.engine._cached_students_by_id, {})

    def test_invalidation_forces_retraining_after_enrollment_change(self):
        original = self.enrolled_student()
        first, _ = self.engine._get_trained_recognizer([original])
        self.engine.invalidate_recognizer_cache()
        second, _ = self.engine._get_trained_recognizer([original])

        self.assertIsNot(first, second)
        self.assertEqual(len(self.recognizers), 2)

    def test_recognizer_is_reused_when_enrollment_data_is_unchanged(self):
        student = self.enrolled_student()
        first, first_map = self.engine._get_trained_recognizer([student])
        second, second_map = self.engine._get_trained_recognizer([student])
        self.assertIs(first, second)
        self.assertIs(first_map, second_map)
        self.assertEqual(len(self.recognizers), 1)
        self.assertEqual(self.recognizers[0].train_calls, 1)

    def test_recognizer_cache_invalidates_when_student_identity_changes(self):
        original = self.enrolled_student(name="Original Name")
        changed = self.enrolled_student(name="Changed Name")
        first, _ = self.engine._get_trained_recognizer([original])
        second, student_map = self.engine._get_trained_recognizer([changed])
        self.assertIsNot(first, second)
        self.assertEqual(len(self.recognizers), 2)
        self.assertEqual(student_map[7]["name"], "Changed Name")

    def test_recognizer_cache_invalidates_when_face_samples_change(self):
        original = self.enrolled_student(sample_value=1)
        changed = self.enrolled_student(sample_value=2)
        first, _ = self.engine._get_trained_recognizer([original])
        second, _ = self.engine._get_trained_recognizer([changed])
        self.assertIsNot(first, second)
        self.assertEqual(len(self.recognizers), 2)

    def test_rejects_oversized_dimensions_before_opencv_decode(self):
        frame = self.data_url(1281, 720)
        with self.assertRaisesRegex(ValueError, "dimensions must not exceed"):
            self.engine.decode_image(frame)
        self.assertEqual(self.decode_calls, [])

    def test_accepts_camera_sized_jpeg(self):
        frame = self.data_url(640, 480)
        result = self.engine.decode_image(frame)
        self.assertIsInstance(result, FakeImageArray)
        self.assertEqual(len(self.decode_calls), 1)

    def test_rejects_invalid_image_bytes(self):
        frame = "data:image/jpeg;base64," + base64.b64encode(b"not-an-image").decode("ascii")
        with self.assertRaisesRegex(ValueError, "camera image is invalid"):
            self.engine.decode_image(frame)
        self.assertEqual(self.decode_calls, [])

    def test_rejects_oversized_encoded_payload_before_decode(self):
        frame = "A" * 1_500_001
        with self.assertRaisesRegex(ValueError, "camera image is too large"):
            self.engine.decode_image(frame)
        self.assertEqual(self.decode_calls, [])


if __name__ == "__main__":
    unittest.main()
