# Real-Time Face Recognition Attendance System

A Flask-based attendance management web application for managing students, class sessions and attendance through face recognition, manual admin entry and QR-code scanning.

This is a portfolio and learning project demonstrating Python backend development, database integration, authentication, computer-vision integration and deployment.

## Features

### Admin
- Admin authentication and student management
- Student face enrollment
- Subject, class schedule and class-session management
- Manual attendance marking and attendance overrides
- QR-code generation for class attendance
- Attendance history, reports and cleanup tools
- Holiday management

### Student
- Student login and dashboard
- Face-recognition attendance workflow
- QR-code attendance using the authenticated student account
- Attendance history

### Attendance rules
- QR tokens are checked for validity and expiry.
- QR attendance is restricted to the relevant class date and scheduled time window.
- Duplicate attendance is prevented by a database uniqueness constraint on student and class.
- Manual attendance override is restricted to administrators.

## Technology stack

| Area | Technologies |
|---|---|
| Backend | Python, Flask |
| Database | SQLAlchemy, PostgreSQL, SQLite |
| Computer vision | OpenCV Haar face detection, OpenCV LBPH face matching |
| Frontend | HTML, CSS, JavaScript |
| QR workflow | qrcode, jsQR |
| Deployment | Render, Gunicorn |

Python version: **3.11.11** (see `.python-version`).

## How face recognition works

1. The student enrolls face samples through the camera.
2. OpenCV Haar Cascade detects and crops faces.
3. OpenCV LBPH is used to compare a captured face with enrolled samples.
4. The application associates a successful match with the authenticated attendance workflow.

Haar Cascade only detects faces; it does not identify a person. LBPH performs face matching. This is a lightweight CPU-based pipeline, not a deep-learning face-embedding model.

## Security and reliability work

- Admin and student routes use role-based access checks.
- Student registration and associated account creation use a database transaction.
- Passwords are validated before account creation or password updates.
- Logout uses POST with CSRF token validation.
- Sensitive recognition data is restricted to authorized users.
- Attendance and related record deletion use transactions where appropriate.
- API request payloads are validated and unexpected server errors are logged without returning raw exception details.
- Regression tests cover authentication, authorization, request validation, attendance rules and data-integrity behavior.

## Run locally

Use Python 3.11 in a virtual environment.

```bash
python -m venv .venv
```

Activate the environment, then install dependencies:

```bash
pip install -r requirements.txt
```

Set the required environment variables before starting the application:

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Flask session signing key; use a long random value |
| `ADMIN_USER` | Initial administrator username |
| `ADMIN_PASSWORD` | Initial administrator password; use a strong unique password |
| `DATABASE_URL` | Database connection string; PostgreSQL is recommended for hosted deployment |

Start the development server:

```bash
flask --app app run
```

Open the local URL printed by Flask. Camera access in browsers generally requires HTTPS, except on localhost.

## Run regression tests

The repository includes a GitHub Actions workflow for the security regression suite. To run the tests locally after installing the dependencies:

```bash
python -m unittest discover -s tests -v
```

The CI workflow stubs the face engine so the API regression tests do not need to load the full computer-vision models.

## Deploy to Render

The repository includes a `render.yaml` blueprint.

1. Create a PostgreSQL database (for example, using Neon).
2. Create a Render web service connected to this repository.
3. Configure `SECRET_KEY`, `ADMIN_USER`, `ADMIN_PASSWORD` and `DATABASE_URL`.
4. Use the configured build command: `pip install -r requirements.txt`.
5. Use the configured start command: `gunicorn app:app`.
6. Verify login, student enrollment, QR attendance and reports after deployment.

Never commit real credentials, production database URLs, student face data or other personal data to Git.

## Known limitations

- Face matching accuracy depends on camera quality, lighting, enrollment samples and the LBPH threshold.
- The application does not implement liveness detection or anti-spoofing. A face match alone should not be treated as strong biometric identity verification.
- Face samples from a different recognition implementation may not be compatible; students may need to enroll again after changing the recognition pipeline.
- This is a demonstration/portfolio project. Evaluate privacy, consent, security, accuracy and operational requirements before any real-world institutional use.

## Repository

Source code and issue tracking: [GitHub repository](https://github.com/pavankumarpunugu/real-time-face-attendance)
