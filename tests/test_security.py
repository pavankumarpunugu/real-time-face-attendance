"""Security regression tests for the Flask attendance application.

The face engine is stubbed so these tests do not need TensorFlow/OpenCV models.
"""
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

# Configure an isolated SQLite database before importing the application.
_db_handle, _db_path = tempfile.mkstemp(prefix="attendance-tests-", suffix=".db")
os.close(_db_handle)
os.environ["DATABASE_URL"] = "sqlite:///" + _db_path
os.environ["SECRET_KEY"] = "test-only-secret-key"
os.environ["ADMIN_USER"] = "test-admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-password-123"

# The routes under test do not run face detection. Stub the heavy ML module
# to keep the CI test job small and deterministic.
face_engine_stub = types.ModuleType("face_engine")
face_engine_stub.prepare_face_samples = lambda *args, **kwargs: {}
face_engine_stub.recognize_face = lambda *args, **kwargs: (None, 0.0)
face_engine_stub.invalidate_recognizer_cache = lambda *args, **kwargs: None
face_engine_stub.recognizer_is_ready = lambda *args, **kwargs: True
sys.modules["face_engine"] = face_engine_stub

import app as attendance_app  # noqa: E402


class SecurityRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        attendance_app.app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=False,
        )
        cls.client = attendance_app.app.test_client()
        admin = attendance_app.q(
            "SELECT id FROM users WHERE role='admin'",
            fetch=True,
            one=True,
        )
        cls.admin_id = admin["id"]

    def setUp(self):
        self.client = attendance_app.app.test_client()
        self.roll_no = "TEST-" + os.urandom(5).hex()
        attendance_app.q(
            """
            INSERT INTO students(
                roll_no, name, email, department, face_embeddings
            ) VALUES (
                :roll, 'Test Student', 'student@example.test',
                'Testing', '{}'
            )
            """,
            {"roll": self.roll_no},
        )
        student = attendance_app.q(
            "SELECT id FROM students WHERE roll_no=:roll",
            {"roll": self.roll_no},
            fetch=True,
            one=True,
        )
        self.student_id = student["id"]
        attendance_app.q(
            """
            INSERT INTO users(username, password_hash, role, student_id)
            VALUES (:username, :password, 'student', :student_id)
            """,
            {
                "username": self.roll_no,
                "password": "test-hash",
                "student_id": self.student_id,
            },
        )
        user = attendance_app.q(
            "SELECT id FROM users WHERE username=:username",
            {"username": self.roll_no},
            fetch=True,
            one=True,
        )
        self.user_id = user["id"]

    def login_as_student(self):
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id

    def test_logout_rejects_get(self):
        response = self.client.get("/logout")
        self.assertEqual(response.status_code, 405)

    def test_logout_rejects_missing_csrf_token(self):
        self.login_as_student()
        response = self.client.post("/logout")
        self.assertEqual(response.status_code, 400)

    def test_logout_rejects_invalid_csrf_token(self):
        self.login_as_student()
        with self.client.session_transaction() as session:
            session["csrf_token"] = "expected-token"
        response = self.client.post(
            "/logout",
            data={"csrf_token": "attacker-token"},
        )
        self.assertEqual(response.status_code, 400)

    def test_logout_accepts_valid_csrf_token_and_clears_session(self):
        self.login_as_student()
        with self.client.session_transaction() as session:
            session["csrf_token"] = "valid-test-token"
        response = self.client.post(
            "/logout",
            data={"csrf_token": "valid-test-token"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        with self.client.session_transaction() as session:
            self.assertNotIn("user_id", session)

    def test_recognition_data_requires_admin(self):
        response = self.client.get("/api/recognition-data")
        self.assertEqual(response.status_code, 302)

        self.login_as_student()
        response = self.client.get("/api/recognition-data")
        self.assertEqual(response.status_code, 302)

    def test_admin_can_access_recognition_data(self):
        with self.client.session_transaction() as session:
            session["user_id"] = self.admin_id
        response = self.client.get("/api/recognition-data")
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.get_json(), list)

    def test_student_recognition_does_not_disclose_another_student(self):
        self.login_as_student()
        token = self.create_live_qr_fixture()
        fixed_now = attendance_app.datetime(2026, 12, 19, 10, 5, tzinfo=attendance_app.IST)
        other_student = {
            "id": self.student_id + 1000,
            "name": "Other Student",
            "roll_no": "OTHER-ROLL",
        }
        with patch.object(attendance_app, "india_now", return_value=fixed_now), \
             patch.object(attendance_app, "today_string", return_value="2026-12-19"), \
             patch.object(
                 attendance_app,
                 "recognize_face",
                 return_value=(other_student, 12.5),
             ):
            response = self.client.post(
                "/api/face/recognize",
                json={"frame": "test-frame", "qr_token": token},
            )

        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        self.assertFalse(payload["matched"])
        self.assertNotIn("student_id", payload)
        self.assertNotIn("name", payload)
        self.assertNotIn("roll_no", payload)


    def test_face_recognition_error_does_not_expose_internal_details(self):
        self.login_as_student()
        token = self.create_live_qr_fixture()
        fixed_now = attendance_app.datetime(2026, 12, 19, 10, 5, tzinfo=attendance_app.IST)
        with patch.object(attendance_app, "india_now", return_value=fixed_now), \
             patch.object(attendance_app, "today_string", return_value="2026-12-19"), \
             patch.object(
                 attendance_app,
                 "recognize_face",
                 side_effect=RuntimeError("database password leaked"),
             ):
            response = self.client.post(
                "/api/face/recognize",
                json={"frame": "test-frame", "qr_token": token},
            )

        self.assertEqual(response.status_code, 500, response.get_json())
        payload = response.get_json()
        self.assertEqual(
            payload["error"],
            "Face recognition failed. Please try again."
        )
        self.assertNotIn("database password leaked", response.get_data(as_text=True))

    def test_student_delete_error_does_not_expose_database_details(self):
        self.login_as_admin()
        original_begin = attendance_app.engine.begin
        begin_calls = {"count": 0}

        def fail_on_delete_transaction(*args, **kwargs):
            begin_calls["count"] += 1
            if begin_calls["count"] == 3:
                raise RuntimeError("database connection secret")
            return original_begin(*args, **kwargs)

        with patch.object(
            attendance_app.engine,
            "begin",
            side_effect=fail_on_delete_transaction,
        ):
            response = self.client.delete(
                f"/api/students/{self.student_id}"
            )

        self.assertEqual(response.status_code, 500)
        payload = response.get_json()
        self.assertEqual(
            payload["error"],
            "Student deletion failed. No records were removed."
        )
        self.assertNotIn(
            "database connection secret",
            response.get_data(as_text=True),
        )

    def test_admin_student_edit_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.put(
            f"/api/students/{self.student_id}",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_admin_student_edit_rolls_back_when_update_transaction_fails(self):
        self.login_as_admin()
        original_begin = attendance_app.engine.begin
        begin_calls = {"count": 0}

        def fail_on_edit_transaction(*args, **kwargs):
            begin_calls["count"] += 1
            if begin_calls["count"] == 2:
                raise RuntimeError("simulated database write failure")
            return original_begin(*args, **kwargs)

        with patch.object(
            attendance_app.engine,
            "begin",
            side_effect=fail_on_edit_transaction,
        ):
            response = self.client.put(
                f"/api/students/{self.student_id}",
                json={
                    "name": "Should Not Persist",
                    "email": "changed@example.test",
                    "department": "Changed",
                    "password": "valid-password-123",
                },
            )

        self.assertEqual(response.status_code, 500)
        student = attendance_app.q(
            "SELECT name, email, department FROM students WHERE id=:id",
            {"id": self.student_id},
            fetch=True,
            one=True,
        )
        self.assertEqual(student["name"], "Test Student")
        self.assertEqual(student["email"], "student@example.test")
        self.assertEqual(student["department"], "Testing")

    def test_attendance_window_opens_at_scheduled_start(self):
        class_info = {
            "class_date": "2026-12-19",
            "start_time": "10:00",
        }
        now = attendance_app.datetime(2026, 12, 19, 10, 0)
        self.assertIsNone(
            attendance_app.attendance_window_error(class_info, now)
        )

    def test_attendance_window_remains_open_before_ten_minute_deadline(self):
        class_info = {
            "class_date": "2026-12-19",
            "start_time": "10:00",
        }
        now = attendance_app.datetime(2026, 12, 19, 10, 9, 59)
        self.assertIsNone(
            attendance_app.attendance_window_error(class_info, now)
        )

    def test_attendance_window_closes_exactly_after_ten_minutes(self):
        class_info = {
            "class_date": "2026-12-19",
            "start_time": "10:00",
        }
        now = attendance_app.datetime(2026, 12, 19, 10, 10)
        error = attendance_app.attendance_window_error(class_info, now)
        self.assertIn("10-minute attendance window closed", error)
        self.assertIn("10:10 AM", error)

    def test_attendance_window_rejects_before_class_start(self):
        class_info = {
            "class_date": "2026-12-19",
            "start_time": "10:00",
        }
        now = attendance_app.datetime(2026, 12, 19, 9, 59, 59)
        error = attendance_app.attendance_window_error(class_info, now)
        self.assertIn("Attendance opens at 10:00 AM", error)

    def test_mark_attendance_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/mark-attendance",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_mark_attendance_rejects_non_integer_ids(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/mark-attendance",
            json={"student_id": "not-an-id", "class_id": 1},
        )
        self.assertEqual(response.status_code, 400)

    def test_mark_attendance_rejects_non_positive_ids(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/mark-attendance",
            json={"student_id": 0, "class_id": -1},
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_generation_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/qr/generate",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_generation_rejects_invalid_subject_id(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/qr/generate",
            json={"subject_id": "not-an-id"},
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_generation_rejects_non_positive_subject_id(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/qr/generate",
            json={"subject_id": 0},
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_attendance_rejects_malformed_json(self):
        self.login_as_student()
        response = self.client.post(
            "/api/qr/mark-attendance",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_attendance_rejects_non_string_token(self):
        self.login_as_student()
        response = self.client.post(
            "/api/qr/mark-attendance",
            json={"token": 12345},
        )
        self.assertEqual(response.status_code, 400)

    def test_qr_attendance_rejects_missing_token(self):
        self.login_as_student()
        response = self.client.post(
            "/api/qr/mark-attendance",
            json={},
        )
        self.assertEqual(response.status_code, 400)

    def create_live_qr_fixture(self):
        code = "QR-" + os.urandom(4).hex()
        attendance_app.q(
            "INSERT INTO subjects(code, name) VALUES (:code, 'QR Security Test')",
            {"code": code},
        )
        subject = attendance_app.q(
            "SELECT id FROM subjects WHERE code=:code",
            {"code": code},
            fetch=True,
            one=True,
        )
        attendance_app.q(
            """
            INSERT INTO classes(subject_id, class_date, start_time, duration_minutes)
            VALUES (:sid, '2026-12-19', '10:00', 60)
            """,
            {"sid": subject["id"]},
        )
        class_row = attendance_app.q(
            "SELECT id FROM classes WHERE subject_id=:sid",
            {"sid": subject["id"]},
            fetch=True,
            one=True,
        )
        token = "live-" + os.urandom(12).hex()
        attendance_app.q(
            """
            INSERT INTO qr_tokens(class_id, subject_id, token, expires_at)
            VALUES (:cid, :sid, :token, '2026-12-19T10:10:00')
            """,
            {"cid": class_row["id"], "sid": subject["id"], "token": token},
        )
        return token

    def test_qr_attendance_cannot_bypass_face_verification(self):
        self.login_as_student()
        token = self.create_live_qr_fixture()
        with patch.object(
            attendance_app,
            "india_now",
            return_value=attendance_app.datetime(2026, 12, 19, 10, 5, tzinfo=attendance_app.IST),
        ), patch.object(attendance_app, "today_string", return_value="2026-12-19"):
            response = self.client.post("/api/qr/mark-attendance", json={"token": token})
        self.assertEqual(response.status_code, 403)
        self.assertIn("Face verification is required", response.get_json()["error"])
        self.assertEqual(
            attendance_app.q(
                "SELECT COUNT(*) AS count FROM attendance",
                fetch=True,
                one=True,
            )["count"],
            0,
        )

    def test_successful_face_verification_is_bound_to_qr_and_consumed_once(self):
        self.login_as_student()
        token = self.create_live_qr_fixture()
        own_student = {
            "id": self.student_id,
            "name": "Test Student",
            "roll_no": self.roll_no,
        }
        fixed_now = attendance_app.datetime(
            2026, 12, 19, 10, 5, tzinfo=attendance_app.IST
        )
        with patch.object(attendance_app, "india_now", return_value=fixed_now), \
             patch.object(attendance_app, "today_string", return_value="2026-12-19"), \
             patch.object(attendance_app, "recognize_face", return_value=(own_student, 22.0)):
            face_response = self.client.post(
                "/api/face/recognize",
                json={"frame": "test-frame", "qr_token": token},
            )
            self.assertEqual(face_response.status_code, 200)
            self.assertTrue(face_response.get_json()["matched"])
            attendance_response = self.client.post(
                "/api/qr/mark-attendance",
                json={"token": token},
            )
            self.assertEqual(attendance_response.status_code, 200)
            self.assertTrue(attendance_response.get_json()["ok"])
            replay_response = self.client.post(
                "/api/qr/mark-attendance",
                json={"token": token},
            )
            self.assertEqual(replay_response.status_code, 403)

    def test_face_verification_for_another_qr_cannot_authorize_attendance(self):
        self.login_as_student()
        scanned_token = self.create_live_qr_fixture()
        other_token = self.create_live_qr_fixture()
        own_student = {
            "id": self.student_id,
            "name": "Test Student",
            "roll_no": self.roll_no,
        }
        fixed_now = attendance_app.datetime(
            2026, 12, 19, 10, 5, tzinfo=attendance_app.IST
        )
        with patch.object(attendance_app, "india_now", return_value=fixed_now), \
             patch.object(attendance_app, "today_string", return_value="2026-12-19"), \
             patch.object(attendance_app, "recognize_face", return_value=(own_student, 22.0)):
            face_response = self.client.post(
                "/api/face/recognize",
                json={"frame": "test-frame", "qr_token": scanned_token},
            )
            self.assertEqual(face_response.status_code, 200)
            mismatch = self.client.post(
                "/api/qr/mark-attendance",
                json={"token": other_token},
            )
        self.assertEqual(mismatch.status_code, 403)

    def test_attendance_override_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/attendance/override",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_attendance_override_rejects_invalid_ids(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/attendance/override",
            json={"student_id": "bad", "class_id": 1, "status": "Present"},
        )
        self.assertEqual(response.status_code, 400)

    def test_attendance_override_rejects_invalid_status(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/attendance/override",
            json={"student_id": self.student_id, "class_id": 1, "status": "Excused"},
        )
        self.assertEqual(response.status_code, 400)

    def test_attendance_cleanup_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/attendance/cleanup",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_subject_creation_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/subjects",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_subject_edit_rejects_non_object_json(self):
        self.login_as_admin()
        response = self.client.put(
            "/subjects/1",
            json=["not", "an", "object"],
        )
        self.assertEqual(response.status_code, 400)

    def test_class_creation_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/classes",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_class_schedule_edit_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.put(
            "/api/class-schedules/1",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_holiday_creation_rejects_malformed_json(self):
        self.login_as_admin()
        response = self.client.post(
            "/api/holidays",
            data="{invalid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_class_deletion_removes_attendance_and_qr_tokens(self):
        self.login_as_admin()
        attendance_app.q(
            "INSERT INTO subjects(code, name) VALUES (:code, :name)",
            {"code": "DEL-" + os.urandom(3).hex(), "name": "Delete Test"},
        )
        subject = attendance_app.q(
            "SELECT id FROM subjects WHERE name='Delete Test' ORDER BY id DESC",
            fetch=True,
            one=True,
        )
        attendance_app.q(
            """
            INSERT INTO classes(subject_id, class_date, start_time, duration_minutes)
            VALUES (:sid, '2026-12-18', '09:00', 60)
            """,
            {"sid": subject["id"]},
        )
        class_row = attendance_app.q(
            "SELECT id FROM classes WHERE subject_id=:sid",
            {"sid": subject["id"]},
            fetch=True,
            one=True,
        )
        attendance_app.q(
            "INSERT INTO attendance(student_id, class_id, status) VALUES (:sid, :cid, 'Present')",
            {"sid": self.student_id, "cid": class_row["id"]},
        )
        attendance_app.q(
            """
            INSERT INTO qr_tokens(class_id, subject_id, token, expires_at)
            VALUES (:cid, :sid, :token, '2026-12-18T10:00:00')
            """,
            {"cid": class_row["id"], "sid": subject["id"], "token": "test-" + os.urandom(4).hex()},
        )

        response = self.client.delete(f"/classes/{class_row['id']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            attendance_app.q(
                "SELECT COUNT(*) AS count FROM attendance WHERE class_id=:cid",
                {"cid": class_row["id"]},
                fetch=True,
                one=True,
            )["count"],
            0,
        )
        self.assertEqual(
            attendance_app.q(
                "SELECT COUNT(*) AS count FROM qr_tokens WHERE class_id=:cid",
                {"cid": class_row["id"]},
                fetch=True,
                one=True,
            )["count"],
            0,
        )

    def test_subject_deletion_removes_schedules_classes_and_qr_tokens(self):
        self.login_as_admin()
        code = "SUB-" + os.urandom(3).hex()
        attendance_app.q(
            "INSERT INTO subjects(code, name) VALUES (:code, 'Delete Subject')",
            {"code": code},
        )
        subject = attendance_app.q(
            "SELECT id FROM subjects WHERE code=:code",
            {"code": code},
            fetch=True,
            one=True,
        )
        attendance_app.q(
            "INSERT INTO class_schedules(subject_id, start_time, duration_minutes) VALUES (:sid, '10:00', 60)",
            {"sid": subject["id"]},
        )
        attendance_app.q(
            """
            INSERT INTO classes(subject_id, class_date, start_time, duration_minutes)
            VALUES (:sid, '2026-12-18', '10:00', 60)
            """,
            {"sid": subject["id"]},
        )
        class_row = attendance_app.q(
            "SELECT id FROM classes WHERE subject_id=:sid",
            {"sid": subject["id"]},
            fetch=True,
            one=True,
        )
        attendance_app.q(
            """
            INSERT INTO qr_tokens(class_id, subject_id, token, expires_at)
            VALUES (:cid, :sid, :token, '2026-12-18T11:00:00')
            """,
            {"cid": class_row["id"], "sid": subject["id"], "token": "test-" + os.urandom(4).hex()},
        )

        response = self.client.delete(f"/subjects/{subject['id']}")
        self.assertEqual(response.status_code, 200)
        for table, column, value in [
            ("subjects", "id", subject["id"]),
            ("classes", "subject_id", subject["id"]),
            ("class_schedules", "subject_id", subject["id"]),
            ("qr_tokens", "subject_id", subject["id"]),
        ]:
            count = attendance_app.q(
                f"SELECT COUNT(*) AS count FROM {table} WHERE {column}=:value",
                {"value": value},
                fetch=True,
                one=True,
            )["count"]
            self.assertEqual(count, 0, f"Expected no related rows in {table}")

    def test_holiday_deletion_returns_not_found_for_unknown_id(self):
        self.login_as_admin()
        response = self.client.delete("/api/holidays/999999")
        self.assertEqual(response.status_code, 404)

    def test_class_deletion_returns_not_found_for_unknown_id(self):
        self.login_as_admin()
        response = self.client.delete("/classes/999999")
        self.assertEqual(response.status_code, 404)

    def test_subject_deletion_returns_not_found_for_unknown_id(self):
        self.login_as_admin()
        response = self.client.delete("/subjects/999999")
        self.assertEqual(response.status_code, 404)

    def login_as_admin(self):
        with self.client.session_transaction() as session:
            session["user_id"] = self.admin_id

    def test_admin_student_edit_rejects_short_password(self):
        self.login_as_admin()
        response = self.client.put(
            f"/api/students/{self.student_id}",
            json={"name": "Test Student", "password": "short"},
        )
        self.assertEqual(response.status_code, 400)

    def test_admin_student_edit_accepts_valid_password(self):
        self.login_as_admin()
        response = self.client.put(
            f"/api/students/{self.student_id}",
            json={"name": "Test Student", "password": "valid-password-123"},
        )
        self.assertEqual(response.status_code, 200)
        user = attendance_app.q(
            "SELECT password_hash FROM users WHERE id=:id",
            {"id": self.user_id},
            fetch=True,
            one=True,
        )
        self.assertTrue(
            attendance_app.check_password_hash(
                user["password_hash"], "valid-password-123"
            )
        )

    def test_student_registration_rejects_missing_password(self):
        self.login_as_admin()
        with patch.object(attendance_app, "prepare_face_samples") as prepare:
            response = self.client.post(
                "/api/students",
                json={"roll_no": "NEW-" + os.urandom(4).hex(), "name": "New Student"},
            )
        self.assertEqual(response.status_code, 400)
        prepare.assert_not_called()

    def test_student_registration_rejects_short_password(self):
        self.login_as_admin()
        with patch.object(attendance_app, "prepare_face_samples") as prepare:
            response = self.client.post(
                "/api/students",
                json={
                    "roll_no": "NEW-" + os.urandom(4).hex(),
                    "name": "New Student",
                    "password": "short",
                },
            )
        self.assertEqual(response.status_code, 400)
        prepare.assert_not_called()

    def test_student_registration_rolls_back_profile_if_login_insert_fails(self):
        self.login_as_admin()
        new_roll = "ROLLBACK-" + os.urandom(4).hex()
        # Reserve the username first, forcing the second insert in the
        # registration transaction to fail after the student insert.
        attendance_app.q(
            """
            INSERT INTO users(username, password_hash, role, student_id)
            VALUES (:username, 'reserved-hash', 'student', :student_id)
            """,
            {"username": new_roll, "student_id": self.student_id},
        )
        response = self.client.post(
            "/api/students",
            json={
                "roll_no": new_roll,
                "name": "Rollback Student",
                "password": "valid-password-123",
                "face_frames": ["sample-1", "sample-2", "sample-3"],
            },
        )
        self.assertEqual(response.status_code, 409)
        student = attendance_app.q(
            "SELECT id FROM students WHERE roll_no=:roll",
            {"roll": new_roll},
            fetch=True,
            one=True,
        )
        self.assertIsNone(student)


    def test_face_recognition_rejects_malformed_json(self):
        self.login_as_student()
        response = self.client.post(
            "/api/face/recognize",
            data="{not-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"],
            "A valid camera frame is required.",
        )

    def test_face_recognition_rejects_non_object_payload(self):
        self.login_as_student()
        response = self.client.post(
            "/api/face/recognize",
            json=["not", "an", "object"],
        )
        self.assertEqual(response.status_code, 400)

    def test_face_recognition_rejects_missing_frame(self):
        self.login_as_student()
        response = self.client.post(
            "/api/face/recognize",
            json={},
        )
        self.assertEqual(response.status_code, 400)

    def test_face_recognition_rejects_oversized_request(self):
        self.login_as_student()
        response = self.client.post(
            "/api/face/recognize",
            data=b"x" * (2 * 1024 * 1024 + 1),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 413)
        payload = response.get_json()
        self.assertFalse(payload["ok"])
        self.assertIn("too large", payload["error"].lower())

    def test_student_registration_rejects_more_than_eight_face_samples(self):
        self.login_as_admin()
        with patch.object(attendance_app, "prepare_face_samples") as prepare:
            response = self.client.post(
                "/api/students",
                json={
                    "roll_no": "TOO-MANY-" + os.urandom(4).hex(),
                    "name": "Too Many Samples",
                    "password": "valid-password-123",
                    "face_frames": ["frame"] * 9,
                },
            )
        self.assertEqual(response.status_code, 400)
        prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
