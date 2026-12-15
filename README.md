# Real-Time Face Recognition Attendance System

Flask-based attendance management application with server-side face detection and recognition.

## Main features

- Admin and student login
- Student registration and dashboards
- Face enrollment using camera images
- Server-side face detection with MTCNN
- Face matching using OpenCV LBPH
- QR-code scanning and QR-based attendance flow
- Subject and class/session management
- Attendance history and reports
- SQLAlchemy database access
- PostgreSQL deployment support and SQLite fallback

## Technology stack

- Python, Flask, SQLAlchemy
- MTCNN for face detection
- OpenCV-contrib (LBPH) for face matching
- PostgreSQL / SQLite
- HTML, CSS, JavaScript
- qrcode for QR generation
- jsQR for browser-side QR scanning
- Gunicorn for production serving

## Deployment on Render

This repository includes `render.yaml` for the Flask web service.

1. Create a PostgreSQL database with a provider such as Neon.
2. Copy its PostgreSQL connection string.
3. Create a Render Web Service from this GitHub repository.
4. Set these environment variables in Render:
   - `SECRET_KEY`: a long random secret
   - `ADMIN_USER`: desired admin username
   - `ADMIN_PASSWORD`: a strong admin password
   - `DATABASE_URL`: the Neon PostgreSQL connection string
5. Deploy the service.

The included `.python-version` selects Python 3.11.11. The build command installs `requirements.txt`, and Gunicorn starts `app:app`.

## Important face-recognition details

MTCNN detects and crops faces; it does not identify a person's identity. OpenCV's LBPH face recognizer performs the matching against enrolled face samples.

Existing face samples created by the earlier browser-based face-api.js implementation are not compatible with the OpenCV LBPH format. Students must be enrolled again using the updated application.

The LBPH threshold is an initial setting and must be evaluated with real camera images, lighting conditions, and different devices. This project does not implement liveness detection or anti-spoofing and should be treated as a demonstration project, not a secure production biometric system.

## Camera access

The browser camera requires HTTPS. Use the HTTPS URL provided by the hosting platform.

## Local development

Local setup is optional. Install dependencies from `requirements.txt` and run `flask --app app run` in a Python 3.11 environment.
