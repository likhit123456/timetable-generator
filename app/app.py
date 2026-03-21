from flask import Flask, jsonify, request, render_template, session, redirect, url_for
import oracledb
import hashlib
import os
import sys
import functools
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from generator.timetable_engine import generate_optimized_timetable
from database.db_setup import get

app = Flask(__name__)
app.secret_key = os.environ.get("TIMETABLE_SECRET", "LIK-JAY-ARE-THE-CREATER-OF-THIS-TIMETABLE-APP")

BREAK_TIMES = ["10:00", "13:30"]
VALID_DAYS  = ["Mon", "Tue", "Wed", "Thu", "Fri"]


# ═══════════════════════════════════════════════════════════════════
# UTILITIES
# ═══════════════════════════════════════════════════════════════════

def uid():
    """Logged-in username — used to scope every DB query."""
    return session.get("username", "__unknown__")


def hash_pw(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


def validate_json(required_keys):
    data = request.get_json(silent=True)
    if not data:
        return False, (jsonify({"error": "Request body must be JSON."}), 400)
    missing = [k for k in required_keys if k not in data]
    if missing:
        return False, (jsonify({"error": f"Missing required keys: {', '.join(missing)}"}), 400)
    return True, data


def api_error(message, status_code=400, **extra):
    return jsonify({"error": message, **extra}), status_code


def constraint_id(s1, s2, ctype):
    return f"{s1}::{s2}::{ctype}"


def parse_constraint_id(cid):
    parts = str(cid).split("::")
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 else None


def ensure_schema(cur):
    """Ensure app_users table exists. All other tables already exist in the DB."""
    try:
        cur.execute("""
            CREATE TABLE app_users (
                username   VARCHAR2(50)  NOT NULL,
                password   VARCHAR2(64)  NOT NULL,
                full_name  VARCHAR2(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT pk_app_users PRIMARY KEY (username)
            )
        """)
    except oracledb.DatabaseError as e:
        if getattr(e.args[0] if e.args else None, "code", None) != 955:
            raise


def generation_prerequisites(cur, user_id):
    blockers = []
    for tbl, pk_col, label in [
        ("batch",     "batch_id",     "batches"),
        ("subject",   "subject_code", "subjects"),
        ("faculty",   "faculty_id",   "faculty"),
        ("classroom", "room_id",      "classrooms"),
    ]:
        cur.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE user_id=:1", (user_id,)
        )
        if cur.fetchone()[0] == 0:
            blockers.append(f"No {label} configured.")

    cur.execute("""
        SELECT s.subject_code
        FROM subject s
        LEFT JOIN faculty_subject fs
               ON fs.subject_code = s.subject_code
              AND fs.user_id = :1
        WHERE s.user_id = :1 AND fs.faculty_id IS NULL
        ORDER BY s.subject_code
    """, (user_id,))
    unassigned = [r[0] for r in cur.fetchall()]
    if unassigned:
        blockers.append("Unassigned subjects: " + ", ".join(unassigned))
    return blockers


def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorised. Please log in."}), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


@app.before_request
def guard():
    public = {"/api/login", "/api/signup", "/login"}
    if request.path in public:
        return
    if not session.get("logged_in"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Unauthorised. Please log in."}), 401
        return redirect(url_for("login_page"))
    if request.path.startswith("/api/"):
        try:
            with get() as conn:
                with conn.cursor() as cur:
                    ensure_schema(cur)
                conn.commit()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════
# AUTH ROUTES
# ═══════════════════════════════════════════════════════════════════

@app.route("/login")
def login_page():
    if session.get("logged_in"):
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/api/signup", methods=["POST"])
def api_signup():
    data = request.get_json(silent=True) or {}
    username  = str(data.get("username",  "")).strip().lower()
    password  = str(data.get("password",  ""))
    full_name = str(data.get("full_name", "")).strip()

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400
    if len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters."}), 400
    if len(username) > 50:
        return jsonify({"error": "Username must be 50 characters or fewer."}), 400
    if not username.replace("_", "").replace("-", "").isalnum():
        return jsonify({"error": "Username may only contain letters, numbers, hyphens and underscores."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_schema(cur)
                cur.execute("SELECT 1 FROM app_users WHERE username=:1", (username,))
                if cur.fetchone():
                    return jsonify({"error": "Username already taken."}), 409
                cur.execute(
                    "INSERT INTO app_users (username, password, full_name) VALUES (:1,:2,:3)",
                    (username, hash_pw(password), full_name or username)
                )
            conn.commit()
        session.update(logged_in=True, username=username,
                       full_name=full_name or username, permanent=True)
        return jsonify({"success": True, "username": username})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_schema(cur)
                cur.execute(
                    "SELECT password, full_name FROM app_users WHERE username=:1",
                    (username,)
                )
                row = cur.fetchone()
        if not row:
            return jsonify({"error": "No account found with that username."}), 401
        if row[0] != hash_pw(password):
            return jsonify({"error": "Incorrect password."}), 401
        session.update(logged_in=True, username=username,
                       full_name=row[1] or username, permanent=True)
        return jsonify({"success": True, "username": username})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"success": True})


@app.route("/api/health", methods=["GET"])
def health():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM DUAL")
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "detail": str(e)}), 503


# ═══════════════════════════════════════════════════════════════════
# HOME
# ═══════════════════════════════════════════════════════════════════

@app.route("/")
@login_required
def index():
    return render_template("index.html")


# ═══════════════════════════════════════════════════════════════════
# FACULTY
# faculty(FACULTY_ID NOT NULL NUMBER, FACULTY_NAME, INITIALS,
#         WORK_LOAD, DESIGNATION, USER_ID)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/faculty", methods=["GET"])
def get_faculty():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT faculty_id, faculty_name, initials, designation "
                    "FROM faculty WHERE user_id=:1 ORDER BY faculty_id",
                    (uid(),)
                )
                rows = cur.fetchall()
        return jsonify([
            {"faculty_id": r[0], "faculty_name": r[1],
             "initials": r[2], "designation": r[3]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/faculty", methods=["POST"])
def add_faculty():
    ok, result = validate_json(["faculty_id", "faculty_name", "initials", "designation"])
    if not ok:
        return result
    d = result

    valid_desig = {"Professor", "Associate Professor", "Assistant Professor"}
    if d["designation"] not in valid_desig:
        return api_error(f"designation must be one of: {', '.join(valid_desig)}")
    try:
        fid = int(d["faculty_id"])
    except (ValueError, TypeError):
        return api_error("faculty_id must be an integer.")

    name     = str(d["faculty_name"]).strip()
    initials = str(d["initials"]).strip().upper()
    if not name or not initials:
        return api_error("faculty_name and initials cannot be empty.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                # Check duplicate only within THIS user's data
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (fid, uid())
                )
                if cur.fetchone():
                    return api_error("Faculty ID already exists.", 400)
                cur.execute(
                    "INSERT INTO faculty "
                    "(faculty_id, faculty_name, initials, designation, user_id) "
                    "VALUES (:1,:2,:3,:4,:5)",
                    (fid, name, initials, d["designation"], uid())
                )
            conn.commit()
        return jsonify({"message": "Faculty added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/faculty/<int:faculty_id>", methods=["PUT"])
def update_faculty(faculty_id):
    ok, result = validate_json(["faculty_name", "initials", "designation"])
    if not ok:
        return result
    d = result

    valid_desig = {"Professor", "Associate Professor", "Assistant Professor"}
    if d["designation"] not in valid_desig:
        return api_error("Invalid designation.")
    name     = str(d["faculty_name"]).strip()
    initials = str(d["initials"]).strip().upper()
    if not name or not initials:
        return api_error("faculty_name and initials cannot be empty.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "UPDATE faculty SET faculty_name=:1, initials=:2, designation=:3 "
                    "WHERE faculty_id=:4 AND user_id=:5",
                    (name, initials, d["designation"], faculty_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Faculty updated successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/faculty/<int:faculty_id>", methods=["DELETE"])
def delete_faculty(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "DELETE FROM timetable WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                cur.execute(
                    "DELETE FROM faculty_subject WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                cur.execute(
                    "DELETE FROM faculty_availability WHERE faculty_id=:1",
                    (faculty_id,)
                )
                cur.execute(
                    "DELETE FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Faculty deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# SUBJECT
# subject(SUBJECT_CODE NOT NULL VARCHAR2(10), SUBJECT_NAME,
#         SEMESTER, THEORY_CREDITS, LAB_SESSIONS, USER_ID)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/subject", methods=["GET"])
def get_subjects():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT subject_code, subject_name, semester, "
                    "theory_credits, lab_sessions "
                    "FROM subject WHERE user_id=:1 ORDER BY semester",
                    (uid(),)
                )
                rows = cur.fetchall()
        return jsonify([
            {"subject_code": r[0], "subject_name": r[1], "semester": r[2],
             "theory_credits": r[3], "lab_sessions": r[4]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/subject", methods=["POST"])
def add_subject():
    ok, result = validate_json(
        ["subject_code", "subject_name", "semester", "theory_credits", "lab_sessions"]
    )
    if not ok:
        return result
    d = result

    try:
        code   = str(d["subject_code"]).strip().upper()
        name   = str(d["subject_name"]).strip()
        sem    = int(d["semester"])
        theory = int(d["theory_credits"])
        lab    = int(d["lab_sessions"])
    except (ValueError, TypeError):
        return api_error("semester, theory_credits, lab_sessions must be integers.")

    if not code or not name:
        return api_error("subject_code and subject_name cannot be empty.")
    if len(code) > 10:
        return api_error("subject_code must be 10 characters or fewer.")
    if not (1 <= sem <= 8):
        return api_error("Semester must be between 1 and 8.")
    if theory < 0 or lab < 0:
        return api_error("Credits and sessions cannot be negative.")
    if theory == 0 and lab == 0:
        return api_error("Subject must have at least one theory credit or lab session.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                if cur.fetchone():
                    return api_error("Subject code already exists.", 400)
                cur.execute(
                    "INSERT INTO subject "
                    "(subject_code, subject_name, semester, theory_credits, lab_sessions, user_id) "
                    "VALUES (:1,:2,:3,:4,:5,:6)",
                    (code, name, sem, theory, lab, uid())
                )
            conn.commit()
        return jsonify({"message": "Subject added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/subject/<subject_code>", methods=["PUT"])
def update_subject(subject_code):
    ok, result = validate_json(
        ["subject_name", "semester", "theory_credits", "lab_sessions"]
    )
    if not ok:
        return result
    d = result

    try:
        code   = str(subject_code).strip().upper()
        name   = str(d["subject_name"]).strip()
        sem    = int(d["semester"])
        theory = int(d["theory_credits"])
        lab    = int(d["lab_sessions"])
    except (ValueError, TypeError):
        return api_error("semester, theory_credits, lab_sessions must be integers.")

    if not name:
        return api_error("subject_name cannot be empty.")
    if not (1 <= sem <= 8):
        return api_error("Semester must be between 1 and 8.")
    if theory < 0 or lab < 0:
        return api_error("Credits and sessions cannot be negative.")
    if theory == 0 and lab == 0:
        return api_error("Subject must have at least one theory credit or lab session.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                if not cur.fetchone():
                    return api_error("Subject not found.", 404)
                cur.execute(
                    "UPDATE subject SET subject_name=:1, semester=:2, "
                    "theory_credits=:3, lab_sessions=:4 "
                    "WHERE subject_code=:5 AND user_id=:6",
                    (name, sem, theory, lab, code, uid())
                )
            conn.commit()
        return jsonify({"message": "Subject updated successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/subject/<subject_code>", methods=["DELETE"])
def delete_subject(subject_code):
    code = str(subject_code).strip().upper()
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                if not cur.fetchone():
                    return api_error("Subject not found.", 404)
                cur.execute(
                    "DELETE FROM timetable WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                cur.execute(
                    "DELETE FROM faculty_subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                cur.execute(
                    "DELETE FROM subject_constraints WHERE subject1=:1 OR subject2=:1",
                    (code,)
                )
                cur.execute(
                    "DELETE FROM subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
            conn.commit()
        return jsonify({"message": "Subject deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# CLASSROOM
# classroom(ROOM_ID NOT NULL NUMBER, ROOM_NUMBER, CAPACITY, USER_ID)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/classroom", methods=["GET"])
def get_classrooms():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT room_id, room_number, capacity "
                    "FROM classroom WHERE user_id=:1 ORDER BY room_id",
                    (uid(),)
                )
                rows = cur.fetchall()
        return jsonify([
            {"room_id": r[0], "room_number": r[1], "capacity": r[2]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/classroom", methods=["POST"])
def add_classroom():
    ok, result = validate_json(["room_id", "room_number", "capacity"])
    if not ok:
        return result
    d = result

    try:
        rid      = int(d["room_id"])
        capacity = int(d["capacity"])
        room_no  = str(d["room_number"]).strip()
    except (ValueError, TypeError):
        return api_error("room_id and capacity must be integers.")

    if not room_no:
        return api_error("room_number cannot be empty.")
    if capacity <= 0:
        return api_error("Capacity must be a positive integer.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM classroom WHERE room_id=:1 AND user_id=:2",
                    (rid, uid())
                )
                if cur.fetchone():
                    return api_error("Room ID already exists.", 400)
                cur.execute(
                    "INSERT INTO classroom (room_id, room_number, capacity, user_id) "
                    "VALUES (:1,:2,:3,:4)",
                    (rid, room_no, capacity, uid())
                )
            conn.commit()
        return jsonify({"message": "Classroom added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/classroom/<int:room_id>", methods=["PUT"])
def update_classroom(room_id):
    ok, result = validate_json(["room_number", "capacity"])
    if not ok:
        return result
    d = result

    try:
        room_no  = str(d["room_number"]).strip()
        capacity = int(d["capacity"])
    except (ValueError, TypeError):
        return api_error("capacity must be an integer.")

    if not room_no:
        return api_error("room_number cannot be empty.")
    if capacity <= 0:
        return api_error("Capacity must be a positive integer.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM classroom WHERE room_id=:1 AND user_id=:2",
                    (room_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Classroom not found.", 404)
                cur.execute(
                    "UPDATE classroom SET room_number=:1, capacity=:2 "
                    "WHERE room_id=:3 AND user_id=:4",
                    (room_no, capacity, room_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Classroom updated successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/classroom/<int:room_id>", methods=["DELETE"])
def delete_classroom(room_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM classroom WHERE room_id=:1 AND user_id=:2",
                    (room_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Classroom not found.", 404)
                cur.execute(
                    "DELETE FROM timetable WHERE room_id=:1 AND user_id=:2",
                    (room_id, uid())
                )
                cur.execute(
                    "DELETE FROM classroom WHERE room_id=:1 AND user_id=:2",
                    (room_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Classroom deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# TIME SLOT
# time_slot(SLOT_ID NOT NULL NUMBER, DAY, START_TIME, END_TIME, USER_ID)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/timeslot", methods=["GET"])
def get_timeslots():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM time_slot WHERE user_id=:1", (uid(),)
                )
                if cur.fetchone()[0] == 0:
                    # Auto-seed standard slots for new users
                    days  = ["Mon", "Tue", "Wed", "Thu", "Fri"]
                    slots = [
                        ("08:00","09:00"), ("09:00","10:00"), ("10:00","10:30"),
                        ("10:30","11:30"), ("11:30","12:30"), ("12:30","13:30"),
                        ("13:30","14:00"), ("14:00","15:00"), ("15:00","16:00"),
                    ]
                    # Use a large base offset so slot IDs don't clash with other users
                    # Base = hash of username mod 10^6, shifted to avoid 0
                    import hashlib as _h
                    base = (int(_h.md5(uid().encode()).hexdigest(), 16) % 900000) + 100000
                    sid = base
                    for day in days:
                        for start, end in slots:
                            cur.execute(
                                "INSERT INTO time_slot "
                                "(slot_id, day, start_time, end_time, user_id) "
                                "VALUES (:1,:2,:3,:4,:5)",
                                (sid, day, start, end, uid())
                            )
                            sid += 1
                    conn.commit()

                cur.execute(
                    "SELECT slot_id, day, start_time, end_time "
                    "FROM time_slot WHERE user_id=:1 ORDER BY slot_id",
                    (uid(),)
                )
                rows = cur.fetchall()
        return jsonify([
            {"slot_id": r[0], "day": r[1], "start_time": r[2], "end_time": r[3]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/timeslot", methods=["POST"])
def add_timeslot():
    ok, result = validate_json(["slot_id", "day", "start_time", "end_time"])
    if not ok:
        return result
    d = result

    day = str(d["day"]).strip().capitalize()
    if day not in VALID_DAYS:
        return api_error(f"day must be one of: {', '.join(VALID_DAYS)}")
    if d["start_time"] in BREAK_TIMES:
        return api_error("That time is reserved for a break.")

    try:
        slot_id = int(d["slot_id"])
    except (ValueError, TypeError):
        return api_error("slot_id must be an integer.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM time_slot WHERE slot_id=:1 AND user_id=:2",
                    (slot_id, uid())
                )
                if cur.fetchone():
                    return api_error("Slot ID already exists.", 400)
                cur.execute(
                    "INSERT INTO time_slot (slot_id, day, start_time, end_time, user_id) "
                    "VALUES (:1,:2,:3,:4,:5)",
                    (slot_id, day, d["start_time"], d["end_time"], uid())
                )
            conn.commit()
        return jsonify({"message": "Time slot added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/timeslot/<int:slot_id>", methods=["DELETE"])
def delete_timeslot(slot_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM time_slot WHERE slot_id=:1 AND user_id=:2",
                    (slot_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Time slot not found.", 404)
                cur.execute(
                    "DELETE FROM timetable WHERE slot_id=:1 AND user_id=:2",
                    (slot_id, uid())
                )
                cur.execute(
                    "DELETE FROM faculty_availability WHERE slot_id=:1",
                    (slot_id,)
                )
                cur.execute(
                    "DELETE FROM time_slot WHERE slot_id=:1 AND user_id=:2",
                    (slot_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Time slot deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# BATCH
# batch(BATCH_ID NOT NULL NUMBER, BATCH_NAME, SEMESTER, USER_ID)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/batch", methods=["GET"])
def get_batches():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT batch_id, batch_name, semester "
                    "FROM batch WHERE user_id=:1 ORDER BY semester, batch_id",
                    (uid(),)
                )
                rows = cur.fetchall()
        return jsonify([
            {"batch_id": r[0], "batch_name": r[1], "semester": r[2]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/batch", methods=["POST"])
def add_batch():
    ok, result = validate_json(["batch_id", "batch_name", "semester"])
    if not ok:
        return result
    d = result

    try:
        bid = int(d["batch_id"])
        sem = int(d["semester"])
    except (ValueError, TypeError):
        return api_error("batch_id and semester must be integers.")

    name = str(d["batch_name"]).strip()
    if not name:
        return api_error("batch_name cannot be empty.")
    if not (1 <= sem <= 8):
        return api_error("Semester must be between 1 and 8.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM batch WHERE batch_id=:1 AND user_id=:2",
                    (bid, uid())
                )
                if cur.fetchone():
                    return api_error("Batch ID already exists.", 400)
                cur.execute(
                    "INSERT INTO batch (batch_id, batch_name, semester, user_id) "
                    "VALUES (:1,:2,:3,:4)",
                    (bid, name, sem, uid())
                )
            conn.commit()
        return jsonify({"message": "Batch added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/batch/<int:batch_id>", methods=["PUT"])
def update_batch(batch_id):
    ok, result = validate_json(["batch_name", "semester"])
    if not ok:
        return result
    d = result

    try:
        sem  = int(d["semester"])
        name = str(d["batch_name"]).strip()
    except (ValueError, TypeError):
        return api_error("semester must be an integer.")

    if not name:
        return api_error("batch_name cannot be empty.")
    if not (1 <= sem <= 8):
        return api_error("Semester must be between 1 and 8.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM batch WHERE batch_id=:1 AND user_id=:2",
                    (batch_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Batch not found.", 404)
                cur.execute(
                    "UPDATE batch SET batch_name=:1, semester=:2 "
                    "WHERE batch_id=:3 AND user_id=:4",
                    (name, sem, batch_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Batch updated successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/batch/<int:batch_id>", methods=["DELETE"])
def delete_batch(batch_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM batch WHERE batch_id=:1 AND user_id=:2",
                    (batch_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Batch not found.", 404)
                cur.execute(
                    "DELETE FROM timetable WHERE batch_id=:1 AND user_id=:2",
                    (batch_id, uid())
                )
                cur.execute(
                    "DELETE FROM batch WHERE batch_id=:1 AND user_id=:2",
                    (batch_id, uid())
                )
            conn.commit()
        return jsonify({"message": "Batch deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# ASSIGNMENTS
# faculty_subject(FACULTY_ID NOT NULL NUMBER,
#                SUBJECT_CODE NOT NULL VARCHAR2(10),
#                USER_ID NOT NULL VARCHAR2(50))
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/assign", methods=["GET"])
def get_assignments():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT fs.faculty_id, f.faculty_name,
                           fs.subject_code, s.subject_name
                    FROM faculty_subject fs
                    JOIN faculty f ON f.faculty_id   = fs.faculty_id
                                  AND f.user_id      = :1
                    JOIN subject s ON s.subject_code = fs.subject_code
                                  AND s.user_id      = :1
                    WHERE fs.user_id = :1
                    ORDER BY fs.faculty_id
                """, (uid(),))
                rows = cur.fetchall()
        return jsonify([
            {"faculty_id": r[0], "faculty_name": r[1],
             "subject_code": r[2], "subject_name": r[3]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/assign", methods=["POST"])
def assign_faculty():
    ok, result = validate_json(["faculty_id", "subject_code"])
    if not ok:
        return result
    d = result

    try:
        fid  = int(d["faculty_id"])
        code = str(d["subject_code"]).strip().upper()
    except (ValueError, TypeError):
        return api_error("faculty_id must be an integer.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (fid, uid())
                )
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "SELECT 1 FROM subject WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                if not cur.fetchone():
                    return api_error("Subject not found.", 404)
                cur.execute(
                    "SELECT faculty_id FROM faculty_subject "
                    "WHERE subject_code=:1 AND user_id=:2",
                    (code, uid())
                )
                existing = cur.fetchone()
                if existing:
                    return api_error(
                        "This faculty is already assigned to this subject."
                        if existing[0] == fid
                        else "Another faculty is already assigned to this subject.",
                        400
                    )
                cur.execute(
                    "INSERT INTO faculty_subject (faculty_id, subject_code, user_id) "
                    "VALUES (:1,:2,:3)",
                    (fid, code, uid())
                )
            conn.commit()
        return jsonify({"message": "Faculty assigned successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/assign/<int:faculty_id>/<subject_code>", methods=["DELETE"])
def delete_assignment(faculty_id, subject_code):
    code = str(subject_code).strip().upper()
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM faculty_subject "
                    "WHERE faculty_id=:1 AND subject_code=:2 AND user_id=:3",
                    (faculty_id, code, uid())
                )
                if cur.rowcount == 0:
                    return api_error("Assignment not found.", 404)
            conn.commit()
        return jsonify({"message": "Assignment removed successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# SUBJECT CONSTRAINTS
# subject_constraints(SUBJECT1 VARCHAR2(10), SUBJECT2 VARCHAR2(10),
#                     CONSTRAINT_TYPE VARCHAR2(30))
# Note: no user_id column on this table — we scope by joining to subject
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/constraint", methods=["GET"])
def get_constraints():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                # Scope via join to subject (which has user_id)
                cur.execute("""
                    SELECT sc.subject1, sc.subject2, sc.constraint_type
                    FROM subject_constraints sc
                    JOIN subject s ON s.subject_code = sc.subject1
                                  AND s.user_id = :1
                    ORDER BY sc.subject1, sc.subject2
                """, (uid(),))
                rows = cur.fetchall()
        return jsonify([
            {"id": constraint_id(r[0], r[1], r[2]),
             "s1": r[0], "s2": r[1], "type": r[2]}
            for r in rows
        ])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/constraint", methods=["POST"])
def add_constraint():
    ok, result = validate_json(["s1", "s2", "type"])
    if not ok:
        return result

    s1    = str(result["s1"]).strip().upper()
    s2    = str(result["s2"]).strip().upper()
    ctype = str(result["type"]).strip()

    if s1 == s2:
        return api_error("Both subjects must be different.")
    if ctype not in ("consecutive", "not_consecutive"):
        return api_error("type must be 'consecutive' or 'not_consecutive'.")
    if s1 > s2:
        s1, s2 = s2, s1

    try:
        with get() as conn:
            with conn.cursor() as cur:
                for code in (s1, s2):
                    cur.execute(
                        "SELECT 1 FROM subject WHERE subject_code=:1 AND user_id=:2",
                        (code, uid())
                    )
                    if not cur.fetchone():
                        return api_error(f"Subject not found: {code}")
                cur.execute(
                    "SELECT 1 FROM subject_constraints "
                    "WHERE subject1=:1 AND subject2=:2 AND constraint_type=:3",
                    (s1, s2, ctype)
                )
                if cur.fetchone():
                    return api_error("This constraint already exists.")
                cur.execute(
                    "INSERT INTO subject_constraints "
                    "(subject1, subject2, constraint_type) VALUES (:1,:2,:3)",
                    (s1, s2, ctype)
                )
            conn.commit()
        return jsonify({"message": "Constraint added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/constraint/<path:cid>", methods=["DELETE"])
def delete_constraint(cid):
    parsed = parse_constraint_id(cid)
    if not parsed:
        return api_error("Invalid constraint id.")
    s1, s2, ctype = parsed
    if s1 > s2:
        s1, s2 = s2, s1
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM subject_constraints "
                    "WHERE subject1=:1 AND subject2=:2 AND constraint_type=:3",
                    (s1, s2, ctype)
                )
                if cur.rowcount == 0:
                    return api_error("Constraint not found.", 404)
            conn.commit()
        return jsonify({"message": "Constraint deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# FACULTY AVAILABILITY
# faculty_availability(FACULTY_ID NUMBER, DAY VARCHAR2(10),
#                      SLOT_ID NUMBER)
# Note: no user_id on this table — scoped by faculty_id which is user-owned
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/availability/<int:faculty_id>", methods=["GET"])
def get_availability(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "SELECT day, slot_id FROM faculty_availability "
                    "WHERE faculty_id=:1 ORDER BY day, slot_id",
                    (faculty_id,)
                )
                rows = cur.fetchall()
        return jsonify([{"day": r[0], "slot_id": r[1]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/availability", methods=["POST"])
def add_availability():
    ok, result = validate_json(["faculty_id", "day", "slot_id"])
    if not ok:
        return result

    try:
        fid    = int(result["faculty_id"])
        sid    = int(result["slot_id"])
        day    = str(result["day"]).strip().capitalize()
    except (ValueError, TypeError):
        return api_error("faculty_id and slot_id must be integers.")

    if day not in VALID_DAYS:
        return api_error(f"day must be one of: {', '.join(VALID_DAYS)}")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM faculty WHERE faculty_id=:1 AND user_id=:2",
                    (fid, uid())
                )
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "SELECT day FROM time_slot WHERE slot_id=:1 AND user_id=:2",
                    (sid, uid())
                )
                slot = cur.fetchone()
                if not slot:
                    return api_error("Slot not found.")
                if slot[0] != day:
                    return api_error("Slot day does not match the selected day.")
                cur.execute(
                    "SELECT 1 FROM faculty_availability "
                    "WHERE faculty_id=:1 AND day=:2 AND slot_id=:3",
                    (fid, day, sid)
                )
                if cur.fetchone():
                    return jsonify({"message": "Already marked unavailable."})
                cur.execute(
                    "INSERT INTO faculty_availability (faculty_id, day, slot_id) "
                    "VALUES (:1,:2,:3)",
                    (fid, day, sid)
                )
            conn.commit()
        return jsonify({"message": "Unavailability saved."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/availability/<int:faculty_id>/<day>/<int:slot_id>",
           methods=["DELETE"])
def delete_availability(faculty_id, day, slot_id):
    norm = str(day).strip().capitalize()
    if norm not in VALID_DAYS:
        return api_error(f"day must be one of: {', '.join(VALID_DAYS)}")
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM faculty_availability "
                    "WHERE faculty_id=:1 AND day=:2 AND slot_id=:3",
                    (faculty_id, norm, slot_id)
                )
            conn.commit()
        return jsonify({"message": "Unavailability removed."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# TIMETABLE VIEWS
# timetable(TIMETABLE_ID NOT NULL NUMBER, BATCH_ID, SUBJECT_CODE,
#           FACULTY_ID, ROOM_ID, SLOT_ID, USER_ID NOT NULL)
# ═══════════════════════════════════════════════════════════════════

def _lab_detect(rows, idx, day_col, code_col, slot_col):
    r       = rows[idx]
    day     = r[day_col]
    code    = r[code_col]
    sid_val = r[slot_col]
    if idx > 0:
        pr = rows[idx - 1]
        if (pr[day_col] == day and pr[code_col] == code
                and pr[slot_col] == sid_val - 1):
            return True, 2
    if idx < len(rows) - 1:
        nr = rows[idx + 1]
        if (nr[day_col] == day and nr[code_col] == code
                and nr[slot_col] == sid_val + 1):
            return True, 1
    return False, None


@app.route("/api/timetable/batch/<int:batch_id>", methods=["GET"])
def view_timetable(batch_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM batch WHERE batch_id=:1 AND user_id=:2",
                    (batch_id, uid())
                )
                if not cur.fetchone():
                    return api_error("Batch not found.", 404)
                cur.execute("""
                    SELECT ts.day, ts.start_time, ts.end_time,
                           s.subject_name, s.subject_code,
                           f.initials,     c.room_number,
                           s.lab_sessions, ts.slot_id
                    FROM timetable t
                    LEFT JOIN subject   s  ON s.subject_code = t.subject_code
                                          AND s.user_id      = :2
                    LEFT JOIN faculty   f  ON f.faculty_id   = t.faculty_id
                                          AND f.user_id      = :2
                    LEFT JOIN classroom c  ON c.room_id      = t.room_id
                                          AND c.user_id      = :2
                    JOIN  time_slot     ts ON ts.slot_id     = t.slot_id
                                          AND ts.user_id     = :2
                    WHERE t.batch_id = :1 AND t.user_id = :2
                    ORDER BY
                        CASE ts.day WHEN 'Mon' THEN 1 WHEN 'Tue' THEN 2
                                    WHEN 'Wed' THEN 3 WHEN 'Thu' THEN 4
                                    WHEN 'Fri' THEN 5 END,
                        ts.start_time
                """, (batch_id, uid()))
                rows = cur.fetchall()

        result = []
        for i, r in enumerate(rows):
            lab_sessions = r[7]
            is_lab, lab_part = False, None
            if lab_sessions and lab_sessions > 0:
                is_lab, lab_part = _lab_detect(rows, i, 0, 4, 8)
            result.append({
                "day":          r[0],
                "start_time":   r[1],
                "end_time":     r[2],
                "subject_name": r[3] or "FREE",
                "subject_code": r[4] or "",
                "faculty":      r[5] or "-",
                "room":         r[6] or "-",
                "is_lab":       is_lab,
                "lab_part":     lab_part,
                "lab_sessions": int(lab_sessions) if lab_sessions else 0,
            })
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/timetable/faculty/<int:faculty_id>", methods=["GET"])
def view_faculty_timetable(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT faculty_name FROM faculty "
                    "WHERE faculty_id=:1 AND user_id=:2",
                    (faculty_id, uid())
                )
                row = cur.fetchone()
                if not row:
                    return api_error("Faculty not found.", 404)
                faculty_name = row[0]

                cur.execute("""
                    SELECT ts.day, ts.start_time, ts.end_time,
                           s.subject_name, s.subject_code,
                           b.batch_id,     c.room_number,
                           s.lab_sessions, ts.slot_id
                    FROM timetable t
                    JOIN subject   s  ON s.subject_code = t.subject_code
                                     AND s.user_id      = :2
                    JOIN batch     b  ON b.batch_id     = t.batch_id
                                     AND b.user_id      = :2
                    JOIN classroom c  ON c.room_id      = t.room_id
                                     AND c.user_id      = :2
                    JOIN time_slot ts ON ts.slot_id     = t.slot_id
                                     AND ts.user_id     = :2
                    WHERE t.faculty_id = :1 AND t.user_id = :2
                    ORDER BY
                        CASE ts.day WHEN 'Mon' THEN 1 WHEN 'Tue' THEN 2
                                    WHEN 'Wed' THEN 3 WHEN 'Thu' THEN 4
                                    WHEN 'Fri' THEN 5 END,
                        ts.start_time
                """, (faculty_id, uid()))
                rows = cur.fetchall()

        result_rows = []
        for i, r in enumerate(rows):
            lab_sessions = r[7]
            is_lab, lab_part = False, None
            if lab_sessions and lab_sessions > 0:
                is_lab, lab_part = _lab_detect(rows, i, 0, 4, 8)
            result_rows.append({
                "day":          r[0],
                "start_time":   r[1],
                "end_time":     r[2],
                "subject_name": r[3],
                "subject_code": r[4],
                "batch_id":     r[5],
                "room":         r[6],
                "is_lab":       is_lab,
                "lab_part":     lab_part,
            })

        return jsonify({"faculty_name": faculty_name, "rows": result_rows})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════
# GENERATE
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/generate", methods=["POST"])
def generate_timetable():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                blockers = generation_prerequisites(cur, uid())
                if blockers:
                    return api_error(
                        "Generation prerequisites not met.",
                        400, blockers=blockers
                    )
                success, results, workload, error = \
                    generate_optimized_timetable(conn, cur, uid())

                if not success:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    return jsonify({
                        "error": error or "Solver failed.",
                        "details": results
                    }), 500

            return jsonify({
                "message": "Done!",
                "details": results,
                "workload": workload,
            })
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "trace": traceback.format_exc()}), 500


# ═══════════════════════════════════════════════════════════════════
# RESET  (only this user's data)
# ═══════════════════════════════════════════════════════════════════

@app.route("/api/reset", methods=["POST"])
def reset_database():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM timetable        WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM faculty_subject  WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM batch            WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM faculty          WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM classroom        WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM time_slot        WHERE user_id=:1", (uid(),))
                cur.execute("DELETE FROM subject          WHERE user_id=:1", (uid(),))
                # subject_constraints and faculty_availability have no user_id —
                # they're already orphaned when subjects/faculty are deleted above
                cur.execute("DELETE FROM subject_constraints WHERE subject1 NOT IN "
                            "(SELECT subject_code FROM subject)")
                cur.execute("DELETE FROM faculty_availability WHERE faculty_id NOT IN "
                            "(SELECT faculty_id FROM faculty)")
            conn.commit()
        return jsonify({"message": "Your data has been cleared successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(debug=True, port=5000)