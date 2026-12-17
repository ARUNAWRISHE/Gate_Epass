import io
import os
import sys
from datetime import date, timedelta

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

os.environ.setdefault("FLASK_ENV", "development")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-gate-epass-suite-32chars")
os.environ.setdefault("ADMIN_PASSWORD", "admin-test-pass")
os.environ.setdefault("AO_PASSWORD", "ao-test-pass")
os.environ.setdefault("PRINCIPAL_PASSWORD", "principal-test-pass")
os.environ.setdefault("SECURITY_PASSWORD", "security-test-pass")

import app as gate_app  # noqa: E402


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test_gate_epass.db"
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()

    gate_app.app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{db_path}",
        UPLOAD_FOLDER=str(upload_dir),
    )

    with gate_app.app.app_context():
        gate_app.db.drop_all()
        gate_app.db.create_all()

    with gate_app.app.test_client() as test_client:
        yield test_client

    with gate_app.app.app_context():
        gate_app.db.session.remove()
        gate_app.db.drop_all()


def _login(client, role, password, department=None):
    payload = {"role": role, "password": password}
    if department:
        payload["department"] = department
    resp = client.post("/login", json=payload)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["token"]


def _auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def test_health_endpoint(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_protected_routes_require_authentication(client):
    assert client.get("/api/stats").status_code == 401
    assert client.get("/api/hods").status_code == 401
    assert client.get("/all-requests").status_code == 401
    assert client.post("/verify-otp", json={"otp": "1234"}).status_code == 401
    assert client.post("/forgot-password", json={"email": "x@y.com"}).status_code == 401


def test_role_based_access_control(client):
    ao_token = _login(client, "ao", "ao-test-pass")
    sec_token = _login(client, "security", "security-test-pass")

    # AO cannot manage HODs (admin only) or verify gate OTPs (security/admin)
    assert (
        client.get("/api/hods", headers=_auth_header(ao_token)).status_code == 403
    )
    assert (
        client.post(
            "/verify-otp", json={"otp": "1234"}, headers=_auth_header(ao_token)
        ).status_code
        == 403
    )
    # Security cannot list all requests
    assert (
        client.get("/all-requests", headers=_auth_header(sec_token)).status_code
        == 403
    )


def test_hod_crud_and_login_flow(client):
    admin_token = _login(client, "admin", "admin-test-pass")

    # Create HOD
    create_resp = client.post(
        "/api/create-hod",
        json={
            "name": "Dr. Priya",
            "email": "priya@kgkite.ac.in",
            "department": "CSE",
            "password": "securePassword1",
        },
        headers=_auth_header(admin_token),
    )
    assert create_resp.status_code == 201
    hod_id = create_resp.get_json()["id"]

    # Duplicate email rejected
    dup_resp = client.post(
        "/api/create-hod",
        json={
            "name": "Dr. Duplicate",
            "email": "priya@kgkite.ac.in",
            "department": "IT",
            "password": "securePassword2",
        },
        headers=_auth_header(admin_token),
    )
    assert dup_resp.status_code == 409

    # HOD login works
    hod_token = _login(client, "hod", "securePassword1", department="CSE")
    assert hod_token

    # Update HOD without overwriting password
    upd_resp = client.put(
        f"/api/update-hod/{hod_id}",
        json={"name": "Dr. Priya K", "password": ""},
        headers=_auth_header(admin_token),
    )
    assert upd_resp.status_code == 200
    _login(client, "hod", "securePassword1", department="CSE")


def test_request_lifecycle_approval_and_gate_checkin(client, monkeypatch):
    admin_token = _login(client, "admin", "admin-test-pass")
    hod_res = client.post(
        "/api/create-hod",
        json={
            "name": "HOD AI",
            "email": "hod.ai@kgkite.ac.in",
            "department": "AI&DS",
            "password": "hodPassword1",
        },
        headers=_auth_header(admin_token),
    )
    hod_id = hod_res.get_json()["id"]
    hod_token = _login(client, "hod", "hodPassword1", department="AI&DS")

    # Reject invalid image extension
    bad_upload = client.post(
        "/create-hod-request",
        data={
            "name": "Coordinator",
            "event_name": "Tech Talk",
            "event_date": (date.today() + timedelta(days=2)).isoformat(),
            "time_in": "00:01",
            "time_out": "23:59",
            "guest_name": "Ada Lovelace",
            "company_detail": "Analytical Corp",
            "purpose": "Keynote",
            "guest_email": "ada@example.com",
            "guest_phone": "9876543210",
            "hod_id": str(hod_id),
            "approvalLetter": (io.BytesIO(b"%PDF-1.4"), "approval.pdf"),
            "appreciation_letter": (io.BytesIO(b"%PDF-1.4"), "thanks.pdf"),
            "image": (io.BytesIO(b"not-an-image"), "malware.exe"),
        },
        content_type="multipart/form-data",
        headers=_auth_header(hod_token),
    )
    assert bad_upload.status_code == 400

    # Valid HOD request creation
    good_upload = client.post(
        "/create-hod-request",
        data={
            "name": "Coordinator",
            "event_name": "Tech Talk",
            "event_date": (date.today() + timedelta(days=2)).isoformat(),
            "time_in": "00:01",
            "time_out": "23:59",
            "guest_name": "Ada Lovelace",
            "company_detail": "Analytical Corp",
            "purpose": "Keynote",
            "guest_email": "ada@example.com",
            "guest_phone": "9876543210",
            "hod_id": str(hod_id),
            "approvalLetter": (io.BytesIO(b"%PDF-1.4"), "../approval.pdf"),
            "appreciation_letter": (io.BytesIO(b"%PDF-1.4"), "thanks.pdf"),
            "image": (io.BytesIO(b"pngbytes"), "guest.png"),
        },
        content_type="multipart/form-data",
        headers=_auth_header(hod_token),
    )
    assert good_upload.status_code == 201
    req_id = good_upload.get_json()["request_id"]
    assert req_id == "AI1"

    # Principal approves -> AO accepts
    principal_token = _login(client, "principal", "principal-test-pass")
    p_resp = client.put(
        f"/principal-requests/{req_id}",
        json={"status": "Principal Approved"},
        headers=_auth_header(principal_token),
    )
    assert p_resp.status_code == 200

    monkeypatch.setattr(gate_app, "send_otp_email", lambda *args, **kwargs: True)
    monkeypatch.setattr(gate_app, "send_thankyou_email", lambda *args, **kwargs: True)

    ao_token = _login(client, "ao", "ao-test-pass")
    ao_resp = client.put(
        f"/requests/{req_id}",
        json={"status": "Accepted"},
        headers=_auth_header(ao_token),
    )
    assert ao_resp.status_code == 200

    # Fetch OTP from all-requests
    all_resp = client.get(
        "/all-requests?future_events_only=true",
        headers=_auth_header(ao_token),
    )
    assert all_resp.status_code == 200
    items = all_resp.get_json()["requests"]
    assert len(items) == 1
    otp = items[0]["otp"]
    assert otp and otp != "Not Approved"

    # Security verifies OTP and checks guest in & out
    sec_token = _login(client, "security", "security-test-pass")
    verify_resp = client.post(
        "/verify-otp", json={"otp": otp}, headers=_auth_header(sec_token)
    )
    assert verify_resp.status_code == 200
    assert verify_resp.get_json()["request"]["guest_name"] == "Ada Lovelace"

    in_resp = client.post(
        "/update-time",
        json={"otp": otp, "action": "arrived"},
        headers=_auth_header(sec_token),
    )
    assert in_resp.status_code == 200

    out_resp = client.post(
        "/update-time",
        json={"otp": otp, "action": "left"},
        headers=_auth_header(sec_token),
    )
    assert out_resp.status_code == 200


def test_ao_request_and_csv_export_sanitization(client):
    ao_token = _login(client, "ao", "ao-test-pass")
    resp = client.post(
        "/create-ao-request",
        data={
            "event_name": "=CMD|' /C calc'!A0",
            "event_date": date.today().isoformat(),
            "time_in": "10:00 AM",
            "time_out": "04:00 PM",
            "guest_name": "Alan Turing",
            "company_detail": "Bletchley",
            "purpose": "Workshop",
            "guest_email": "alan@example.com",
            "guest_phone": "9998887776",
            "accompanyPersons[]": ["Joan Clarke,9998887775"],
        },
        headers=_auth_header(ao_token),
    )
    assert resp.status_code == 201
    assert resp.get_json()["requestId"] == "AO1"

    export_resp = client.get("/export-requests", headers=_auth_header(ao_token))
    assert export_resp.status_code == 200
    csv_text = export_resp.get_data(as_text=True)
    assert "'=CMD|' /C calc'!A0" in csv_text
