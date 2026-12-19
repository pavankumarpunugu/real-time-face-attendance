"""Regression tests for the face-recognition model cache."""
import unittest
from unittest.mock import patch

import face_engine


class FaceRecognizerCacheTests(unittest.TestCase):
    def test_invalidate_clears_fingerprint_and_cached_model(self):
        sentinel_model = object()
        sentinel_student = {"id": 17}
        with face_engine._model_lock:
            face_engine._cached_model_fingerprint = "stale-fingerprint"
            face_engine._cached_recognizer = sentinel_model
            face_engine._cached_students_by_id = {17: sentinel_student}

        face_engine.invalidate_recognizer_cache()

        with face_engine._model_lock:
            self.assertIsNone(face_engine._cached_model_fingerprint)
            self.assertIsNone(face_engine._cached_recognizer)
            self.assertEqual(face_engine._cached_students_by_id, {})

    def test_invalidation_forces_next_explicit_student_load_to_retrain(self):
        # The previous bug left the module-level fingerprint untouched, so a
        # subsequent load could incorrectly reuse a model trained before a
        # student was enrolled or their samples were updated.
        sentinel_model = object()
        with face_engine._model_lock:
            face_engine._cached_model_fingerprint = "old-fingerprint"
            face_engine._cached_recognizer = sentinel_model
            face_engine._cached_students_by_id = {1: {"id": 1}}

        face_engine.invalidate_recognizer_cache()

        self.assertFalse(face_engine.recognizer_is_ready())
        with face_engine._model_lock:
            self.assertIsNone(face_engine._cached_model_fingerprint)


if __name__ == "__main__":
    unittest.main()
