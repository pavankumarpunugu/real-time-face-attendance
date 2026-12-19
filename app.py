import os
import json
import secrets
import io
import base64
import hashlib

from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from functools import wraps

import qrcode

from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    session,
    redirect,
    url_for
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

# Numerical libraries can otherwise create large native thread pools on small
# instances. Explicit deployment settings still take precedence.
for _thread_env in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "TF_NUM_INTRAOP_THREADS",
    "TF_NUM_INTEROP_THREADS",
):
    os.environ.setdefault(_thread_env, "1")

from face_engine import (
    prepare_face_samples,
    recognize_face,
    invalidate_recognizer_cache,
    recognizer_is_ready,
)


app = Flask(__name__)

# Reject oversized request bodies before Flask parses JSON or image payloads.
# 2 MiB comfortably covers the current three-frame JPEG enrollment flow.
app.config["MAX_CONTENT_LENGTH"] = int(
    os.environ.get("MAX_CONTENT_LENGTH", str(2 * 1024 * 1024))
)


@app.errorhandler(413)
def request_too_large(_error):
    """Keep API clients on a predictable JSON error contract."""
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error="Request is too large. Reduce the camera image size and retry."), 413
    return "Request too large.", 413


app.secret_key = os.environ.get(
    "SECRET_KEY",
    secrets.token_hex(32)
)


# =========================================================
# DATABASE
# =========================================================

database_url = os.environ.get(
    "DATABASE_URL",
    "sqlite:///attendance.db"
)

if database_url.startswith("postgres://"):
    database_url = database_url.replace(
        "postgres://",
        "postgresql://",
        1
    )

if (
    database_url.startswith("postgresql://")
    and "+psycopg" not in database_url
):
    database_url = database_url.replace(
        "postgresql://",
        "postgresql+psycopg://",
        1
    )

engine = create_engine(
    database_url,
    pool_pre_ping=True
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    username VARCHAR(100) UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role VARCHAR(20) NOT NULL DEFAULT 'student',
    student_id INTEGER,
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    roll_no VARCHAR(100) UNIQUE NOT NULL,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(200),
    department VARCHAR(100),
    face_embeddings TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS subjects (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    code VARCHAR(50) UNIQUE NOT NULL,
    name VARCHAR(200) NOT NULL
);

CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    subject_id INTEGER NOT NULL,
    class_date DATE NOT NULL,
    start_time TIME NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    UNIQUE(subject_id, class_date, start_time)
);

CREATE TABLE IF NOT EXISTS class_schedules (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    subject_id INTEGER NOT NULL,
    start_time TIME NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    UNIQUE(subject_id, start_time)
);

CREATE TABLE IF NOT EXISTS holidays (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    holiday_date DATE UNIQUE NOT NULL,
    name VARCHAR(200) NOT NULL
);

CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    student_id INTEGER NOT NULL,
    class_id INTEGER NOT NULL,
    marked_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status VARCHAR(20) NOT NULL DEFAULT 'Present',
    UNIQUE(student_id, class_id)
);

CREATE TABLE IF NOT EXISTS qr_tokens (
    id INTEGER PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    class_id INTEGER NOT NULL,
    subject_id INTEGER NOT NULL,
    token VARCHAR(64) UNIQUE NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL
);
"""


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'student',
    student_id INTEGER,
    must_change_password INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_no TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    email TEXT,
    department TEXT,
    face_embeddings TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS subjects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id INTEGER NOT NULL,
    class_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    UNIQUE(subject_id, class_date, start_time)
);

CREATE TABLE IF NOT EXISTS class_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    UNIQUE(subject_id, start_time)
);

CREATE TABLE IF NOT EXISTS holidays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    holiday_date TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    class_id INTEGER NOT NULL,
    marked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL DEFAULT 'Present',
    UNIQUE(student_id, class_id)
);

CREATE TABLE IF NOT EXISTS qr_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL,
    subject_id INTEGER NOT NULL,
    token TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT NOT NULL
);
"""


def is_sqlite():
    return database_url.startswith("sqlite")


def init_db():

    with engine.begin() as conn:

        schema = (
            SQLITE_SCHEMA
            if is_sqlite()
            else SCHEMA
        )

        for stmt in schema.split(";"):

            if stmt.strip():

                conn.execute(
                    text(stmt)
                )

        if is_sqlite():

            user_columns = conn.execute(text("PRAGMA table_info(users)")).fetchall()
            if "must_change_password" not in {row[1] for row in user_columns}:
                conn.execute(text("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0"))

            columns = conn.execute(
                text("PRAGMA table_info(classes)")
            ).fetchall()

            names = {
                row[1]
                for row in columns
            }

            if "duration_minutes" not in names:

                conn.execute(
                    text(
                        "ALTER TABLE classes ADD COLUMN "
                        "duration_minutes INTEGER NOT NULL DEFAULT 60"
                    )
                )

        else:

            conn.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE"
            ))
            conn.execute(
                text(
                    "ALTER TABLE classes ADD COLUMN IF NOT EXISTS "
                    "duration_minutes INTEGER NOT NULL DEFAULT 60"
                )
            )

        count = conn.execute(
            text(
                """
                SELECT COUNT(*)
                FROM users
                WHERE role='admin'
                """
            )
        ).scalar()

        if count == 0:

            admin_password = os.environ.get("ADMIN_PASSWORD")
            if not admin_password:
                raise RuntimeError(
                    "ADMIN_PASSWORD must be configured before the first admin account is created."
                )
            if len(admin_password) < 12:
                raise RuntimeError("ADMIN_PASSWORD must contain at least 12 characters.")

            conn.execute(
                text(
                    """
                    INSERT INTO users(
                        username,
                        password_hash,
                        role
                    )
                    VALUES(
                        :u,
                        :p,
                        'admin'
                    )
                    """
                ),
                {
                    "u": os.environ.get("ADMIN_USER", "admin"),
                    "p": generate_password_hash(admin_password)
                }
            )


IST = ZoneInfo("Asia/Kolkata")


def india_now():
    return datetime.now(IST)


def today_india():
    return india_now().date()


def today_string():
    return today_india().isoformat()


def get_today_status():

    today = today_india()

    if today.weekday() == 6:

        return {
            "is_holiday": True,
            "holiday_type": "Sunday",
            "holiday_name": "Sunday"
        }

    holiday = q(
        """
        SELECT id, holiday_date, name
        FROM holidays
        WHERE holiday_date=:d
        """,
        {"d": today.isoformat()},
        True,
        True
    )

    if holiday:

        return {
            "is_holiday": True,
            "holiday_type": "Holiday",
            "holiday_name": holiday["name"]
        }

    return {
        "is_holiday": False,
        "holiday_type": None,
        "holiday_name": None
    }


def ensure_today_sessions():

    if get_today_status()["is_holiday"]:
        return

    schedules = q(
        """
        SELECT subject_id, start_time, duration_minutes
        FROM class_schedules
        ORDER BY start_time
        """,
        fetch=True
    )

    for schedule in schedules:

        try:

            q(
                """
                INSERT INTO classes(
                    subject_id,
                    class_date,
                    start_time,
                    duration_minutes
                )
                VALUES(
                    :sid,
                    :d,
                    :t,
                    :duration
                )
                """,
                {
                    "sid": schedule["subject_id"],
                    "d": today_string(),
                    "t": str(
                        schedule["start_time"]
                    )[:8],
                    "duration": int(
                        schedule["duration_minutes"]
                    )
                }
            )

        except IntegrityError:
            pass


def parse_class_start(class_info):

    return datetime.strptime(
        f'{str(class_info["class_date"])[:10]} '
        f'{str(class_info["start_time"])[:5]}',
        "%Y-%m-%d %H:%M"
    )


ATTENDANCE_WINDOW_MINUTES = 10


def attendance_window_error(class_info, now):
    """Return a user-facing error when attendance is outside the first 10 minutes."""
    start_dt = parse_class_start(class_info)
    close_dt = start_dt + timedelta(minutes=ATTENDANCE_WINDOW_MINUTES)

    if now < start_dt:
        return (
            "Attendance opens at "
            + start_dt.strftime("%I:%M %p")
            + "."
        )

    if now >= close_dt:
        return (
            "The 10-minute attendance window closed at "
            + close_dt.strftime("%I:%M %p")
            + "."
        )

    return None


def parse_db_datetime(value):

    if isinstance(value, str):

        v = value.strip()

        if " " in v and "T" not in v:
            v = v.replace(" ", "T", 1)

        return datetime.fromisoformat(v)

    return value


def linear_regression_slope(x_values, y_values):

    n = len(x_values)

    if n < 2:
        return 0.0

    mean_x = sum(x_values) / n

    mean_y = sum(y_values) / n

    numerator = sum(
        (x - mean_x) * (y - mean_y)
        for x, y in zip(x_values, y_values)
    )

    denominator = sum(
        (x - mean_x) ** 2
        for x in x_values
    )

    if denominator == 0:
        return 0.0

    return numerator / denominator


def q(
    sql,
    params=None,
    fetch=False,
    one=False
):

    with engine.begin() as conn:

        result = conn.execute(
            text(sql),
            params or {}
        )

        if fetch:

            rows = result.mappings().all()

            if one:

                return (
                    rows[0]
                    if rows
                    else None
                )

            return rows

        return result


# =========================================================
# AUTH
# =========================================================

def current_user():

    uid = session.get(
        "user_id"
    )

    if not uid:
        return None

    return q(
        """
        SELECT *
        FROM users
        WHERE id=:id
        """,
        {"id": uid},
        True,
        True
    )


def get_csrf_token():

    token = session.get("csrf_token")

    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token

    return token


@app.context_processor
def inject_current_user():

    return {
        "current_user": current_user,
        "csrf_token": get_csrf_token
    }


def login_required(fn):

    @wraps(fn)
    def wrapper(*args, **kwargs):

        user = current_user()
        if not user:
            return redirect(url_for("login"))
        if user.get("must_change_password") and request.endpoint != "change_password":
            return redirect(url_for("change_password"))

        return fn(*args, **kwargs)

    return wrapper


def admin_required(fn):

    @wraps(fn)
    def wrapper(*args, **kwargs):

        u = current_user()

        if (
            not u
            or u["role"] != "admin"
        ):

            return redirect(
                url_for("login")
            )

        return fn(*args, **kwargs)

    return wrapper


# =========================================================
# HOME / LOGIN
# =========================================================

@app.route("/")
def home():

    u = current_user()

    if not u:

        return redirect(
            url_for("login")
        )

    if u.get("must_change_password"):
        return redirect(url_for("change_password"))

    if u["role"] == "admin":

        return redirect(
            url_for("admin_dashboard")
        )

    return redirect(
        url_for("student_dashboard")
    )


@app.route(
    "/login",
    methods=["GET", "POST"]
)
def login():

    error = None

    if request.method == "POST":

        username = request.form.get(
            "username",
            ""
        ).strip()

        password = request.form.get(
            "password",
            ""
        )

        u = q(
            """
            SELECT *
            FROM users
            WHERE username=:u
            """,
            {"u": username},
            True,
            True
        )

        if (
            u
            and check_password_hash(
                u["password_hash"],
                password
            )
        ):

            session.clear()

            session["user_id"] = u["id"]

            if u.get("must_change_password"):
                return redirect(url_for("change_password"))
            return redirect(url_for("home"))

        error = (
            "Invalid username or password."
        )

    return render_template(
        "login.html",
        error=error
    )


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    user = current_user()
    error = None
    if request.method == "POST":
        submitted = request.form.get("csrf_token", "")
        token = session.get("csrf_token", "")
        if not submitted or not token or not secrets.compare_digest(submitted, token):
            return "Invalid or missing CSRF token.", 400
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 12:
            error = "Use at least 12 characters."
        elif password != confirm:
            error = "The passwords do not match."
        else:
            q("UPDATE users SET password_hash=:p, must_change_password=FALSE WHERE id=:id",
              {"p": generate_password_hash(password), "id": user["id"]})
            return redirect(url_for("home"))
    return render_template("change_password.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():

    submitted_token = request.form.get("csrf_token", "")
    session_token = session.get("csrf_token", "")

    if (
        not session_token
        or not submitted_token
        or not secrets.compare_digest(
            submitted_token,
            session_token
        )
    ):
        return "Invalid or missing CSRF token.", 400

    session.clear()

    return redirect(url_for("login"))
# =========================================================
# ADMIN DASHBOARD
# =========================================================

@app.route("/admin")
@admin_required
def admin_dashboard():

    students = q(
        """
        SELECT *
        FROM students
        ORDER BY name
        """,
        fetch=True
    )

    subjects = q(
        """
        SELECT *
        FROM subjects
        ORDER BY name
        """,
        fetch=True
    )

    today = today_string()

    present_today = q(
        """
        SELECT COUNT(*) AS c
        FROM attendance a
        JOIN classes c
            ON c.id=a.class_id
        WHERE c.class_date=:d
        AND a.status='Present'
        """,
        {"d": today},
        True,
        True
    )["c"]

    return render_template(
        "admin.html",
        students=students,
        subjects=subjects,
        present_today=present_today
    )


# =========================================================
# STUDENT DASHBOARD
# =========================================================

@app.route("/student")
@login_required
def student_dashboard():

    u = current_user()

    if (
        u["role"] != "student"
        or not u["student_id"]
    ):

        return redirect(
            url_for("admin_dashboard")
        )

    student = q(
        """
        SELECT *
        FROM students
        WHERE id=:id
        """,
        {
            "id": u["student_id"]
        },
        True,
        True
    )

    if not student:

        session.clear()

        return redirect(
            url_for("login")
        )

    rows = q(
        """
        SELECT
            sub.code,
            sub.name,
            c.class_date,
            c.start_time,
            c.duration_minutes,
            a.status,
            a.marked_at
        FROM classes c
        JOIN subjects sub
            ON sub.id = c.subject_id
        LEFT JOIN attendance a
            ON a.class_id = c.id
            AND a.student_id = :sid
        ORDER BY
            c.class_date DESC,
            c.start_time DESC
        """,
        {
            "sid": student["id"]
        },
        fetch=True
    )

    now = india_now().replace(
        tzinfo=None
    )

    history = []

    total = 0
    present = 0

    for r in rows:

        h = dict(r)

        try:

            start = datetime.strptime(
                f'{str(h["class_date"])[:10]} '
                f'{str(h["start_time"])[:5]}',
                "%Y-%m-%d %H:%M"
            )

            duration = int(
                h["duration_minutes"]
                or 60
            )

            end = (
                start
                + timedelta(
                    minutes=duration
                )
            )

        except (
            TypeError,
            ValueError
        ):

            h["status"] = (
                h["status"]
                or "Unknown"
            )

            history.append(h)

            continue

        if h["status"] == "Present":

            display_status = "Present"

            total += 1

            present += 1

        elif now < start:

            display_status = "Upcoming"

        elif now < end:

            display_status = "In Progress"

        else:

            display_status = "Absent"

            total += 1

        h["status"] = display_status

        history.append(h)

    pct = (
        round(
            (present / total) * 100,
            1
        )
        if total
        else 0
    )

    return render_template(
        "student.html",
        student=student,
        present=present,
        total=total,
        pct=pct,
        history=history
    )


# =========================================================
# PAGES
# =========================================================

@app.route("/register")
@admin_required
def register_page():

    return render_template(
        "register.html"
    )


@app.route("/attendance")
@admin_required
def attendance_page():

    subjects = q(
        """
        SELECT *
        FROM subjects
        ORDER BY name
        """,
        fetch=True
    )

    return render_template(
        "attendance.html",
        subjects=subjects
    )


# =========================================================
# REPORTS
# =========================================================

@app.route("/reports")
@admin_required
def reports():

    now = india_now().replace(
        tzinfo=None
    )

    rows = q(
        """
        SELECT
            s.id,
            s.roll_no,
            s.name,
            s.department,
            c.id AS class_id,
            c.class_date,
            c.start_time,
            c.duration_minutes,
            a.status
        FROM students s
        LEFT JOIN classes c
            ON 1=1
        LEFT JOIN attendance a
            ON a.student_id = s.id
            AND a.class_id = c.id
        ORDER BY
            s.name,
            c.class_date,
            c.start_time
        """,
        fetch=True
    )

    students = {}

    for r in rows:

        d = dict(r)

        sid = d["id"]

        if sid not in students:

            students[sid] = {
                "id": sid,
                "roll_no": d["roll_no"],
                "name": d["name"],
                "department": d["department"],
                "total_classes": 0,
                "present": 0
            }

        if not d["class_id"]:
            continue

        try:

            start = datetime.strptime(
                f'{str(d["class_date"])[:10]} '
                f'{str(d["start_time"])[:5]}',
                "%Y-%m-%d %H:%M"
            )

            duration = int(
                d["duration_minutes"]
                or 60
            )

            end = (
                start
                + timedelta(
                    minutes=duration
                )
            )

        except (
            TypeError,
            ValueError
        ):

            continue

        if now < start:
            continue

        if d["status"] == "Present":
            students[sid]["total_classes"] += 1

            students[sid]["present"] += 1

        elif now >= end:

            students[sid]["total_classes"] += 1

    result = []

    for student in students.values():

        total_classes = int(
            student["total_classes"]
            or 0
        )

        present = int(
            student["present"]
            or 0
        )

        percentage = (
            round(
                (
                    present /
                    total_classes
                ) * 100,
                1
            )
            if total_classes
            else 0
        )

        result.append({

            "id":
                student["id"],

            "roll_no":
                student["roll_no"],

            "name":
                student["name"],

            "department":
                student["department"],

            "total_classes":
                total_classes,

            "present":
                present,

            "percentage":
                percentage

        })

    result.sort(
        key=lambda x:
            x["name"].lower()
    )

    if result:

        avg_percentage = round(
            sum(
                r["percentage"]
                for r in result
            )
            / len(result),
            1
        )

    else:

        avg_percentage = 0

    low_attendance_count = sum(
        1
        for r in result
        if r["percentage"] < 75
    )

    return render_template(
        "reports.html",
        rows=result,
        avg_percentage=avg_percentage,
        low_attendance_count=low_attendance_count
    )


# =========================================================
# SUBJECT CREATE
# =========================================================

@app.route(
    "/subjects",
    methods=["POST"]
)
@admin_required
def create_subject():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    code = str(
        data.get("code", "")
    ).strip()

    name = str(
        data.get("name", "")
    ).strip()

    if not code or not name:

        return jsonify(
            ok=False,
            error=(
                "Subject code and name "
                "are required."
            )
        ), 400

    try:

        q(
            """
            INSERT INTO subjects(
                code,
                name
            )
            VALUES(
                :code,
                :name
            )
            """,
            {
                "code": code,
                "name": name
            }
        )

        return jsonify(
            ok=True,
            message="Subject created successfully."
        )

    except IntegrityError:

        return jsonify(
            ok=False,
            error=(
                "A subject with this code "
                "already exists."
            )
        ), 409

    except Exception as e:

        app.logger.exception(
            "Subject creation error"
        )

        return jsonify(
            ok=False,
            error=str(e)
        ), 500


# =========================================================
# SUBJECT EDIT
# =========================================================

@app.route(
    "/subjects/<int:subject_id>",
    methods=["PUT"]
)
@admin_required
def edit_subject(subject_id):

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    code = str(
        data.get("code", "")
    ).strip()

    name = str(
        data.get("name", "")
    ).strip()

    if not code or not name:

        return jsonify(
            ok=False,
            error=(
                "Subject code and name "
                "are required."
            )
        ), 400

    try:

        result = q(
            """
            UPDATE subjects
            SET
                code=:code,
                name=:name
            WHERE id=:id
            """,
            {
                "code": code,
                "name": name,
                "id": subject_id
            }
        )

        if result.rowcount == 0:

            return jsonify(
                ok=False,
                error="Subject not found."
            ), 404

    except IntegrityError:

        return jsonify(
            ok=False,
            error="Subject code already exists."
        ), 409

    return jsonify(
        ok=True,
        message="Subject updated successfully."
    )


# =========================================================
# SUBJECT DELETE
# =========================================================

@app.route(
    "/subjects/<int:subject_id>",
    methods=["DELETE"]
)
@admin_required
def delete_subject(subject_id):

    subject = q(
        "SELECT id FROM subjects WHERE id=:id",
        {"id": subject_id},
        True,
        True
    )
    if not subject:
        return jsonify(ok=False, error="Subject not found."), 404

    try:
        with engine.begin() as conn:
            conn.execute(
                text("""
                    DELETE FROM attendance
                    WHERE class_id IN (
                        SELECT id FROM classes WHERE subject_id=:sid
                    )
                """),
                {"sid": subject_id}
            )
            conn.execute(
                text("""
                    DELETE FROM qr_tokens
                    WHERE class_id IN (
                        SELECT id FROM classes WHERE subject_id=:sid
                    )
                """),
                {"sid": subject_id}
            )
            conn.execute(
                text("DELETE FROM classes WHERE subject_id=:sid"),
                {"sid": subject_id}
            )
            conn.execute(
                text("DELETE FROM class_schedules WHERE subject_id=:sid"),
                {"sid": subject_id}
            )
            conn.execute(
                text("DELETE FROM subjects WHERE id=:id"),
                {"id": subject_id}
            )
        return jsonify(
            ok=True,
            message="Subject, schedules, class sessions and related records deleted."
        )
    except Exception:
        app.logger.exception("Subject deletion failed")
        return jsonify(
            ok=False,
            error="Subject could not be deleted. Please try again."
        ), 500

# =========================================================
# DAILY TIMETABLE
# =========================================================

@app.route(
    "/classes",
    methods=["POST"]
)
@admin_required
def create_class():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    try:

        subject_id = int(
            data.get(
                "subject_id",
                0
            )
        )

        duration = int(
            data.get(
                "duration_minutes",
                60
            )
        )

    except (
        TypeError,
        ValueError
    ):

        return jsonify(
            ok=False,
            error="Invalid subject or duration."
        ), 400

    start_time = str(
        data.get(
            "start_time",
            ""
        )
    ).strip()[:5]

    if not subject_id or not start_time:

        return jsonify(
            ok=False,
            error=(
                "Subject and start time "
                "are required."
            )
        ), 400

    if duration <= 0 or duration > 480:

        return jsonify(
            ok=False,
            error=(
                "Duration must be between "
                "1 and 480 minutes."
            )
        ), 400

    try:

        datetime.strptime(
            start_time,
            "%H:%M"
        )

    except ValueError:

        return jsonify(
            ok=False,
            error="Start time must be HH:MM."
        ), 400

    if not q(
        """
        SELECT id
        FROM subjects
        WHERE id=:id
        """,
        {
            "id": subject_id
        },
        True,
        True
    ):

        return jsonify(
            ok=False,
            error=(
                "Selected subject "
                "does not exist."
            )
        ), 400

    try:

        q(
            """
            INSERT INTO class_schedules(
                subject_id,
                start_time,
                duration_minutes
            )
            VALUES(
                :sid,
                :t,
                :duration
            )
            """,
            {
                "sid": subject_id,
                "t": start_time,
                "duration": duration
            }
        )

        return jsonify(
            ok=True,
            message=(
                "Daily class schedule "
                "created successfully."
            )
        )

    except IntegrityError:

        return jsonify(
            ok=False,
            error=(
                "A daily schedule already "
                "exists for this subject "
                "and time."
            )
        ), 409


@app.route(
    "/api/class-schedules"
)
@admin_required
def class_schedules():

    rows = q(
        """
        SELECT
            cs.id,
            cs.subject_id,
            CAST(cs.start_time AS TEXT)
                AS start_time,
            cs.duration_minutes,
            s.code,
            s.name
        FROM class_schedules cs
        JOIN subjects s
            ON s.id=cs.subject_id
        ORDER BY cs.start_time
        """,
        fetch=True
    )

    return jsonify(
        [
            {
                "id":
                    r["id"],

                "subject_id":
                    r["subject_id"],

                "start_time":
                    str(r["start_time"]),

                "duration_minutes":
                    int(
                        r["duration_minutes"]
                    ),

                "code":
                    r["code"],

                "name":
                    r["name"]
            }

            for r in rows
        ]
        )
@app.route(
    "/api/class-schedules/<int:schedule_id>",
    methods=["PUT"]
)
@admin_required
def edit_class_schedule(
    schedule_id
):

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    try:

        subject_id = int(
            data.get(
                "subject_id",
                0
            )
        )

        duration = int(
            data.get(
                "duration_minutes",
                60
            )
        )

    except (
        TypeError,
        ValueError
    ):

        return jsonify(
            ok=False,
            error=(
                "Invalid subject or "
                "duration."
            )
        ), 400

    start_time = str(
        data.get(
            "start_time",
            ""
        )
    ).strip()[:5]

    if not subject_id or not start_time:

        return jsonify(
            ok=False,
            error=(
                "Subject and start time "
                "are required."
            )
        ), 400

    if duration <= 0 or duration > 480:

        return jsonify(
            ok=False,
            error=(
                "Duration must be between "
                "1 and 480 minutes."
            )
        ), 400

    try:

        datetime.strptime(
            start_time,
            "%H:%M"
        )

    except ValueError:

        return jsonify(
            ok=False,
            error="Start time must be HH:MM."
        ), 400

    if not q(
        """
        SELECT id
        FROM subjects
        WHERE id=:id
        """,
        {
            "id": subject_id
        },
        True,
        True
    ):

        return jsonify(
            ok=False,
            error="Subject not found."
        ), 404

    try:

        result = q(
            """
            UPDATE class_schedules
            SET
                subject_id=:sid,
                start_time=:t,
                duration_minutes=:duration
            WHERE id=:id
            """,
            {
                "sid": subject_id,
                "t": start_time,
                "duration": duration,
                "id": schedule_id
            }
        )

        if result.rowcount == 0:

            return jsonify(
                ok=False,
                error=(
                    "Daily schedule "
                    "not found."
                )
            ), 404

        return jsonify(
            ok=True,
            message=(
                "Daily schedule "
                "updated successfully."
            )
        )

    except IntegrityError:

        return jsonify(
            ok=False,
            error=(
                "Another schedule already "
                "uses this subject and time."
            )
        ), 409


@app.route(
    "/api/class-schedules/<int:schedule_id>",
    methods=["DELETE"]
)
@admin_required
def delete_class_schedule(
    schedule_id
):

    result = q(
        """
        DELETE FROM class_schedules
        WHERE id=:id
        """,
        {
            "id": schedule_id
        }
    )

    if result.rowcount == 0:

        return jsonify(
            ok=False,
            error=(
                "Daily schedule "
                "not found."
            )
        ), 404

    return jsonify(
        ok=True,
        message=(
            "Daily schedule "
            "deleted successfully."
        )
    )


@app.route(
    "/api/today-status"
)
@login_required
def today_status():

    return jsonify(
        get_today_status()
    )


@app.route(
    "/api/holidays"
)
@admin_required
def api_holidays():

    rows = q(
        """
        SELECT
            id,
            CAST(holiday_date AS TEXT)
                AS holiday_date,
            name
        FROM holidays
        ORDER BY holiday_date
        """,
        fetch=True
    )

    return jsonify(
        [
            {
                "id":
                    r["id"],

                "holiday_date":
                    str(r["holiday_date"]),

                "name":
                    r["name"]
            }

            for r in rows
        ]
    )
@app.route(
    "/api/holidays",
    methods=["POST"]
)
@admin_required
def create_holiday():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    holiday_date = str(
        data.get(
            "holiday_date",
            ""
        )
    ).strip()

    name = str(
        data.get(
            "name",
            ""
        )
    ).strip()

    if not holiday_date or not name:

        return jsonify(
            ok=False,
            error=(
                "Holiday date and name "
                "are required."
            )
        ), 400

    try:

        datetime.strptime(
            holiday_date,
            "%Y-%m-%d"
        )

    except ValueError:

        return jsonify(
            ok=False,
            error=(
                "Holiday date must be "
                "YYYY-MM-DD."
            )
        ), 400

    try:

        q(
            """
            INSERT INTO holidays(
                holiday_date,
                name
            )
            VALUES(
                :d,
                :n
            )
            """,
            {
                "d": holiday_date,
                "n": name
            }
        )

        return jsonify(
            ok=True,
            message="Holiday added successfully."
        )

    except IntegrityError:

        return jsonify(
            ok=False,
            error=(
                "A holiday already exists "
                "for this date."
            )
        ), 409


@app.route(
    "/api/holidays/<int:holiday_id>",
    methods=["DELETE"]
)
@admin_required
def delete_holiday(
    holiday_id
):

    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM holidays WHERE id=:id"),
                {"id": holiday_id}
            )
            if result.rowcount == 0:
                return jsonify(
                    ok=False,
                    error="Holiday not found."
                ), 404

        return jsonify(
            ok=True,
            message="Holiday removed successfully."
        )
    except Exception:
        app.logger.exception("Holiday deletion failed")
        return jsonify(
            ok=False,
            error="Holiday could not be deleted. Please try again."
        ), 500


# =========================================================
# DELETE CLASS SESSION
# =========================================================

@app.route(
    "/classes/<int:class_id>",
    methods=["DELETE"]
)
@admin_required
def delete_class(class_id):

    class_info = q(
        "SELECT id FROM classes WHERE id=:id",
        {"id": class_id},
        True,
        True
    )
    if not class_info:
        return jsonify(ok=False, error="Class session not found."), 404

    try:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM attendance WHERE class_id=:cid"),
                {"cid": class_id}
            )
            conn.execute(
                text("DELETE FROM qr_tokens WHERE class_id=:cid"),
                {"cid": class_id}
            )
            conn.execute(
                text("DELETE FROM classes WHERE id=:id"),
                {"id": class_id}
            )
        return jsonify(
            ok=True,
            message="Class session and its related attendance and QR records deleted."
        )
    except Exception:
        app.logger.exception("Class session deletion failed")
        return jsonify(
            ok=False,
            error="Class session could not be deleted. Please try again."
        ), 500

# =========================================================
# CREATE STUDENT
# =========================================================

@app.route(
    "/api/students",
    methods=["POST"]
)
@admin_required
def create_student():

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    roll_no = str(
        data.get(
            "roll_no",
            ""
        )
    ).strip()

    name = str(
        data.get(
            "name",
            ""
        )
    ).strip()

    face_frames = data.get("face_frames")
    if not isinstance(face_frames, list) or not 3 <= len(face_frames) <= 8:
        return jsonify(
            ok=False,
            error="Submit between 3 and 8 face samples."
        ), 400

    if not roll_no or not name:
        return jsonify(ok=False, error="Roll number and name are required."), 400

    password = data.get("password")
    if not isinstance(password, str) or len(password.strip()) < 12:
        return jsonify(
            ok=False,
            error="A student password of at least 12 characters is required."
        ), 400
    password = password.strip()

    try:
        face_data = prepare_face_samples(face_frames, minimum=3)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        app.logger.exception("Face enrollment failed")
        return jsonify(
            ok=False,
            error="Face enrollment failed. Please check the camera samples and try again."
        ), 400

    try:        # Create the student profile and login account atomically.
        # If either insert fails, the transaction rolls back both records.
        with engine.begin() as conn:
            result = conn.execute(
                text("""
                    INSERT INTO students(
                        roll_no, name, email, department, face_embeddings
                    )
                    VALUES (:r, :n, :e, :d, :f)
                    RETURNING id
                """),
                {
                    "r": roll_no,
                    "n": name,
                    "e": str(data.get("email", "")).strip(),
                    "d": str(data.get("department", "")).strip(),
                    "f": json.dumps(face_data)
                }
            )
            sid = result.scalar_one()
            conn.execute(
                text("""
                    INSERT INTO users(
                        username, password_hash, role, student_id
                    )
                    VALUES (:u, :p, 'student', :sid)
                """),
                {
                    "u": roll_no,
                    "p": generate_password_hash(password),
                    "sid": sid
                }
            )
    except IntegrityError:
        return jsonify(
            ok=False,
            error="A student or login account with this roll number already exists."
        ), 409
    except Exception:
        app.logger.exception("Student and login account creation failed")
        return jsonify(
            ok=False,
            error="Student registration failed. No records were saved."
        ), 500

    invalidate_recognizer_cache()
    return jsonify(
        ok=True,
        student_id=sid,
        login_username=roll_no
    )


# =========================================================
# EDIT STUDENT
# =========================================================

@app.route(
    "/api/students/<int:student_id>",
    methods=["PUT"]
)
@admin_required
def edit_student(student_id):

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    password = data.get("password", "")
    if password and (
        not isinstance(password, str) or len(password.strip()) < 12
    ):
        return jsonify(
            ok=False,
            error="Password must be at least 12 characters long."
        ), 400
    password = password.strip() if isinstance(password, str) else ""

    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip()
    department = str(data.get("department", "")).strip()

    if not name:
        return jsonify(
            ok=False,
            error="Student name is required."
        ), 400

    try:
        # Keep profile and credential changes in one transaction.
        with engine.begin() as conn:
            student = conn.execute(
                text("SELECT id FROM students WHERE id=:id"),
                {"id": student_id},
            ).mappings().first()

            if not student:
                return jsonify(
                    ok=False,
                    error="Student not found."
                ), 404

            conn.execute(
                text("""
                    UPDATE students
                    SET name=:name, email=:email, department=:department
                    WHERE id=:id
                """),
                {
                    "name": name,
                    "email": email,
                    "department": department,
                    "id": student_id,
                },
            )

            if password:
                conn.execute(
                    text("""
                        UPDATE users
                        SET password_hash=:password_hash
                        WHERE student_id=:student_id
                    """),
                    {
                        "password_hash": generate_password_hash(password),
                        "student_id": student_id,
                    },
                )

        return jsonify(
            ok=True,
            message="Student updated successfully."
        )

    except Exception:
        app.logger.exception("Student update failed")
        return jsonify(
            ok=False,
            error="Student update failed. No changes were saved."
        ), 500

@app.route("/api/students/<int:student_id>/reset-password", methods=["POST"])
@admin_required
def reset_student_password(student_id):
    submitted = request.headers.get("X-CSRF-Token", "")
    token = session.get("csrf_token", "")
    if not submitted or not token or not secrets.compare_digest(submitted, token):
        return jsonify(ok=False, error="Invalid security token. Refresh and retry."), 403
    temporary_password = secrets.token_urlsafe(15)
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("UPDATE users SET password_hash=:p, must_change_password=TRUE WHERE student_id=:sid AND role='student'"),
                {"p": generate_password_hash(temporary_password), "sid": student_id}
            )
            if result.rowcount != 1:
                return jsonify(ok=False, error="Student login account not found."), 404
        return jsonify(ok=True, temporary_password=temporary_password,
                       message="Password reset. Student must choose a new password at next login.")
    except Exception:
        app.logger.exception("Student password reset failed")
        return jsonify(ok=False, error="Password reset failed. Please try again."), 500


# =========================================================
# DELETE STUDENT
# =========================================================

@app.route(
    "/api/students/<int:student_id>",
    methods=["DELETE"]
)
@admin_required
def delete_student(student_id):

    student = q(
        """
        SELECT *
        FROM students
        WHERE id=:id
        """,
        {
            "id": student_id
        },
        True,
        True
    )

    if not student:

        return jsonify(
            ok=False,
            error="Student not found."
        ), 404

    try:
        # Delete related records atomically. If any delete fails, all changes
        # are rolled back so the student account cannot be left partially removed.
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM attendance WHERE student_id=:sid"),
                {"sid": student_id},
            )
            conn.execute(
                text("DELETE FROM users WHERE student_id=:sid"),
                {"sid": student_id},
            )
            conn.execute(
                text("DELETE FROM students WHERE id=:sid"),
                {"sid": student_id},
            )

        invalidate_recognizer_cache()
        return jsonify(
            ok=True,
            message=f"Student {student['name']} deleted successfully."
        )

    except Exception:
        app.logger.exception("Student deletion failed")
        return jsonify(
            ok=False,
            error="Student deletion failed. No records were removed."
        ), 500


@app.route("/api/face/registration-status")
@login_required
def face_registration_status():
    user = current_user()
    if user["role"] != "student" or not user["student_id"]:
        return jsonify(registered=False, error="Student account required."), 403
    row = q("SELECT face_embeddings FROM students WHERE id=:id", {"id": user["student_id"]}, True, True)
    if not row:
        return jsonify(registered=False, error="Student profile not found."), 404
    try:
        saved = json.loads(row["face_embeddings"])
    except (TypeError, ValueError):
        saved = None
    registered = isinstance(saved, dict) and saved.get("algorithm") == "opencv-lbph-v1"
    return jsonify(registered=registered, error=None if registered else "Your face needs to be re-registered by the admin using the Python recognition system.")


# =========================================================
# RECOGNITION DATA
# =========================================================

@app.route(
    "/api/recognition-data"
)
@admin_required
def recognition_data():

    rows = q(
        """
        SELECT
            id,
            roll_no,
            name,
            face_embeddings
        FROM students
        """,
        fetch=True
    )

    return jsonify(
        [
            {
                "id":
                    r["id"],

                "roll_no":
                    r["roll_no"],

                "name":
                    r["name"],

                "embeddings":
                    json.loads(
                        r["face_embeddings"]
                    )
            }

            for r in rows
        ]
    )


# =========================================================
# SERVER-SIDE FACE RECOGNITION (OPENCV HAAR + LBPH)
# =========================================================

@app.route("/api/face/recognize", methods=["POST"])
@login_required
def recognize_face_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("frame"), str):
        return jsonify(ok=False, error="A valid camera frame is required."), 400

    user = current_user()
    qr_token_hash = None
    if user["role"] == "student":
        # A new verification attempt invalidates any earlier proof, including
        # when the submitted QR token or frame is invalid.
        session.pop("face_verified_student_id", None)
        session.pop("face_verified_at", None)
        session.pop("face_verified_qr_hash", None)
        # A student face check must be tied to the exact live QR token. This
        # prevents a standalone face API call from authorizing later attendance.
        qr_token = data.get("qr_token")
        if not isinstance(qr_token, str) or not qr_token.strip():
            session.pop("face_verified_student_id", None)
            session.pop("face_verified_at", None)
            session.pop("face_verified_qr_hash", None)
            return jsonify(ok=False, error="Scan your teacher's QR code before face verification."), 400
        qr_token = qr_token.strip()
        qr_row = q(
            """
            SELECT q.expires_at, c.class_date, c.start_time
            FROM qr_tokens q
            JOIN classes c ON c.id=q.class_id
            WHERE q.token=:token
            """,
            {"token": qr_token},
            True,
            True
        )
        if not qr_row:
            return jsonify(ok=False, error="Invalid or unrecognized QR code."), 404
        qr_expiry = parse_db_datetime(qr_row["expires_at"])
        now = india_now().replace(tzinfo=None)
        if now >= qr_expiry:
            return jsonify(ok=False, error="This QR code has expired. Ask your teacher to generate a new one."), 400
        if str(qr_row["class_date"])[:10] != today_string():
            return jsonify(ok=False, error="This QR code is not valid for today's class."), 400
        window_error = attendance_window_error(qr_row, now)
        if window_error:
            return jsonify(ok=False, error=window_error), 400
        qr_token_hash = hashlib.sha256(qr_token.encode("utf-8")).hexdigest()

    try:
        # Load all enrollment payloads only when the process-local LBPH model
        # needs a first build or was invalidated by student enrollment/deletion.
        rows = None
        if not recognizer_is_ready():
            rows = q("SELECT id, roll_no, name, face_embeddings FROM students", fetch=True)
        student, distance = recognize_face(data["frame"], rows)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        app.logger.exception("Face recognition failed")
        return jsonify(
            ok=False,
            error="Face recognition failed. Please try again."
        ), 500
    if student is None:
        session.pop("face_verified_student_id", None)
        session.pop("face_verified_at", None)
        session.pop("face_verified_qr_hash", None)
        # Record only the matcher outcome and numeric score. Never log frames,
        # face crops, embeddings, names, roll numbers, or student identifiers.
        app.logger.info(
            "Face verification rejected: role=%s reason=matcher_no_accepted_identity distance=%.2f",
            user["role"], float(distance)
        )
        return jsonify(ok=True, matched=False, distance=round(distance, 2))

    if user["role"] == "student":
        # Student sessions may verify only their own face. Do not disclose
        # another student's identity through the recognition endpoint.
        if int(student["id"]) != int(user["student_id"] or 0):
            session.pop("face_verified_student_id", None)
            session.pop("face_verified_at", None)
            session.pop("face_verified_qr_hash", None)
            app.logger.info(
                "Face verification rejected: role=student reason=identity_mismatch distance=%.2f",
                float(distance)
            )
            return jsonify(ok=True, matched=False, distance=round(distance, 2))
        # Short-lived, session-bound proof, tied to the exact QR token.
        session["face_verified_student_id"] = int(user["student_id"])
        session["face_verified_at"] = india_now().timestamp()
        session["face_verified_qr_hash"] = qr_token_hash
        app.logger.info(
            "Face verification accepted: role=student distance=%.2f", float(distance)
        )
        return jsonify(
            ok=True,
            matched=True,
            student_id=user["student_id"],
            distance=round(distance, 2)
        )

    return jsonify(
        ok=True,
        matched=True,
        student_id=student["id"],
        name=student["name"],
        roll_no=student["roll_no"],
        distance=round(distance, 2)
    )


# =========================================================
# MARK ATTENDANCE
# =========================================================

@app.route(
    "/api/mark-attendance",
    methods=["POST"]
)
@admin_required
def mark_attendance():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    try:
        student_id = int(data.get("student_id", 0))
        class_id = int(data.get("class_id", 0))
    except (TypeError, ValueError):
        return jsonify(
            ok=False,
            error="Student ID and class ID must be valid integers."
        ), 400

    if student_id <= 0 or class_id <= 0:
        return jsonify(
            ok=False,
            error="A valid student ID and class ID are required."
        ), 400

    student = q(
        """
        SELECT *
        FROM students
        WHERE id=:id
        """,
        {
            "id": student_id
        },
        True,
        True
    )

    class_info = q(
        """
        SELECT
            c.*,
            sub.code,
            sub.name AS subject_name
        FROM classes c
        JOIN subjects sub
            ON sub.id=c.subject_id
        WHERE c.id=:id
        """,
        {
            "id": class_id
        },
        True,
        True
    )

    if not student or not class_info:

        return jsonify(
            ok=False,
            error=(
                "Student or class "
                "not found."
            )
        ), 404

    status = get_today_status()

    if status["is_holiday"]:

        return jsonify(
            ok=False,
            error=(
                "Attendance is not available "
                "today: "
                + status["holiday_name"]
            )
        ), 400

    if (
        str(
            class_info["class_date"]
        )[:10]
        != today_string()
    ):

        return jsonify(
            ok=False,
            error=(
                "Attendance is only "
                "available for today's class."
            )
        ), 400

    try:
        now = india_now().replace(tzinfo=None)
        window_error = attendance_window_error(class_info, now)
    except (TypeError, ValueError):
        return jsonify(
            ok=False,
            error="Invalid class schedule."
        ), 500

    if window_error:
        return jsonify(ok=False, error=window_error), 400

    try:

        q(
            """
            INSERT INTO attendance(
                student_id,
                class_id,
                status
            )
            VALUES(
                :s,
                :c,
                'Present'
            )
            """,
            {
                "s": student_id,
                "c": class_id
            }
        )

        return jsonify(
            ok=True,
            already=False,
            message="Attendance recorded.",
            student=student["name"],
            roll_no=student["roll_no"],
            subject=class_info[
                "subject_name"
            ],
            date=str(
                class_info["class_date"]
            )
        )

    except IntegrityError:
        # The database UNIQUE(student_id, class_id) constraint is the
        # concurrency-safe guard against duplicate attendance submissions.
        return jsonify(
            ok=True,
            already=True,
            message="Attendance already marked for this class.",
            student=student["name"],
            roll_no=student["roll_no"],
            subject=class_info["subject_name"],
        )
    except Exception:
        app.logger.exception("Attendance marking failed")
        return jsonify(
            ok=False,
            error="Attendance could not be recorded. Please try again."
        ), 500
# =========================================================
# CLASSES API
# =========================================================

@app.route(
    "/api/classes"
)
@login_required
def api_classes():

    status = get_today_status()

    if status["is_holiday"]:

        return jsonify([])

    ensure_today_sessions()

    rows = q(
        """
        SELECT
            c.id,
            c.subject_id,
            CAST(c.class_date AS TEXT)
                AS class_date,
            CAST(c.start_time AS TEXT)
                AS start_time,
            c.duration_minutes,
            s.code,
            s.name
        FROM classes c
        JOIN subjects s
            ON s.id=c.subject_id
        WHERE c.class_date=:d
        ORDER BY c.start_time
        """,
        {
            "d": today_string()
        },
        fetch=True
    )

    return jsonify(
        [
            {
                "id":
                    r["id"],

                "subject_id":
                    r["subject_id"],

                "class_date":
                    str(
                        r["class_date"]
                    ),

                "start_time":
                    str(
                        r["start_time"]
                    ),

                "duration_minutes":
                    int(
                        r["duration_minutes"]
                        or 60
                    ),

                "code":
                    r["code"],

                "name":
                    r["name"]
            }

            for r in rows
        ]
    )


# =========================================================
# CLASS ATTENDANCE API
# =========================================================

@app.route(
    "/api/class-attendance/<int:class_id>"
)
def class_attendance(class_id):

    try:

        u = current_user()

        if not u:

            return jsonify(
                ok=False,
                error=(
                    "Admin login session "
                    "not found."
                )
            ), 401

        if u["role"] != "admin":

            return jsonify(
                ok=False,
                error="Admin access required."
            ), 403

        class_info = q(
            """
            SELECT
                c.id,
                c.class_date,
                c.start_time,
                c.duration_minutes,
                s.code,
                s.name
            FROM classes c
            JOIN subjects s
                ON s.id=c.subject_id
            WHERE c.id=:id
            """,
            {
                "id": class_id
            },
            True,
            True
        )

        if not class_info:

            return jsonify(
                ok=False,
                error="Class not found."
            ), 404

        students = q(
            """
            SELECT
                s.id,
                s.roll_no,
                s.name,
                s.department,
                COALESCE(
                    a.status,
                    'Absent'
                ) AS status,
                a.marked_at
            FROM students s
            LEFT JOIN attendance a
                ON a.student_id=s.id
                AND a.class_id=:cid
            ORDER BY s.name
            """,
            {
                "cid": class_id
            },
            fetch=True
        )

        return jsonify(
            ok=True,

            class_info={
                "id":
                    class_info["id"],

                "class_date":
                    str(
                        class_info[
                            "class_date"
                        ]
                    ),

                "start_time":
                    str(
                        class_info[
                            "start_time"
                        ]
                    ),

                "duration_minutes":
                    int(
                        class_info[
                            "duration_minutes"
                        ]
                        or 60
                    ),

                "code":
                    class_info["code"],

                "name":
                    class_info["name"]
            },

            students=[
                {
                    "id":
                        s["id"],

                    "roll_no":
                        s["roll_no"],

                    "name":
                        s["name"],

                    "department":
                        s["department"],

                    "status":
                        s["status"],

                    "marked_at":
                        (
                            str(
                                s["marked_at"]
                            )
                            if s[
                                "marked_at"
                            ] is not None
                            else None
                        )
                }

                for s in students
            ]
        )

    except Exception as e:

        app.logger.exception(
            "Class attendance API error"
        )

        return jsonify(
            ok=False,
            error=(
                "Class attendance error: "
                f"{str(e)}"
            )
        ), 500
# =========================================================
# ALL ATTENDANCE API
# =========================================================

@app.route(
    "/api/attendance"
)
@admin_required
def api_attendance():

    rows = q(
        """
        SELECT
            s.roll_no,
            s.name,
            sub.code AS subject_code,
            sub.name AS subject,
            c.class_date,
            c.start_time,
            a.status,
            a.marked_at
        FROM attendance a
        JOIN students s
            ON s.id=a.student_id
        JOIN classes c
            ON c.id=a.class_id
        JOIN subjects sub
            ON sub.id=c.subject_id
        ORDER BY
            c.class_date DESC,
            c.start_time DESC
        """,
        fetch=True
    )

    return jsonify(
        [
            dict(r)
            for r in rows
        ]
    )


# =========================================================
# ADMIN: MANUAL ATTENDANCE OVERRIDE
# =========================================================

@app.route(
    "/api/attendance/override",
    methods=["POST"]
)
@admin_required
def override_attendance():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    try:
        student_id = int(data.get("student_id", 0))
        class_id = int(data.get("class_id", 0))
    except (TypeError, ValueError):
        return jsonify(
            ok=False,
            error="Student ID and class ID must be valid integers."
        ), 400

    if student_id <= 0 or class_id <= 0:
        return jsonify(
            ok=False,
            error="A valid student ID and class ID are required."
        ), 400

    status = data.get("status")
    if not isinstance(status, str) or status.strip() not in ("Present", "Absent"):
        return jsonify(
            ok=False,
            error="Status must be Present or Absent."
        ), 400
    status = status.strip()

    student = q(
        "SELECT id FROM students WHERE id=:id",
        {"id": student_id},
        True,
        True
    )
    class_info = q(
        "SELECT id FROM classes WHERE id=:id",
        {"id": class_id},
        True,
        True
    )

    if not student or not class_info:
        return jsonify(
            ok=False,
            error="Student or class not found."
        ), 404

    try:
        with engine.begin() as conn:
            if status == "Absent":
                conn.execute(
                    text("""
                        DELETE FROM attendance
                        WHERE student_id=:s AND class_id=:c
                    """),
                    {"s": student_id, "c": class_id}
                )
            else:
                conn.execute(
                    text("""
                        INSERT INTO attendance(student_id, class_id, status)
                        VALUES(:s, :c, 'Present')
                        ON CONFLICT(student_id, class_id)
                        DO UPDATE SET status='Present'
                    """),
                    {"s": student_id, "c": class_id}
                )

        return jsonify(ok=True, status=status)

    except Exception:
        app.logger.exception("Attendance override failed")
        return jsonify(
            ok=False,
            error="Attendance could not be updated. Please try again."
        ), 500


# =========================================================
# ADMIN: ATTENDANCE CLEANUP (free up DB storage)
# =========================================================

CLEANUP_RANGES = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30)
}


def find_old_attendance_ids(range_key):

    if range_key not in CLEANUP_RANGES and range_key != "all":
        return None

    rows = q(
        """
        SELECT id, marked_at
        FROM attendance
        """,
        {},
        True
    )

    if range_key == "all":

        return [r["id"] for r in rows]
    cutoff = (
        india_now().replace(tzinfo=None)
        - CLEANUP_RANGES[range_key]
    )

    old_ids = []

    for r in rows:

        try:

            marked = parse_db_datetime(r["marked_at"])

        except (ValueError, TypeError):

            continue

        if marked < cutoff:
            old_ids.append(r["id"])

    return old_ids


@app.route(
    "/api/attendance/cleanup-preview"
)
@admin_required
def attendance_cleanup_preview():

    range_key = request.args.get(
        "older_than", ""
    )

    ids = find_old_attendance_ids(range_key)

    if ids is None:

        return jsonify(
            ok=False,
            error="Invalid time range."
        ), 400

    return jsonify(
        ok=True,
        count=len(ids)
    )


@app.route(
    "/api/attendance/cleanup",
    methods=["POST"]
)
@admin_required
def attendance_cleanup():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    range_key = data.get("older_than", "")
    if not isinstance(range_key, str):
        return jsonify(ok=False, error="Invalid time range."), 400

    ids = find_old_attendance_ids(range_key)

    if ids is None:

        return jsonify(
            ok=False,
            error="Invalid time range."
        ), 400

    try:
        with engine.begin() as conn:
            for attendance_id in ids:
                conn.execute(
                    text("DELETE FROM attendance WHERE id=:id"),
                    {"id": attendance_id}
                )
    except Exception:
        app.logger.exception("Attendance cleanup failed")
        return jsonify(
            ok=False,
            error="Attendance cleanup failed. No records were deleted."
        ), 500

    return jsonify(ok=True, deleted=len(ids))


# =========================================================
# AI INSIGHTS
# Attendance trend forecasting (linear regression) and
# anomaly detection (rate-of-change vs historical average).
# Pure Python, no new dependencies.
# =========================================================

def compute_ai_insights():

    now = india_now().replace(
        tzinfo=None
    )

    rows = q(
        """
        SELECT
            s.id,
            s.roll_no,
            s.name,
            s.department,
            c.id AS class_id,
            c.class_date,
            c.start_time,
            c.duration_minutes,
            a.status
        FROM students s
        LEFT JOIN classes c
            ON 1=1
        LEFT JOIN attendance a
            ON a.student_id = s.id
            AND a.class_id = c.id
        ORDER BY
            s.name,
            c.class_date,
            c.start_time
        """,
        fetch=True
    )

    students = {}

    for r in rows:

        d = dict(r)

        sid = d["id"]

        if sid not in students:

            students[sid] = {
                "id": sid,
                "roll_no": d["roll_no"],
                "name": d["name"],
                "department": d["department"],
                "records": []
            }

        if not d["class_id"]:
            continue

        try:

            start = datetime.strptime(
                f'{str(d["class_date"])[:10]} '
                f'{str(d["start_time"])[:5]}',
                "%Y-%m-%d %H:%M"
            )

            duration = int(
                d["duration_minutes"] or 60
            )

            end = (
                start
                + timedelta(minutes=duration)
            )

        except (TypeError, ValueError):
            continue

        if now < start:
            continue

        is_present = d["status"] == "Present"

        is_completed = is_present or now >= end

        if is_completed:

            students[sid]["records"].append(
                (start.date(), is_present)
            )

    risk_predictions = []

    anomalies = []

    risk_order = {
        "High": 0,
        "Medium": 1,
        "Low": 2
    }

    for student in students.values():

        records = sorted(
            student["records"],
            key=lambda rec: rec[0]
        )

        total = len(records)

        present = sum(
            1 for _, is_present in records
            if is_present
        )

        if total == 0:
            continue

        current_pct = round(
            present / total * 100, 1
        )

        first_date = records[0][0]

        weekly = {}

        for date, is_present in records:

            week_idx = (
                (date - first_date).days // 7
            )

            if week_idx not in weekly:
                weekly[week_idx] = [0, 0]

            weekly[week_idx][1] += 1

            if is_present:
                weekly[week_idx][0] += 1

        week_indices = sorted(weekly.keys())

        x_values = []

        y_values = []

        for wi in week_indices:

            p, t = weekly[wi]

            if t > 0:
                x_values.append(wi)
                y_values.append(p / t * 100)

        slope = linear_regression_slope(
            x_values, y_values
        )

        predicted_pct = None

        if x_values:

            predicted_pct = (
                y_values[-1] + slope * 3
            )

            predicted_pct = max(
                0, min(100, predicted_pct)
            )

            predicted_pct = round(predicted_pct, 1)

        if current_pct < 75:
            risk = "High"
        elif (
            predicted_pct is not None
            and predicted_pct < 75
            and slope < 0
        ):
            risk = "Medium"
        elif slope < -3:
            risk = "Medium"
        else:
            risk = "Low"

        if slope > 1:
            trend = "improving"
        elif slope < -1:
            trend = "declining"
        else:
            trend = "stable"

        risk_predictions.append({
            "id": student["id"],
            "roll_no": student["roll_no"],
            "name": student["name"],
            "current_percentage": current_pct,
            "predicted_percentage": predicted_pct,
            "trend": trend,
            "risk": risk
        })

        cutoff = now.date() - timedelta(days=7)

        recent = [
            is_present for date, is_present in records
            if date >= cutoff
        ]

        older = [
            is_present for date, is_present in records
            if date < cutoff
        ]

        if len(recent) >= 2 and len(older) >= 3:

            recent_rate = (
                sum(recent) / len(recent) * 100
            )

            older_rate = (
                sum(older) / len(older) * 100
            )

            drop = older_rate - recent_rate

            if drop >= 30:

                anomalies.append({
                    "id": student["id"],
                    "roll_no": student["roll_no"],
                    "name": student["name"],
                    "historical_rate": round(older_rate, 1),
                    "recent_rate": round(recent_rate, 1),
                    "drop": round(drop, 1)
                })

    risk_predictions.sort(
        key=lambda r: (
            risk_order[r["risk"]],
            r["current_percentage"]
        )
    )

    anomalies.sort(
        key=lambda a: -a["drop"]
    )

    return risk_predictions, anomalies


@app.route(
    "/api/ai/insights"
)
@admin_required
def ai_insights():

    risk_predictions, anomalies = compute_ai_insights()

    return jsonify(
        ok=True,
        risk_predictions=risk_predictions,
        anomalies=anomalies,
        model_info={
            "trend_model": (
                "Linear regression (least-squares) over "
                "weekly attendance rate"
            ),
            "anomaly_model": (
                "Statistical rate-of-change detection "
                "(last 7 days vs historical average)"
            ),
            "face_model": (
                "OpenCV Haar face detection with OpenCV LBPH recognition"
            )
        }
    )


# =========================================================
# QR CODE ATTENDANCE
# =========================================================

QR_EXPIRY_SECONDS = 300


@app.route(
    "/api/qr/generate",
    methods=["POST"]
)
@admin_required
def generate_qr():

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    try:
        subject_id = int(data.get("subject_id", 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="A valid subject ID is required."), 400

    if subject_id <= 0:
        return jsonify(ok=False, error="A valid subject ID is required."), 400

    status = get_today_status()

    if status["is_holiday"]:

        return jsonify(
            ok=False,
            error=(
                "Attendance is not available "
                "today: "
                + (status["holiday_name"] or "Holiday")
            )
        ), 400

    ensure_today_sessions()

    class_info = q(
        """
        SELECT
            c.id,
            c.class_date,
            c.start_time,
            c.duration_minutes,
            sub.code,
            sub.name AS subject_name
        FROM classes c
        JOIN subjects sub
            ON sub.id = c.subject_id
        WHERE c.subject_id = :sid
            AND c.class_date = :d
        """,
        {
            "sid": subject_id,
            "d": today_string()
        },
        True,
        True
    )

    if not class_info:

        return jsonify(
            ok=False,
            error=(
                "No class is scheduled for "
                "this subject today."
            )
        ), 400

    now = india_now().replace(tzinfo=None)

    class_start = parse_class_start(class_info)

    attendance_close = (
        class_start
        + timedelta(minutes=ATTENDANCE_WINDOW_MINUTES)
    )

    window_error = attendance_window_error(class_info, now)
    if window_error:
        return jsonify(ok=False, error=window_error), 400

    token = secrets.token_urlsafe(24)

    expires_at = min(
        now + timedelta(seconds=QR_EXPIRY_SECONDS),
        attendance_close
    )

    q(
        """
        INSERT INTO qr_tokens(
            class_id,
            subject_id,
            token,
            expires_at
        )
        VALUES(
            :c,
            :s,
            :t,
            :e
        )
        """,
        {
            "c": class_info["id"],
            "s": subject_id,
            "t": token,
            "e": expires_at.isoformat()
        }
    )

    qr_img = qrcode.make(token)

    buffer = io.BytesIO()

    qr_img.save(buffer, format="PNG")

    qr_data_uri = (
        "data:image/png;base64,"
        + base64.b64encode(
            buffer.getvalue()
        ).decode("ascii")
    )

    return jsonify(
        ok=True,
        token=token,
        qr_image=qr_data_uri,
        subject_code=class_info["code"],
        subject_name=class_info["subject_name"],
        expires_in=int(
            (expires_at - now).total_seconds()
        )
    )


@app.route(
    "/api/qr/mark-attendance",
    methods=["POST"]
)
@login_required
def qr_mark_attendance():

    u = current_user()

    if (
        u["role"] != "student"
        or not u["student_id"]
    ):

        return jsonify(
            ok=False,
            error=(
                "Only students can mark "
                "attendance via QR code."
            )
        ), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Invalid request body."), 400

    token_value = data.get("token", "")
    if not isinstance(token_value, str):
        return jsonify(ok=False, error="Invalid QR token."), 400

    token = token_value.strip()

    if not token:

        return jsonify(
            ok=False,
            error="Missing QR code."
        ), 400

    # Face verification is enforced on the server, not merely by browser JS.
    # Consume the proof on this attempt to prevent replaying a successful match.
    verified_student_id = session.pop("face_verified_student_id", None)
    verified_at = session.pop("face_verified_at", None)
    verified_qr_hash = session.pop("face_verified_qr_hash", None)
    expected_qr_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now_epoch = india_now().timestamp()
    if (
        verified_student_id != int(u["student_id"])
        or not isinstance(verified_at, (int, float))
        or now_epoch < verified_at
        or now_epoch - verified_at > 120
        or not isinstance(verified_qr_hash, str)
        or not secrets.compare_digest(verified_qr_hash, expected_qr_hash)
    ):
        return jsonify(
            ok=False,
            error="Face verification is required. Scan the QR code and verify your face again."
        ), 403

    qr_row = q(
        """
        SELECT *
        FROM qr_tokens
        WHERE token = :t
        """,
        {"t": token},
        True,
        True
    )

    if not qr_row:

        return jsonify(
            ok=False,
            error=(
                "Invalid or unrecognized "
                "QR code."
            )
        ), 404

    expires_at = qr_row["expires_at"]

    if isinstance(expires_at, str):

        expires_at = datetime.fromisoformat(
            expires_at
        )

    now = india_now().replace(tzinfo=None)

    if now >= expires_at:

        return jsonify(
            ok=False,
            error=(
                "This QR code has expired. "
                "Ask your teacher to generate "
                "a new one."
            )
        ), 400

    student_id = u["student_id"]
    class_id = qr_row["class_id"]

    student = q(
        """
        SELECT *
        FROM students
        WHERE id=:id
        """,
        {"id": student_id},
        True,
        True
    )

    class_info = q(
        """
        SELECT
            c.*,
            sub.code,
            sub.name AS subject_name
        FROM classes c
        JOIN subjects sub
            ON sub.id=c.subject_id
        WHERE c.id=:id
        """,
        {"id": class_id},
        True,
        True
    )

    if not student or not class_info:

        return jsonify(
            ok=False,
            error="Student or class not found."
        ), 404

    # Validate the actual class window as well as token expiry. This prevents
    # an otherwise-live token from being reused before/after its class.
    if str(class_info["class_date"])[:10] != today_string():
        return jsonify(
            ok=False,
            error="This QR code is not valid for today's class."
        ), 400

    window_error = attendance_window_error(class_info, now)
    if window_error:
        return jsonify(ok=False, error=window_error), 400

    try:

        q(
            """
            INSERT INTO attendance(
                student_id,
                class_id,
                status
            )
            VALUES(
                :s,
                :c,
                'Present'
            )
            """,
            {
                "s": student_id,
                "c": class_id
            }
        )

        return jsonify(
            ok=True,
            already=False,
            message="Attendance recorded.",
            student=student["name"],
            roll_no=student["roll_no"],
            subject=class_info["subject_name"]
        )

    except IntegrityError:

        return jsonify(
            ok=True,
            already=True,
            message=(
                "Attendance already "
                "marked for this class."
            ),
            student=student["name"],
            roll_no=student["roll_no"],
            subject=class_info["subject_name"]
        )
    except Exception:
        app.logger.exception("QR attendance marking failed")
        return jsonify(
            ok=False,
            error="Attendance could not be recorded. Please try again."
        ), 500


# =========================================================
# START
# =========================================================

init_db()


if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(
            os.environ.get(
                "PORT",
                5000
            )
        ),
        debug=False
    )