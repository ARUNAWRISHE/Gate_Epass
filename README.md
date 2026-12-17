# Gate E-Pass Management System

A role-based campus guest and event gate e-pass platform built with **Flask + SQLAlchemy** on the backend and **React** on the frontend.

## Architecture

- **Backend (`backend/app.py`)**: REST API using Flask, Flask-SQLAlchemy, Flask-Migrate, Flask-CORS, PyJWT authentication, QR code generation, and SMTP email notifications.
- **Frontend (`frontend/`)**: React SPA with role-based routes for **HOD**, **Principal / Director**, **AO**, **Admin**, and **Security** (including camera QR code scanning).

## Roles & Workflow

1. **HOD** creates an event guest request with approval letter, appreciation letter, and guest photo.
2. **Principal / Director** reviews and approves or requests changes (`Principal Approved` / `Remarks by Principal`).
3. **AO** performs final approval (`Accepted` / `Rejected`) or creates direct AO requests. On acceptance, a unique OTP and QR code are generated and emailed to the guest.
4. **Security** scans/verifies the guest QR/OTP at the gate and logs check-in (`arrived`) and check-out (`left`), triggering the thank-you email on exit.
5. **Admin** manages HOD accounts, views statistics, and audits past requests.

## Setup

### Backend

```bash
cd backend
python -m venv venv
# Windows: venv\Scripts\activate
# Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your SECRET_KEY, role passwords, and SMTP settings
python app.py
```

The backend runs on `http://127.0.0.1:5001` by default.

### Frontend

```bash
cd frontend
npm install
npm run client
```

The frontend runs on `http://localhost:3000`. Set `REACT_APP_API_URL` if the backend runs on another origin.

## Testing

```bash
cd backend
pytest -v
```
