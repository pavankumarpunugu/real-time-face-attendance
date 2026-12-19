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

        fake_numpy = types.ModuleType("numpy")
        fake_numpy.uint8 = "uint8"
        fake_numpy.frombuffer = lambda raw, dtype: raw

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
