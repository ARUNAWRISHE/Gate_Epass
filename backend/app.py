import csv
import logging
import os
import re
import secrets
import smtplib
from datetime import date, datetime, timedelta, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from functools import wraps
from io import StringIO

import jwt
import qrcode
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory, session
from flask_cors import CORS
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

load_dotenv()

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = Flask(__name__)

# CORS Configuration - Allow configured frontend origins
_default_origins = [
    os.getenv("FRONTEND_URL", "http://localhost:3000"),
    os.getenv("FRONTEND_URL_ALT", "http://127.0.0.1:3000"),
    "https://gate-e-pass.vercel.app",
]
_extra_origins = [
    o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
]
allowed_origins = list(dict.fromkeys([o.rstrip("/") for o in (_default_origins + _extra_origins) if o]))

CORS(
    app,
    resources={
        r"/*": {
            "origins": allowed_origins,
            "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            "allow_headers": ["Content-Type", "Authorization"],
            "supports_credentials": True,
        }
    },
)

# Flask & JWT Configuration
_configured_secret = os.getenv("SECRET_KEY", "").strip()
_is_production = os.getenv("FLASK_ENV", "development").lower() == "production"
if not _configured_secret or _configured_secret in {
    "your-secret-key-change-in-production",
    "replace-with-a-long-random-secret-key",
}:
    if _is_production:
        raise RuntimeError("SECRET_KEY must be set to a strong secret in production.")
    _configured_secret = secrets.token_hex(32)
    logger.warning(
        "SECRET_KEY is missing or using a placeholder; generated an ephemeral development key."
    )

app.config["SECRET_KEY"] = _configured_secret
app.config["JWT_SECRET_KEY"] = _configured_secret
app.config["JWT_ALGORITHM"] = "HS256"
app.config["JWT_EXPIRATION_HOURS"] = int(os.getenv("JWT_EXPIRATION_HOURS", "24"))

# Database & Upload Configuration
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", "sqlite:///mysql.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = os.getenv(
    "UPLOAD_FOLDER", os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB upload cap

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png"}
DOCUMENT_EXTENSIONS = {"pdf", "jpg", "jpeg", "png"}
ALLOWED_SORT_FIELDS = {
    "created_time",
    "event_date",
    "status",
    "department",
    "name",
    "event_name",
    "id",
}
ALLOWED_PRINCIPAL_STATUSES = {
    "Pending",
    "Principal Approved",
    "Accepted",
    "Rejected",
    "Request Recreate",
    "Remarks by Principal",
}
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STATIC_ROLES = ("ao", "principal", "director", "admin", "security")

db = SQLAlchemy(app)
migrate = Migrate(app, db)


# ============================================
# AUTHENTICATION & VALIDATION HELPERS
# ============================================


def _ensure_upload_folder():
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)


def _allowed_extension(filename, allowed):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in allowed


def _get_role_password(role):
    env_key = f"{role.upper()}_PASSWORD"
    configured = os.getenv(env_key)
    if configured:
        return configured
    if _is_production:
        return None
    return os.getenv("DEV_DEFAULT_PASSWORD", "123")


def _parse_event_date(date_str):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(date_str).strip(), fmt).date()
        except ValueError:
            continue
    return None


def _parse_time_str(time_str):
    if not time_str:
        return None
    cleaned = str(time_str).strip()
    for fmt in ("%I:%M %p", "%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    return None


def _sanitize_csv_cell(value):
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def generate_token(user_data):
    """Generate a signed JWT token for an authenticated user."""
    now = datetime.now(timezone.utc)
    payload = {
        "user_id": user_data.get("id"),
        "role": user_data.get("role"),
        "name": user_data.get("name"),
        "department": user_data.get("department"),
        "iat": now,
        "exp": now + timedelta(hours=app.config["JWT_EXPIRATION_HOURS"]),
    }
    return jwt.encode(
        payload, app.config["JWT_SECRET_KEY"], algorithm=app.config["JWT_ALGORITHM"]
    )


def verify_token(token):
    """Verify a JWT token and return decoded claims or None."""
    try:
        return jwt.decode(
            token,
            app.config["JWT_SECRET_KEY"],
            algorithms=[app.config["JWT_ALGORITHM"]],
        )
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


def _extract_bearer_token():
    auth_header = request.headers.get("Authorization", "")
    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


def token_required(f):
    """Decorator to protect routes that require a valid JWT."""

    @wraps(f)
    def decorated(*args, **kwargs):
        token = _extract_bearer_token()
        if not token:
            return jsonify({"error": "Authentication token is missing or invalid"}), 401

        user_data = verify_token(token)
        if not user_data:
            return jsonify({"error": "Invalid or expired token"}), 401

        request.user_data = user_data
        return f(*args, **kwargs)

    return decorated


def role_required(allowed_roles):
    """Decorator to enforce authentication and role membership."""

    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            token = _extract_bearer_token()
            if not token:
                return (
                    jsonify({"error": "Authentication token is missing or invalid"}),
                    401,
                )

            user_data = verify_token(token)
            if not user_data:
                return jsonify({"error": "Invalid or expired token"}), 401

            if user_data.get("role") not in allowed_roles:
                return jsonify({"error": "Insufficient permissions"}), 403

            request.user_data = user_data
            return f(*args, **kwargs)

        return decorated

    return decorator


# ============================================
# DATABASE MODELS
# ============================================


class HOD(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(100), unique=True, nullable=False)
    department = db.Column(db.String(50), nullable=False)
    password = db.Column(db.String(255), nullable=False)


class Request(db.Model):
    id = db.Column(db.String(50), primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    department = db.Column(db.String(50), nullable=False)
    event_name = db.Column(db.String(200), nullable=False)
    event_date = db.Column(db.String(50), nullable=False)
    time_in = db.Column(db.String(50), nullable=False)
    time_out = db.Column(db.String(50), nullable=False)
    guest_name = db.Column(db.String(100), nullable=False)
    company_detail = db.Column(db.String(200), nullable=False)
    purpose = db.Column(db.String(300), nullable=False)
    guest_email = db.Column(db.String(100), nullable=False)
    guest_phone = db.Column(db.String(20), nullable=False)
    approval_letter = db.Column(db.String(300), nullable=False)
    image = db.Column(db.String(300), nullable=True)
    created_time = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    status = db.Column(db.String(20), default="Pending")
    approved_time = db.Column(db.String(50), default="Not Approved")
    staff_id = db.Column(db.Integer, nullable=True)
    otp = db.Column(db.String(50), nullable=True, default="Not Approved")
    Actual_intime = db.Column(db.String(50), nullable=True, default="Not Arrived")
    Actual_outtime = db.Column(db.String(50), nullable=True, default="Not Arrived")
    remarks = db.Column(db.String(300), nullable=True, default="Not Added")
    mail_status = db.Column(db.String(50), nullable=True, default="Not Sent")
    appreciation_letter = db.Column(db.String(300))


class AccompanyPerson(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.String(50), db.ForeignKey("request.id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(15), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class TransportRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    mode_of_transport = db.Column(db.String(10), nullable=False)
    vehicle_type = db.Column(db.String(20), nullable=True)
    vehicle_number = db.Column(db.String(20), nullable=True)


# ============================================
# HEALTH & STATS ROUTES
# ============================================


@app.route("/api/health", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "service": "gate-epass-backend"}), 200


@app.route("/api/stats", methods=["GET"])
@role_required(["admin", "ao", "principal", "director", "hod"])
def get_request_stats():
    try:
        total_requests = Request.query.count()
        pending_requests = Request.query.filter_by(status="Pending").count()
        approved_requests = Request.query.filter_by(status="Accepted").count()
        return (
            jsonify(
                {
                    "total_requests": total_requests,
                    "pending_requests": pending_requests,
                    "approved_requests": approved_requests,
                }
            ),
            200,
        )
    except Exception:
        logger.exception("Error computing request stats")
        return jsonify({"error": "Failed to fetch statistics"}), 500


# ============================================
# HOD MANAGEMENT ROUTES (ADMIN ONLY)
# ============================================


@app.route("/api/hods", methods=["GET"])
@role_required(["admin"])
def get_hods():
    try:
        hods = HOD.query.all()
        return (
            jsonify(
                [
                    {
                        "id": hod.id,
                        "name": hod.name,
                        "email": hod.email,
                        "department": hod.department,
                    }
                    for hod in hods
                ]
            ),
            200,
        )
    except Exception:
        logger.exception("Error listing HODs")
        return jsonify({"error": "Failed to fetch HOD records"}), 500


@app.route("/api/create-hod", methods=["POST"])
@role_required(["admin"])
def create_hod():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    department = (data.get("department") or "").strip()
    password = data.get("password") or ""

    if not name or not email or not department or not password:
        return jsonify({"error": "name, email, department, and password are required"}), 400
    if not EMAIL_REGEX.match(email):
        return jsonify({"error": "Invalid email format"}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters"}), 400
    if HOD.query.filter_by(email=email).first():
        return jsonify({"error": "An HOD with this email already exists"}), 409

    try:
        new_hod = HOD(
            name=name,
            email=email,
            department=department,
            password=generate_password_hash(password),
        )
        db.session.add(new_hod)
        db.session.commit()
        return jsonify({"message": "HOD added successfully!", "id": new_hod.id}), 201
    except Exception:
        db.session.rollback()
        logger.exception("Error creating HOD")
        return jsonify({"error": "Failed to create HOD"}), 500


@app.route("/api/update-hod/<int:hod_id>", methods=["PUT"])
@role_required(["admin"])
def update_hod(hod_id):
    data = request.get_json(silent=True) or {}
    try:
        hod = db.session.get(HOD, hod_id)
        if not hod:
            return jsonify({"error": "HOD not found"}), 404

        if "name" in data and data["name"]:
            hod.name = str(data["name"]).strip()
        if "department" in data and data["department"]:
            hod.department = str(data["department"]).strip()
        if "email" in data and data["email"]:
            new_email = str(data["email"]).strip().lower()
            if not EMAIL_REGEX.match(new_email):
                return jsonify({"error": "Invalid email format"}), 400
            existing = HOD.query.filter(HOD.email == new_email, HOD.id != hod_id).first()
            if existing:
                return jsonify({"error": "Email already in use by another HOD"}), 409
            hod.email = new_email
        if data.get("password"):
            if len(str(data["password"])) < 6:
                return jsonify({"error": "Password must be at least 6 characters"}), 400
            hod.password = generate_password_hash(str(data["password"]))

        db.session.commit()
        return jsonify({"message": "HOD updated successfully!"}), 200
    except Exception:
        db.session.rollback()
        logger.exception("Error updating HOD")
        return jsonify({"error": "Failed to update HOD"}), 500


@app.route("/api/delete-hod/<int:hod_id>", methods=["DELETE"])
@role_required(["admin"])
def delete_hod(hod_id):
    try:
        hod = db.session.get(HOD, hod_id)
        if not hod:
            return jsonify({"error": "HOD not found"}), 404

        db.session.delete(hod)
        db.session.commit()
        return jsonify({"message": "HOD deleted successfully!"}), 200
    except Exception:
        db.session.rollback()
        logger.exception("Error deleting HOD")
        return jsonify({"error": "Failed to delete HOD"}), 500


# ============================================
# AUTHENTICATION ROUTES
# ============================================


@app.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    role = (data.get("role") or "").strip().lower()
    password = data.get("password") or ""

    if not role or not password:
        return jsonify({"error": "Role and password are required"}), 400

    if role == "hod":
        department = (data.get("department") or "").strip()
        if not department:
            return jsonify({"error": "Department is required for HOD login"}), 400
        hod = HOD.query.filter_by(department=department).first()
        if hod and check_password_hash(hod.password, password):
            user_data = {
                "id": hod.id,
                "name": hod.name,
                "department": hod.department,
                "role": "hod",
            }
            token = generate_token(user_data)
            return jsonify(
                {"message": "Login successful", "user": user_data, "token": token}
            )
        return jsonify({"error": "Invalid HOD credentials"}), 401

    if role in STATIC_ROLES:
        expected_password = _get_role_password(role)
        if not expected_password:
            return (
                jsonify({"error": f"{role.upper()} password is not configured on server"}),
                503,
            )
        if secrets.compare_digest(str(password), str(expected_password)):
            user_data = {
                "id": 1,
                "name": role.upper() if role == "ao" else role.capitalize(),
                "role": role,
            }
            token = generate_token(user_data)
            return jsonify(
                {
                    "message": f"{user_data['name']} login successful",
                    "user": user_data,
                    "token": token,
                }
            )
        return jsonify({"error": f"Invalid {role.capitalize()} credentials"}), 401

    return jsonify({"error": "Invalid role"}), 400


@app.route("/forgot-password", methods=["POST"])
@role_required(["admin"])
def forgot_password():
    """Admin-only password reset endpoint for HOD accounts."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    new_password = data.get("newPassword") or data.get("new_password")

    if not email:
        return jsonify({"error": "Email is required"}), 400

    hod = HOD.query.filter_by(email=email).first()
    if not hod:
        return jsonify({"error": "Email not found"}), 404

    if not new_password:
        return jsonify({"success": True, "message": "Email verified. Enter a new password."})

    if len(str(new_password)) < 6:
        return jsonify({"error": "Password must be at least 6 characters"}), 400

    hod.password = generate_password_hash(str(new_password))
    db.session.commit()
    return jsonify({"success": True, "message": "Password updated successfully!"})


# ============================================
# REQUEST CREATION & MANAGEMENT ROUTES
# ============================================


def _next_request_id(prefix):
    all_requests = Request.query.filter(Request.id.startswith(prefix)).all()
    existing_numbers = []
    for req in all_requests:
        suffix = req.id[len(prefix) :]
        if suffix.isdigit():
            existing_numbers.append(int(suffix))
    next_number = max(existing_numbers) + 1 if existing_numbers else 1
    new_id = f"{prefix}{next_number}"
    while db.session.get(Request, new_id):
        next_number += 1
        new_id = f"{prefix}{next_number}"
    return new_id


@app.route("/create-hod-request", methods=["POST"])
@role_required(["hod"])
def create_hod_request():
    try:
        _ensure_upload_folder()

        if "approvalLetter" not in request.files:
            return jsonify({"error": "Approval letter is required"}), 400
        if "appreciation_letter" not in request.files:
            return jsonify({"error": "Appreciation letter is required"}), 400
        if "image" not in request.files:
            return jsonify({"error": "Guest image is required"}), 400

        approval_letter = request.files["approvalLetter"]
        appreciation_letter = request.files["appreciation_letter"]
        guest_image = request.files["image"]

        if not _allowed_extension(guest_image.filename or "", IMAGE_EXTENSIONS):
            return (
                jsonify(
                    {"error": "Invalid image file type. Only .jpg, .jpeg, .png are allowed"}
                ),
                400,
            )
        if not _allowed_extension(approval_letter.filename or "", DOCUMENT_EXTENSIONS):
            return (
                jsonify(
                    {"error": "Invalid approval letter type. Allowed: pdf, jpg, jpeg, png"}
                ),
                400,
            )
        if not _allowed_extension(appreciation_letter.filename or "", DOCUMENT_EXTENSIONS):
            return (
                jsonify(
                    {
                        "error": "Invalid appreciation letter type. Allowed: pdf, jpg, jpeg, png"
                    }
                ),
                400,
            )

        required_fields = (
            "name",
            "event_name",
            "event_date",
            "time_in",
            "time_out",
            "guest_name",
            "company_detail",
            "purpose",
            "guest_email",
            "guest_phone",
        )
        missing = [f for f in required_fields if not (request.form.get(f) or "").strip()]
        if missing:
            return (
                jsonify({"error": f"Missing required fields: {', '.join(missing)}"}),
                400,
            )

        hod_id = request.form.get("hod_id") or request.user_data.get("user_id")
        try:
            hod_id_int = int(hod_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid hod_id"}), 400

        if hod_id_int != request.user_data.get("user_id"):
            return jsonify({"error": "Cannot create request for another HOD"}), 403

        hod = db.session.get(HOD, hod_id_int)
        if not hod:
            return jsonify({"error": "HOD record not found"}), 404

        ts = int(datetime.now(timezone.utc).timestamp() * 1000)
        guest_image_filename = f"guest_{ts}_{secure_filename(guest_image.filename)}"
        approval_letter_filename = (
            f"approval_{ts}_{secure_filename(approval_letter.filename)}"
        )
        appreciation_letter_filename = (
            f"appreciation_{ts}_{secure_filename(appreciation_letter.filename)}"
        )

        guest_image.save(os.path.join(app.config["UPLOAD_FOLDER"], guest_image_filename))
        approval_letter.save(
            os.path.join(app.config["UPLOAD_FOLDER"], approval_letter_filename)
        )
        appreciation_letter.save(
            os.path.join(app.config["UPLOAD_FOLDER"], appreciation_letter_filename)
        )

        department = hod.department
        department_prefix = re.sub(r"[^a-zA-Z]", "", department)[:2].upper() or "RQ"
        new_id = _next_request_id(department_prefix)

        new_request = Request(
            id=new_id,
            name=request.form.get("name").strip(),
            department=department,
            event_name=request.form.get("event_name").strip(),
            event_date=request.form.get("event_date").strip(),
            time_in=request.form.get("time_in").strip(),
            time_out=request.form.get("time_out").strip(),
            guest_name=request.form.get("guest_name").strip(),
            company_detail=request.form.get("company_detail").strip(),
            purpose=request.form.get("purpose").strip(),
            guest_email=request.form.get("guest_email").strip(),
            guest_phone=request.form.get("guest_phone").strip(),
            approval_letter=approval_letter_filename,
            appreciation_letter=appreciation_letter_filename,
            image=guest_image_filename,
            staff_id=hod_id_int,
        )

        db.session.add(new_request)
        db.session.commit()

        return (
            jsonify({"message": "HOD request created successfully", "request_id": new_id}),
            201,
        )
    except Exception:
        db.session.rollback()
        logger.exception("Error creating HOD request")
        return jsonify({"error": "Failed to create HOD request"}), 500


@app.route("/get-department", methods=["GET"])
@token_required
def get_department():
    department = request.user_data.get("department") or session.get("department")
    if department:
        return jsonify({"department": department}), 200
    return jsonify({"error": "Department not found"}), 404


def _parse_accompany_persons(raw_items):
    parsed = []
    for item in raw_items:
        if isinstance(item, dict):
            name = (item.get("name") or "").strip()
            phone = (item.get("phone") or "").strip()
        elif isinstance(item, str) and "," in item:
            name, phone = (part.strip() for part in item.split(",", 1))
        else:
            continue
        if name and phone:
            parsed.append((name, phone))
    return parsed


@app.route("/create-ao-request", methods=["POST"])
@role_required(["ao"])
def create_ao_request():
    try:
        data = request.form
        required_fields = (
            "event_name",
            "event_date",
            "time_in",
            "time_out",
            "guest_name",
            "company_detail",
            "purpose",
            "guest_email",
            "guest_phone",
        )
        missing = [f for f in required_fields if not (data.get(f) or "").strip()]
        if missing:
            return (
                jsonify({"error": f"Missing required fields: {', '.join(missing)}"}),
                400,
            )

        new_id = _next_request_id("AO")
        new_request = Request(
            id=new_id,
            name="AO",
            department="AO Request",
            event_name=data.get("event_name").strip(),
            event_date=data.get("event_date").strip(),
            time_in=data.get("time_in").strip(),
            time_out=data.get("time_out").strip(),
            guest_name=data.get("guest_name").strip(),
            company_detail=data.get("company_detail").strip(),
            purpose=data.get("purpose").strip(),
            guest_email=data.get("guest_email").strip(),
            guest_phone=data.get("guest_phone").strip(),
            approval_letter="AO Request",
            staff_id=None,
            status="Approved",
        )

        db.session.add(new_request)

        raw_accompany = data.getlist("accompanyPersons[]") or data.getlist("accompanyPersons")
        for name, phone in _parse_accompany_persons(raw_accompany):
            db.session.add(
                AccompanyPerson(request_id=new_request.id, name=name, phone=phone)
            )

        db.session.commit()
        return (
            jsonify(
                {"message": "Request created successfully.", "requestId": new_request.id}
            ),
            201,
        )
    except Exception:
        db.session.rollback()
        logger.exception("Error creating AO request")
        return jsonify({"error": "Failed to create AO request"}), 500


@app.route("/requests/<int:hod_id>", methods=["GET"])
@role_required(["hod", "admin"])
def get_requests(hod_id):
    try:
        if request.user_data.get("role") == "hod" and request.user_data.get("user_id") != hod_id:
            return jsonify({"error": "Access denied for requested HOD"}), 403

        staff = db.session.get(HOD, hod_id)
        if not staff:
            return jsonify({"error": "Staff not found"}), 404

        requests = (
            Request.query.filter_by(staff_id=hod_id)
            .order_by(Request.created_time.desc())
            .all()
        )

        response_data = [
            {
                "id": r.id,
                "event_name": r.event_name,
                "guest_name": r.guest_name,
                "event_date": r.event_date,
                "created_time": (
                    r.created_time.strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(r.created_time, datetime)
                    else r.created_time
                ),
                "status": r.status,
                "approved_time": r.approved_time,
                "remarks": r.remarks,
            }
            for r in requests
        ]

        return jsonify(response_data), 200
    except Exception:
        logger.exception("Error fetching HOD requests")
        return jsonify({"error": "Failed to fetch requests"}), 500


@app.route("/uploads/<filename>", methods=["GET"])
def get_upload(filename):
    safe_name = secure_filename(filename)
    if not safe_name:
        return jsonify({"error": "Invalid filename"}), 400
    file_path = os.path.join(app.config["UPLOAD_FOLDER"], safe_name)
    if not os.path.isfile(file_path):
        # Fallback for legacy filenames containing spaces before sanitization was added
        basename = os.path.basename(filename)
        legacy_path = os.path.join(app.config["UPLOAD_FOLDER"], basename)
        if basename != filename or not os.path.isfile(legacy_path):
            return jsonify({"error": "File not found"}), 404
        safe_name = basename
    return send_from_directory(app.config["UPLOAD_FOLDER"], safe_name)


@app.route("/all-requests", methods=["GET"])
@role_required(["ao", "principal", "director", "admin"])
def get_all_requests():
    try:
        status_filter = request.args.get("status")
        department_filter = request.args.get("department")
        search_query = request.args.get("search")
        sort_by = request.args.get("sort_by", "created_time")
        sort_order = request.args.get("sort_order", "desc")
        future_events_only = (
            request.args.get("future_events_only", "false").lower() == "true"
        )

        if sort_by not in ALLOWED_SORT_FIELDS:
            return jsonify({"error": f"Invalid sort field: {sort_by}"}), 400

        query = Request.query

        if status_filter and status_filter.lower() != "past":
            query = query.filter(Request.status == status_filter)

        if department_filter:
            query = query.filter(Request.department == department_filter)

        if search_query:
            search_filter = f"%{search_query}%"
            query = query.filter(
                (Request.name.ilike(search_filter))
                | (Request.event_name.ilike(search_filter))
                | (Request.department.ilike(search_filter))
            )

        sort_column = getattr(Request, sort_by)
        if sort_order == "asc":
            query = query.order_by(sort_column.asc())
        else:
            query = query.order_by(sort_column.desc())

        all_requests = query.all()
        if future_events_only:
            today = date.today()
            all_requests = [
                r
                for r in all_requests
                if (_parse_event_date(r.event_date) or date.min) >= today
            ]

        response_data = [
            {
                "id": r.id,
                "name": r.name,
                "department": r.department,
                "event_name": r.event_name,
                "event_date": r.event_date,
                "time_in": r.time_in,
                "time_out": r.time_out,
                "guest_name": r.guest_name,
                "company_detail": r.company_detail,
                "purpose": r.purpose,
                "status": r.status,
                "approval_letter": r.approval_letter,
                "created_time": (
                    r.created_time.strftime("%d-%m-%Y %H:%M:%S")
                    if isinstance(r.created_time, datetime)
                    else r.created_time
                ),
                "approved_time": (
                    r.approved_time.strftime("%d-%m-%Y %H:%M:%S")
                    if isinstance(r.approved_time, datetime)
                    and r.approved_time != "Not Approved"
                    else r.approved_time
                ),
                "Actual_intime": r.Actual_intime,
                "Actual_outtime": r.Actual_outtime,
                "otp": r.otp,
            }
            for r in all_requests
        ]

        return jsonify({"requests": response_data, "total": len(response_data)}), 200
    except Exception:
        logger.exception("Error fetching all requests")
        return jsonify({"error": "Failed to fetch requests"}), 500


@app.route("/add-accompany-persons", methods=["POST"])
@role_required(["hod", "ao", "admin"])
def add_accompany_persons():
    try:
        data = request.get_json(silent=True) or {}
        request_id = data.get("requestId")
        accompany_persons = data.get("accompanyPersons", [])

        if not request_id or not db.session.get(Request, request_id):
            return jsonify({"message": "Invalid request ID."}), 400

        if not isinstance(accompany_persons, list) or not accompany_persons:
            return jsonify({"message": "Accompanying persons data is required."}), 400

        for person in accompany_persons:
            if not isinstance(person, dict):
                return jsonify({"message": "Invalid person entry format."}), 400
            name = (person.get("name") or "").strip()
            phone = (person.get("phone") or "").strip()

            if not name or not phone:
                return (
                    jsonify(
                        {
                            "message": "Name and phone are required for all accompanying persons."
                        }
                    ),
                    400,
                )

            db.session.add(
                AccompanyPerson(request_id=request_id, name=name, phone=phone)
            )

        db.session.commit()
        return jsonify({"message": "Accompanying persons added successfully."}), 201
    except Exception:
        db.session.rollback()
        logger.exception("Error adding accompanying persons")
        return jsonify({"error": "Failed to add accompanying persons"}), 500


@app.route("/api/departments", methods=["GET"])
@token_required
def get_departments():
    try:
        departments = db.session.query(Request.department).distinct().all()
        return jsonify([d[0] for d in departments if d[0]]), 200
    except Exception:
        logger.exception("Error fetching departments")
        return jsonify({"error": "Failed to fetch departments"}), 500


@app.route("/export-requests", methods=["GET"])
@role_required(["ao", "principal", "director", "admin"])
def export_requests():
    """Export filtered requests as a CSV file with formula-injection protection."""
    try:
        status_filter = request.args.get("status")
        department_filter = request.args.get("department")

        query = Request.query
        if status_filter:
            query = query.filter_by(status=status_filter)
        if department_filter:
            query = query.filter_by(department=department_filter)

        requests_rows = query.all()
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Name", "Department", "Event Name", "Event Date", "Status"])
        for r in requests_rows:
            writer.writerow(
                [
                    _sanitize_csv_cell(r.id),
                    _sanitize_csv_cell(r.name),
                    _sanitize_csv_cell(r.department),
                    _sanitize_csv_cell(r.event_name),
                    _sanitize_csv_cell(r.event_date),
                    _sanitize_csv_cell(r.status),
                ]
            )

        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment;filename=filtered_requests.csv"},
        )
    except Exception:
        logger.exception("Error exporting requests")
        return jsonify({"error": "Failed to export requests"}), 500


# ============================================
# OTP, QR CODE & EMAIL HELPERS
# ============================================


def generate_otp():
    return str(secrets.randbelow(9000) + 1000)


def generate_qr_code(otp, filename):
    try:
        _ensure_upload_folder()
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(str(otp))
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(filename)
        return True
    except Exception:
        logger.exception("Error generating QR code")
        return False


def send_otp_email(email, otp, qr_path):
    sender_email = os.getenv("MAIL_USERNAME")
    sender_password = os.getenv("MAIL_PASSWORD")
    if not sender_email or not sender_password:
        logger.warning("Email credentials not configured; skipping OTP email send.")
        return False

    try:
        subject = "Your Event Pass QR Code – KGISL Institute of Technology"
        body = (
            "Respected Sir/Madam,\n\n"
            "We are delighted to invite you to our event at KGISL Institute of Technology. "
            "Please present the attached QR code at the entrance for seamless access.\n\n"
            "Event Details:\n"
            "Venue: KGISL Institute of Technology, Coimbatore\n"
            "Location: 365, KGISL Campus, Saravanampatti, Coimbatore (Dt.) - 641035\n\n"
            "For any assistance, feel free to contact us at 0422-6619966.\n\n"
            "We look forward to welcoming you!\n\n"
            "Best regards,\n"
            "KGISL Institute of Technology\n"
        )

        msg = MIMEMultipart()
        msg["From"] = sender_email
        msg["To"] = email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))

        with open(qr_path, "rb") as f:
            img = MIMEImage(f.read())
            img.add_header(
                "Content-Disposition", "attachment", filename=os.path.basename(qr_path)
            )
            msg.attach(img)

        smtp_host = os.getenv("MAIL_SMTP_HOST", "smtp.gmail.com")
        smtp_port = int(os.getenv("MAIL_SMTP_PORT", "587"))
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(sender_email, sender_password)
            server.sendmail(sender_email, email, msg.as_string())

        return True
    except Exception:
        logger.exception("Failed to send OTP email")
        return False


def find_latest_appreciation_letter(event_name):
    uploads_folder = app.config["UPLOAD_FOLDER"]
    if not os.path.isdir(uploads_folder):
        return None

    file_pattern = re.compile(rf"appreciation_{re.escape(event_name)}_?\d+")
    matching_files = [
        os.path.join(uploads_folder, f)
        for f in os.listdir(uploads_folder)
        if file_pattern.match(f)
    ]
    if not matching_files:
        return None

    matching_files.sort(key=os.path.getmtime, reverse=True)
    return matching_files[0]


def send_thankyou_email(email, event_name, appreciation_filename=None):
    sender_email = os.getenv("MAIL_USERNAME")
    sender_password = os.getenv("MAIL_PASSWORD")
    if not sender_email or not sender_password:
        logger.warning("Email credentials not configured; skipping thank-you email.")
        return False

    try:
        file_path = None
        if appreciation_filename:
            candidate = os.path.join(app.config["UPLOAD_FOLDER"], appreciation_filename)
            if os.path.isfile(candidate):
                file_path = candidate
        if not file_path:
            file_path = find_latest_appreciation_letter(event_name)

        msg = MIMEMultipart()
        msg["From"] = sender_email
        msg["To"] = email
        msg["Subject"] = "Thank You for Visiting Us!"
        msg.attach(
            MIMEText(
                "Thank you for attending our event. Please find your appreciation letter attached.",
                "plain",
            )
        )

        if file_path and os.path.isfile(file_path):
            with open(file_path, "rb") as attachment:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(attachment.read())
                encoders.encode_base64(part)
                part.add_header(
                    "Content-Disposition",
                    f"attachment; filename={os.path.basename(file_path)}",
                )
                msg.attach(part)

        smtp_host = os.getenv("MAIL_SMTP_HOST", "smtp.gmail.com")
        smtp_port = int(os.getenv("MAIL_SMTP_PORT", "587"))
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(sender_email, sender_password)
            server.sendmail(sender_email, email, msg.as_string())
        return True
    except Exception:
        logger.exception("Failed to send thank-you email")
        return False


# ============================================
# APPROVAL & SECURITY GATE ROUTES
# ============================================


@app.route("/requests/<string:id>/remarks", methods=["PUT"])
@role_required(["ao", "principal", "director"])
def update_remarks(id):
    data = request.get_json(silent=True) or {}
    req = db.session.get(Request, id)
    if not req:
        return jsonify({"message": "Request not found"}), 404

    remarks = (data.get("remarks") or "").strip()
    if not remarks:
        return jsonify({"error": "Remarks cannot be empty"}), 400

    req.remarks = remarks
    req.status = "Request Recreate"
    db.session.commit()
    return jsonify({"message": "Remarks updated successfully!"}), 200


@app.route("/principal-requests/<string:request_id>", methods=["PUT"])
@role_required(["principal", "director"])
def update_principal_request(request_id):
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    remarks = data.get("remarks")

    if not status or status not in ALLOWED_PRINCIPAL_STATUSES:
        return jsonify({"error": "Invalid status provided"}), 400

    request_to_update = db.session.get(Request, request_id)
    if not request_to_update:
        return jsonify({"error": "Request not found"}), 404

    request_to_update.status = status
    if remarks:
        request_to_update.remarks = str(remarks).strip()
    db.session.commit()
    return jsonify({"message": "Request updated successfully"}), 200


@app.route("/requests/<string:id>", methods=["PUT"])
@role_required(["ao", "principal", "director"])
def update_request_status(id):
    try:
        data = request.get_json(silent=True) or {}
        new_status = data.get("status")
        if new_status not in ("Accepted", "Rejected"):
            return jsonify({"error": "Invalid status provided"}), 400

        request_obj = db.session.get(Request, id)
        if not request_obj:
            return jsonify({"error": "Request not found"}), 404

        request_obj.status = new_status
        if data.get("remarks"):
            request_obj.remarks = str(data["remarks"]).strip()

        if new_status == "Accepted":
            request_obj.approved_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            otp = generate_otp()
            request_obj.otp = otp
            qr_filename = f"qr_{request_obj.id}_{otp}.png"
            qr_path = os.path.join(app.config["UPLOAD_FOLDER"], qr_filename)
            generate_qr_code(otp, qr_path)
            sent = send_otp_email(request_obj.guest_email, otp, qr_path)
            request_obj.mail_status = "Sent" if sent else "Failed"
        else:
            request_obj.approved_time = "Not Approved"

        db.session.commit()
        return jsonify({"message": f"Request status updated to {new_status}"}), 200
    except Exception:
        db.session.rollback()
        logger.exception("Error updating request status")
        return jsonify({"error": "Failed to update request status"}), 500


@app.route("/verify-otp", methods=["POST"])
@role_required(["security", "admin"])
def verify_otp():
    try:
        data = request.get_json(silent=True) or {}
        raw_otp = data.get("otp")
        otp = str(raw_otp).strip() if raw_otp is not None else ""

        if not otp or otp == "Not Approved":
            return jsonify({"success": False, "message": "OTP not provided"}), 400

        request_obj = Request.query.filter_by(otp=otp).first()
        if not request_obj:
            return jsonify({"success": False, "message": "OTP not found"}), 404

        backend_url = os.getenv("BACKEND_URL", request.host_url.rstrip("/")).rstrip("/")
        guest_image_url = (
            f"{backend_url}/uploads/{request_obj.image}" if request_obj.image else None
        )

        return (
            jsonify(
                {
                    "success": True,
                    "request": {
                        "guest_name": request_obj.guest_name,
                        "otp": request_obj.otp,
                        "actual_intime": request_obj.Actual_intime,
                        "actual_outtime": request_obj.Actual_outtime,
                        "department": request_obj.department,
                        "event_name": request_obj.event_name,
                        "time_in": request_obj.time_in,
                        "guest_image": guest_image_url,
                    },
                }
            ),
            200,
        )
    except Exception:
        logger.exception("Error occurred in verify_otp")
        return jsonify({"success": False, "error": "Failed to verify OTP"}), 500


@app.route("/update-time", methods=["POST"])
@role_required(["security", "admin"])
def update_time():
    data = request.get_json(silent=True) or {}
    raw_otp = data.get("otp")
    otp = str(raw_otp).strip() if raw_otp is not None else ""
    action = (data.get("action") or "").strip().lower()

    if not otp or action not in ("arrived", "left"):
        return (
            jsonify({"success": False, "message": "Valid otp and action are required"}),
            400,
        )

    request_obj = Request.query.filter_by(otp=otp).first()
    if not request_obj:
        return jsonify({"success": False, "message": "Request not found"}), 404

    current_dt = datetime.now()
    current_time = current_dt.strftime("%I:%M %p")

    if action == "arrived":
        if request_obj.Actual_intime != "Not Arrived":
            return jsonify({"success": False, "message": "In-time already updated"}), 400

        time_in_obj = _parse_time_str(request_obj.time_in)
        if time_in_obj and current_dt.time() < time_in_obj:
            return (
                jsonify(
                    {
                        "success": False,
                        "message": f"You cannot check in before {request_obj.time_in}. Please wait.",
                    }
                ),
                400,
            )

        request_obj.Actual_intime = current_time

    elif action == "left":
        if request_obj.Actual_outtime != "Not Arrived":
            return (
                jsonify({"success": False, "message": "Out-time already updated"}),
                400,
            )
        request_obj.Actual_outtime = current_time
        send_thankyou_email(
            request_obj.guest_email,
            request_obj.event_name,
            request_obj.appreciation_letter,
        )

    db.session.commit()
    return jsonify({"success": True, "message": f"Time updated for {action}"}), 200


@app.route("/active-requests", methods=["GET"])
@role_required(["security", "admin"])
def get_active_requests():
    active_requests = Request.query.filter(
        Request.Actual_intime != "Not Arrived",
        Request.Actual_outtime == "Not Arrived",
    ).all()
    return (
        jsonify(
            [
                {
                    "id": req.id,
                    "guest_name": req.guest_name,
                    "guest_phone": req.guest_phone,
                    "event_name": req.event_name,
                    "Actual_intime": req.Actual_intime,
                }
                for req in active_requests
            ]
        ),
        200,
    )


if __name__ == "__main__":
    _ensure_upload_folder()
    with app.app_context():
        db.create_all()
    debug_mode = os.getenv("DEBUG", "False").lower() == "true"
    app.run(debug=debug_mode, host="0.0.0.0", port=int(os.getenv("PORT", "5001")))
