import logging
import os
import re
import secrets
import uuid
import webbrowser

from datetime import timedelta
from pathlib import Path
from threading import Timer

from dotenv import load_dotenv
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    make_response,
)

from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

# =====================================================
# IMPORT PROJECT MODULES
# =====================================================

from auth import (
    admin_jwt_required,
    clear_admin_cookie,
    clear_auth_cookie,
    create_access_token,
    create_admin_token,
    get_authenticated_user,
    get_token_ttl_seconds,
    is_admin_authenticated,
    jwt_required,
    set_admin_cookie,
    set_auth_cookie,
    wants_json_response,
)
from database import init_db
from extensions import db
from models import User
from parser.pdf_parser import extract_text_from_pdf
from parser.docx_parser import extract_text_from_docx
from parser.text_cleaner import clean_text
from parser.resume_parser import parse_resume


# =====================================================
# FLASK APPLICATION CONFIGURATION
# =====================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static"
)

app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Persistent secret key for local desktop sessions.
# For production deployments, provide a secure environment
# variable instead of sharing the key across installations.

DATA_DIR = Path.home() / ".smarthire"
DATA_DIR.mkdir(parents=True, exist_ok=True)

SECRET_FILE = DATA_DIR / "secret.key"

secret_key = os.environ.get("SMARTHIRE_SECRET_KEY")
if not secret_key:
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(
            secrets.token_hex(32),
            encoding="utf-8"
        )
    secret_key = SECRET_FILE.read_text(encoding="utf-8").strip()

app.config["SECRET_KEY"] = secret_key
app.config["JWT_SECRET_KEY"] = os.environ.get(
    "JWT_SECRET_KEY",
    app.config["SECRET_KEY"]
)
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(hours=8)
app.config["ADMIN_PASSWORD"] = os.environ.get("ADMIN_PASSWORD", "")

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

UPLOAD_FOLDER = DATA_DIR / "resumes"
OUTPUT_FOLDER = DATA_DIR / "output"

UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
OUTPUT_FOLDER.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".pdf", ".docx"}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# =====================================================
# DATABASE CONFIGURATION
# =====================================================

init_db(app)


# =====================================================
# JWT AUTHENTICATION CONTEXT
# =====================================================

@app.context_processor
def inject_current_user():
    """Make the JWT-authenticated user available to all templates."""
    return {"current_user": get_authenticated_user()}


# =====================================================
# HELPER FUNCTIONS
# =====================================================

def allowed_file(filename):
    """Check supported resume extensions."""
    return Path(filename).suffix.lower() in ALLOWED_EXTENSIONS


def save_resume_output(
    filename,
    file_type,
    resume_data,
    cleaned_text
):
    """Save extracted candidate information."""

    output_filename = (
        f"resume_data_{uuid.uuid4().hex}.txt"
    )

    output_path = OUTPUT_FOLDER / output_filename

    with output_path.open(
        "w",
        encoding="utf-8"
    ) as output:

        output.write("SMART HIRE - RESUME DATA\n")
        output.write("=" * 40 + "\n\n")

        output.write(
            f"Original filename: {filename}\n"
        )

        output.write(
            f"File type: {file_type}\n\n"
        )

        output.write("CANDIDATE INFORMATION\n")
        output.write("-" * 30 + "\n")

        for key, value in resume_data.items():
            output.write(f"{key}: {value}\n")

        output.write("\nCLEANED RESUME TEXT\n")
        output.write("-" * 30 + "\n")

        output.write(cleaned_text)

    return output_filename


def render_home_error(message, status_code=400):

    return render_template(
        "index.html",
        error=message
    ), status_code


# =====================================================
# LANDING PAGE
# =====================================================

@app.route("/", methods=["GET"])
def home():

    return render_template("frontpage.html")


# =====================================================
# REGISTRATION PAGE & API
# =====================================================

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _extract_payload() -> dict:
    """Safely extract a dict payload from JSON or form-encoded request data."""
    if request.is_json:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}
    return request.form


def _str_field(payload: dict, key: str) -> str:
    """Return a string field from payload, or empty string if missing/non-string."""
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _auth_error(message, redirect_endpoint, status_code=400):
    """Return a JSON error for API callers or flash + redirect for browser forms."""
    if wants_json_response():
        return jsonify({"error": message}), status_code
    flash(message, "error")
    return redirect(url_for(redirect_endpoint))


@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "GET":
        if get_authenticated_user() is not None:
            return redirect(url_for("upload_page"))
        return render_template("register.html")

    payload = _extract_payload()

    full_name = _str_field(payload, "full_name").strip()
    email = _str_field(payload, "email").strip().lower()
    password = _str_field(payload, "password")
    has_confirm = "confirm_password" in payload
    confirm_password = _str_field(payload, "confirm_password")

    if not all([full_name, email, password]) or (
        not request.is_json and not confirm_password
    ):
        return _auth_error(
            "Please complete all registration fields.",
            "register",
        )

    if len(full_name) > 150:
        return _auth_error(
            "Full name must be 150 characters or fewer.",
            "register",
        )

    if len(email) > 255 or not EMAIL_RE.fullmatch(email):
        return _auth_error("Enter a valid email address.", "register")

    if len(password) < 8:
        return _auth_error(
            "Password must contain at least 8 characters.",
            "register",
        )

    password_rules = [
        (r"[A-Z]", "Password must contain an uppercase letter."),
        (r"[a-z]", "Password must contain a lowercase letter."),
        (r"[0-9]", "Password must contain a number."),
        (r"[^A-Za-z0-9\s]", "Password must contain a special character."),
    ]

    for pattern, message in password_rules:
        if not re.search(pattern, password):
            return _auth_error(message, "register")

    if re.search(r"\s", password):
        return _auth_error(
            "Password must not contain spaces or whitespace.",
            "register",
        )

    if (not request.is_json or has_confirm) and password != confirm_password:
        return _auth_error("Passwords do not match.", "register")

    user = User(full_name=full_name, email=email)
    user.set_password(password)

    try:
        db.session.add(user)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _auth_error(
            "An account with this email already exists.",
            "register",
            status_code=409,
        )

    if wants_json_response():
        return jsonify({
            "message": "Account created successfully. Please log in.",
            "user": user.to_dict(),
        }), 201

    flash("Account created successfully. Please log in.", "success")
    return redirect(url_for("login"))


# =====================================================
# LOGIN PAGE & JWT TOKEN ISSUANCE
# =====================================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "GET":
        if get_authenticated_user() is not None:
            return redirect(url_for("upload_page"))
        return render_template("login.html")

    payload = _extract_payload()

    email = _str_field(payload, "email").strip().lower()
    password = _str_field(payload, "password")

    if not email or not password:
        return _auth_error(
            "Please enter your email and password.",
            "login",
        )

    user = db.session.execute(
        db.select(User).filter_by(email=email)
    ).scalar_one_or_none()

    if user is None or not user.check_password(password):
        return _auth_error(
            "Invalid email or password.",
            "login",
            status_code=401,
        )

    access_token = create_access_token(user)
    expires_in = get_token_ttl_seconds()

    if wants_json_response():
        response = make_response(
            jsonify({
                "message": f"Welcome to SmartHire, {user.full_name}!",
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "user": user.to_dict(),
            }),
            200,
        )
        set_auth_cookie(response, access_token)
        return response

    flash(f"Welcome to SmartHire, {user.full_name}!", "success")
    response = make_response(redirect(url_for("upload_page")))
    set_auth_cookie(response, access_token)
    return response


# =====================================================
# CURRENT USER & LOGOUT
# =====================================================

@app.route("/api/auth/me", methods=["GET"])
@jwt_required
def auth_me():
    """Return the currently authenticated user's profile from JWT."""
    user = get_authenticated_user()
    return jsonify({"user": user.to_dict()}), 200


@app.route("/logout", methods=["POST"])
def logout():

    if wants_json_response():
        response = make_response(
            jsonify({"message": "You have logged out successfully."}),
            200,
        )
        clear_auth_cookie(response)
        return response

    flash("You have logged out successfully.", "success")
    response = make_response(redirect(url_for("login")))
    clear_auth_cookie(response)
    return response


# =====================================================
# ADMIN AUTHENTICATION & DASHBOARD
# =====================================================

@app.route("/admin", methods=["GET"])
def admin_root():
    """Redirect /admin to the dashboard if authenticated, otherwise admin login."""
    if is_admin_authenticated():
        return redirect(url_for("admin_dashboard"))
    return redirect(url_for("admin_login"))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    """Authenticate the admin using the fixed ADMIN_PASSWORD environment variable."""
    if request.method == "GET":
        if is_admin_authenticated():
            return redirect(url_for("admin_dashboard"))
        return render_template("admin_login.html")

    payload = _extract_payload()
    password = _str_field(payload, "password")

    configured_password = (
        app.config.get("ADMIN_PASSWORD")
        or os.environ.get("ADMIN_PASSWORD", "")
    )
    if not configured_password:
        return _auth_error(
            "Admin login is not configured. Set ADMIN_PASSWORD in the environment.",
            "admin_login",
            status_code=503,
        )

    if not password:
        return _auth_error(
            "Please enter the admin password.",
            "admin_login",
            status_code=400,
        )

    if not secrets.compare_digest(
        password.encode("utf-8"),
        configured_password.encode("utf-8"),
    ):
        return _auth_error(
            "Invalid admin password.",
            "admin_login",
            status_code=401,
        )

    admin_token = create_admin_token()
    expires_in = get_token_ttl_seconds()

    if wants_json_response():
        response = make_response(
            jsonify({
                "message": "Admin login successful.",
                "access_token": admin_token,
                "token_type": "Bearer",
                "role": "admin",
                "expires_in": expires_in,
            }),
            200,
        )
        set_admin_cookie(response, admin_token)
        return response

    response = make_response(redirect(url_for("admin_dashboard")))
    set_admin_cookie(response, admin_token)
    return response


@app.route("/admin/dashboard", methods=["GET"])
@admin_jwt_required
def admin_dashboard():
    """Render the blank admin dashboard page."""
    return render_template("admin_dashboard.html")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    """Log out the admin by clearing the admin JWT cookie."""
    if wants_json_response():
        response = make_response(
            jsonify({"message": "Admin logged out successfully."}),
            200,
        )
        clear_admin_cookie(response)
        return response

    flash("You have logged out of the admin dashboard.", "success")
    response = make_response(redirect(url_for("admin_login")))
    clear_admin_cookie(response)
    return response


# =====================================================
# RESUME UPLOAD AND ANALYSIS
# =====================================================

@app.route("/upload", methods=["GET", "POST"])
@jwt_required
def upload_page():

    if request.method == "GET":
        return render_template("index.html")

    if "resume" not in request.files:

        return render_home_error(
            "Please select a resume to upload."
        )

    uploaded_file = request.files["resume"]

    if (
        not uploaded_file.filename
        or not uploaded_file.filename.strip()
    ):

        return render_home_error(
            "No file selected. Please choose a PDF or DOCX resume."
        )

    original_filename = secure_filename(
        uploaded_file.filename
    )

    if not original_filename:

        return render_home_error(
            "Invalid filename. Please rename your file and try again."
        )

    if not allowed_file(original_filename):

        return render_home_error(
            "Unsupported file format. Please upload a PDF or DOCX file."
        )

    extension = Path(
        original_filename
    ).suffix.lower()

    file_type = (
        "PDF" if extension == ".pdf" else "DOCX"
    )

    stored_filename = (
        f"{uuid.uuid4().hex}{extension}"
    )

    file_path = UPLOAD_FOLDER / stored_filename

    try:

        # STEP 1: SAVE UPLOADED RESUME

        uploaded_file.save(str(file_path))

        if (
            not file_path.is_file()
            or file_path.stat().st_size == 0
        ):

            return render_home_error(
                "The uploaded file is empty. Please choose another file."
            )

        # STEP 2: EXTRACT RESUME TEXT

        if extension == ".pdf":

            extracted_text = extract_text_from_pdf(
                str(file_path)
            )

        else:

            extracted_text = extract_text_from_docx(
                str(file_path)
            )

        if (
            not isinstance(extracted_text, str)
            or not extracted_text.strip()
        ):

            return render_home_error(
                "No readable text was found. "
                "Please upload a text-based PDF or DOCX. "
                "Scanned PDFs may require OCR."
            )

        # STEP 3: EXTRACT CANDIDATE INFORMATION

        resume_data = parse_resume(extracted_text)

        if not isinstance(resume_data, dict):

            raise ValueError(
                "The resume parser did not return valid candidate data."
            )

        # STEP 4: CLEAN RESUME TEXT

        cleaned_text = clean_text(extracted_text)

        if not isinstance(cleaned_text, str):

            raise ValueError(
                "The text cleaner must return a string."
            )

        # STEP 5: SAVE PROCESSED RESULTS

        output_filename = save_resume_output(
            original_filename,
            file_type,
            resume_data,
            cleaned_text
        )

        logger.info(
            "Resume processed successfully: %s",
            original_filename
        )

        # STEP 6: DISPLAY RESULTS

        return render_template(
            "result.html",
            filename=original_filename,
            file_type=file_type,
            resume_data=resume_data,
            cleaned_text=cleaned_text,
            output_filename=output_filename
        )

    except Exception:

        logger.exception(
            "Resume processing failed for %s",
            original_filename
        )

        return render_home_error(
            "Resume processing failed. Please check the file and try again.",
            status_code=500
        )

    finally:
        # Remove temporary uploaded resume after processing
        file_path.unlink(missing_ok=True)


# =====================================================
# FILE SIZE ERROR HANDLER
# =====================================================

@app.errorhandler(RequestEntityTooLarge)
def handle_large_file(error):

    if get_authenticated_user() is None:
        return redirect(url_for("login"))

    return render_home_error(
        "File is too large. The maximum allowed size is 10 MB.",
        status_code=413
    )


# =====================================================
# APPLICATION ENTRY POINT
# =====================================================

if __name__ == "__main__":

    Timer(
        1.5,
        lambda: webbrowser.open(
            "http://127.0.0.1:5000/"
        )
    ).start()

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        use_reloader=False
    )
