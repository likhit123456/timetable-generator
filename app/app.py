from flask import Flask, jsonify, request, render_template, session, redirect, url_for
import oracledb
import sys
import os
import functools
from pathlib import Path

# Add parent directory to path to import generator
sys.path.insert(0, str(Path(__file__).parent.parent))
from generator.timetable_engine import generate_optimized_timetable
from database.db_setup import get

app = Flask(__name__)
# Secret key for session signing — set via env var in production
app.secret_key = os.environ.get("TIMETABLE_SECRET", "tms-dev-secret-likhit-jayanth-2024")

BREAK_TIMES = ["10:00", "13:30"]
VALID_DAYS  = ["Mon", "Tue", "Wed", "Thu", "Fri"]

# Hardcoded credentials — replace with DB-backed auth if needed
USERS = {
    "admin":   "admin123",
    "likhit":  "likhit123",
    "jayanth": "jayanth123",
}

# ─────────────────────────────────────────
# HELPER FUNCTIONS
# ─────────────────────────────────────────
def validate_json(required_keys):
    data = request.get_json(silent=True)
    if not data:
        return False, (jsonify({"error": "Request body must be JSON."}), 400)
    missing_keys = [key for key in required_keys if key not in data]
    if missing_keys:
        return False, (jsonify({"error": f"Missing required keys: {', '.join(missing_keys)}"}), 400)
    return True, data


def api_error(message, status_code=400, **extra):
    payload = {"error": message}
    payload.update(extra)
    return jsonify(payload), status_code


def login_required(f):
    """Decorator — redirects to /login for browser requests, returns 401 for API calls."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorised. Please log in."}), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


def ensure_supporting_tables(cur):
    """Create optional support tables if they do not already exist."""
    ddl_statements = [
        """
        CREATE TABLE subject_constraints (
            subject1 VARCHAR2(20) NOT NULL,
            subject2 VARCHAR2(20) NOT NULL,
            constraint_type VARCHAR2(30) NOT NULL,
            CONSTRAINT pk_subject_constraints PRIMARY KEY (subject1, subject2, constraint_type)
        )
        """,
        """
        CREATE TABLE faculty_availability (
            faculty_id NUMBER NOT NULL,
            day VARCHAR2(3) NOT NULL,
            slot_id NUMBER NOT NULL,
            CONSTRAINT pk_faculty_availability PRIMARY KEY (faculty_id, day, slot_id)
        )
        """
    ]
    for ddl in ddl_statements:
        try:
            cur.execute(ddl)
        except oracledb.DatabaseError as e:
            err = e.args[0] if e.args else None
            if getattr(err, "code", None) != 955:
                raise


def constraint_id(subject1, subject2, ctype):
    return f"{subject1}::{subject2}::{ctype}"


def parse_constraint_id(cid):
    parts = str(cid).split("::")
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def generation_prerequisites(cur):
    """
    Check mandatory data exists before generation.
    NOTE: time_slot is intentionally NOT checked — the engine repopulates it
    on every run (DELETE + INSERT), so checking beforehand would block a
    fresh database that has never been generated.
    """
    blockers = []

    cur.execute("SELECT COUNT(*) FROM batch")
    if cur.fetchone()[0] == 0:
        blockers.append("No batches configured.")

    cur.execute("SELECT COUNT(*) FROM subject")
    if cur.fetchone()[0] == 0:
        blockers.append("No subjects configured.")

    cur.execute("SELECT COUNT(*) FROM faculty")
    if cur.fetchone()[0] == 0:
        blockers.append("No faculty configured.")

    cur.execute("SELECT COUNT(*) FROM classroom")
    if cur.fetchone()[0] == 0:
        blockers.append("No classrooms configured.")

    cur.execute("""
        SELECT s.subject_code
        FROM subject s
        LEFT JOIN faculty_subject fs ON fs.subject_code = s.subject_code
        WHERE fs.faculty_id IS NULL
        ORDER BY s.subject_code
    """)
    unassigned_subjects = [r[0] for r in cur.fetchall()]
    if unassigned_subjects:
        blockers.append("Unassigned subjects: " + ", ".join(unassigned_subjects))

    return blockers


# ─────────────────────────────────────────
# AUTH ROUTES
# ─────────────────────────────────────────
@app.route("/login")
def login_page():
    if session.get("logged_in"):
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400
    username = str(data.get("username", "")).strip().lower()
    password = str(data.get("password", ""))
    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400
    # Check credentials
    expected = USERS.get(username)
    if expected and expected == password:
        session["logged_in"] = True
        session["username"]  = username
        session.permanent    = True
        return jsonify({"success": True, "username": username})
    return jsonify({"error": "Invalid username or password."}), 401


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"success": True})


@app.before_request
def require_login():
    """Block all API routes (except /api/login) when not logged in."""
    public = {"/api/login", "/login"}
    if request.path in public:
        return
    if request.path.startswith("/api/") and not session.get("logged_in"):
        return jsonify({"error": "Unauthorised. Please log in."}), 401


# ─────────────────────────────────────────
# HOME  (protected)
# ─────────────────────────────────────────
@app.route("/")
@login_required
def index():
    return render_template("index.html")


# ─────────────────────────────────────────
# FACULTY
# ─────────────────────────────────────────
@app.route("/api/faculty", methods=["GET"])
def get_faculty():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT faculty_id, faculty_name, initials, designation FROM faculty ORDER BY faculty_id")
                rows = cur.fetchall()
                return jsonify([{"faculty_id": r[0], "faculty_name": r[1], "initials": r[2], "designation": r[3]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/faculty", methods=["POST"])
def add_faculty():
    is_valid, result = validate_json(["faculty_id", "faculty_name", "initials", "designation"])
    if not is_valid:
        return result
    d = result

    valid_designations = {"Professor", "Associate Professor", "Assistant Professor"}
    if d["designation"] not in valid_designations:
        return api_error(f"Invalid designation. Must be one of: {', '.join(valid_designations)}")

    try:
        faculty_id = int(d["faculty_id"])
    except (ValueError, TypeError):
        return api_error("faculty_id must be a valid integer.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if cur.fetchone():
                    return jsonify({"error": "Faculty ID already exists!"}), 400
                cur.execute(
                    "INSERT INTO faculty (faculty_id, faculty_name, initials, designation) VALUES (:1,:2,:3,:4)",
                    (faculty_id, d["faculty_name"], d["initials"], d["designation"])
                )
            conn.commit()
            return jsonify({"message": "Faculty added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/faculty/<int:faculty_id>", methods=["DELETE"])
def delete_faculty(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if not cur.fetchone():
                    return jsonify({"error": "Faculty not found!"}), 404
                ensure_supporting_tables(cur)
                cur.execute("DELETE FROM timetable WHERE faculty_id = :1", (faculty_id,))
                cur.execute("DELETE FROM faculty_subject WHERE faculty_id = :1", (faculty_id,))
                cur.execute("DELETE FROM faculty_availability WHERE faculty_id = :1", (faculty_id,))
                cur.execute("DELETE FROM faculty WHERE faculty_id = :1", (faculty_id,))
            conn.commit()
            return jsonify({"message": "Faculty deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# SUBJECT

@app.route("/api/faculty/<int:faculty_id>", methods=["PUT"])
def update_faculty(faculty_id):
    is_valid, result = validate_json(["faculty_name", "initials", "designation"])
    if not is_valid:
        return result
    d = result
    valid_designations = {"Professor", "Associate Professor", "Assistant Professor"}
    if d["designation"] not in valid_designations:
        return api_error("Invalid designation.")
    name     = str(d["faculty_name"]).strip()
    initials = str(d["initials"]).strip().upper()
    if not name or not initials:
        return api_error("Name and initials cannot be empty.")
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "UPDATE faculty SET faculty_name=:1, initials=:2, designation=:3 WHERE faculty_id=:4",
                    (name, initials, d["designation"], faculty_id)
                )
            conn.commit()
        return jsonify({"message": "Faculty updated successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
@app.route("/api/subject", methods=["GET"])
def get_subjects():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT subject_code, subject_name, semester, theory_credits, lab_sessions FROM subject ORDER BY semester")
                rows = cur.fetchall()
                return jsonify([{"subject_code": r[0], "subject_name": r[1], "semester": r[2], "theory_credits": r[3], "lab_sessions": r[4]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/subject", methods=["POST"])
def add_subject():
    is_valid, result = validate_json(["subject_code", "subject_name", "semester", "theory_credits", "lab_sessions"])
    if not is_valid:
        return result
    d = result

    try:
        code = str(d["subject_code"]).upper().strip()
        semester = int(d["semester"])
        theory_credits = int(d["theory_credits"])
        lab_sessions = int(d["lab_sessions"])
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid data types for numeric fields."}), 400

    if not (1 <= semester <= 8):
        return jsonify({"error": "Semester must be between 1 and 8"}), 400
    if theory_credits < 0 or lab_sessions < 0:
        return jsonify({"error": "Credits/sessions cannot be negative"}), 400
    if theory_credits == 0 and lab_sessions == 0:
        return jsonify({"error": "Subject must have at least one theory credit or lab session"}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (code,))
                if cur.fetchone():
                    return jsonify({"error": "Subject already exists!"}), 400
                cur.execute(
                    "INSERT INTO subject (subject_code, subject_name, semester, theory_credits, lab_sessions) VALUES (:1,:2,:3,:4,:5)",
                    (code, d["subject_name"], semester, theory_credits, lab_sessions)
                )
            conn.commit()
            return jsonify({"message": "Subject added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/subject/<subject_code>", methods=["DELETE"])
def delete_subject(subject_code):
    try:
        subject_code = str(subject_code).upper()
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (subject_code,))
                if not cur.fetchone():
                    return jsonify({"error": "Subject not found!"}), 404
                ensure_supporting_tables(cur)
                cur.execute("DELETE FROM timetable WHERE subject_code = :1", (subject_code,))
                cur.execute("DELETE FROM faculty_subject WHERE subject_code = :1", (subject_code,))
                cur.execute("DELETE FROM subject_constraints WHERE subject1 = :1 OR subject2 = :1", (subject_code,))
                cur.execute("DELETE FROM subject WHERE subject_code = :1", (subject_code,))
            conn.commit()
            return jsonify({"message": "Subject deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# CLASSROOM

@app.route("/api/subject/<subject_code>", methods=["PUT"])
def update_subject(subject_code):
    is_valid, result = validate_json(["subject_name", "semester", "theory_credits", "lab_sessions"])
    if not is_valid:
        return result
    d = result
    try:
        code   = str(subject_code).strip().upper()
        name   = str(d["subject_name"]).strip()
        sem    = int(d["semester"])
        theory = int(d["theory_credits"])
        lab    = int(d["lab_sessions"])
        if not name:
            return api_error("Subject name cannot be empty.")
        if not (1 <= sem <= 8):
            return api_error("Semester must be 1–8.")
        if theory < 0 or lab < 0:
            return api_error("Credits/sessions cannot be negative.")
        if theory == 0 and lab == 0:
            return api_error("Subject must have at least one theory credit or lab session.")
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (code,))
                if not cur.fetchone():
                    return api_error("Subject not found.", 404)
                cur.execute(
                    "UPDATE subject SET subject_name=:1, semester=:2, theory_credits=:3, lab_sessions=:4 WHERE subject_code=:5",
                    (name, sem, theory, lab, code)
                )
            conn.commit()
        return jsonify({"message": "Subject updated successfully!"})
    except (ValueError, TypeError):
        return api_error("semester, theory_credits, and lab_sessions must be integers.")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
@app.route("/api/classroom", methods=["GET"])
def get_classrooms():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT room_id, room_number, capacity FROM classroom ORDER BY room_id")
                rows = cur.fetchall()
                return jsonify([{"room_id": r[0], "room_number": r[1], "capacity": r[2]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/classroom", methods=["POST"])
def add_classroom():
    is_valid, result = validate_json(["room_id", "room_number", "capacity"])
    if not is_valid:
        return result
    d = result

    try:
        room_id = int(d["room_id"])
        capacity = int(d["capacity"])
    except (ValueError, TypeError):
        return jsonify({"error": "room_id and capacity must be valid integers"}), 400

    if capacity <= 0:
        return jsonify({"error": "Capacity must be a positive number"}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM classroom WHERE room_id = :1", (room_id,))
                if cur.fetchone():
                    return jsonify({"error": "Room ID already exists!"}), 400
                cur.execute("INSERT INTO classroom VALUES (:1,:2,:3)", (room_id, d["room_number"], capacity))
            conn.commit()
            return jsonify({"message": "Classroom added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/classroom/<int:room_id>", methods=["DELETE"])
def delete_classroom(room_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM classroom WHERE room_id = :1", (room_id,))
                if not cur.fetchone():
                    return jsonify({"error": "Classroom not found!"}), 404
                cur.execute("DELETE FROM timetable WHERE room_id = :1", (room_id,))
                cur.execute("DELETE FROM classroom WHERE room_id = :1", (room_id,))
            conn.commit()
            return jsonify({"message": "Classroom deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# TIME SLOT

@app.route("/api/classroom/<int:room_id>", methods=["PUT"])
def update_classroom(room_id):
    is_valid, result = validate_json(["room_number", "capacity"])
    if not is_valid:
        return result
    d = result
    try:
        room_number = str(d["room_number"]).strip()
        capacity    = int(d["capacity"])
        if not room_number:
            return api_error("Room number cannot be empty.")
        if capacity <= 0:
            return api_error("Capacity must be a positive integer.")
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM classroom WHERE room_id = :1", (room_id,))
                if not cur.fetchone():
                    return api_error("Classroom not found.", 404)
                cur.execute(
                    "UPDATE classroom SET room_number=:1, capacity=:2 WHERE room_id=:3",
                    (room_number, capacity, room_id)
                )
            conn.commit()
        return jsonify({"message": "Classroom updated successfully!"})
    except (ValueError, TypeError):
        return api_error("capacity must be an integer.")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
@app.route("/api/timeslot", methods=["GET"])
def get_timeslots():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                # Auto-populate if empty so the UI always has slots to display
                cur.execute("SELECT COUNT(*) FROM time_slot")
                if cur.fetchone()[0] == 0:
                    days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
                    standard_slots = [
                        ("08:00", "09:00"), ("09:00", "10:00"), ("10:00", "10:30"),
                        ("10:30", "11:30"), ("11:30", "12:30"), ("12:30", "13:30"),
                        ("13:30", "14:00"), ("14:00", "15:00"), ("15:00", "16:00")
                    ]
                    slot_id = 1
                    for day in days:
                        for start, end in standard_slots:
                            cur.execute(
                                "INSERT INTO time_slot (slot_id, day, start_time, end_time) VALUES (:1, :2, :3, :4)",
                                (slot_id, day, start, end)
                            )
                            slot_id += 1
                    conn.commit()

                cur.execute("SELECT slot_id, day, start_time, end_time FROM time_slot ORDER BY slot_id")
                rows = cur.fetchall()
                return jsonify([{"slot_id": r[0], "day": r[1], "start_time": r[2], "end_time": r[3]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/timeslot", methods=["POST"])
def add_timeslot():
    is_valid, result = validate_json(["slot_id", "day", "start_time", "end_time"])
    if not is_valid:
        return result
    d = result

    day = str(d["day"]).capitalize()
    if day not in VALID_DAYS:
        return jsonify({"error": "Invalid day!"}), 400
    if d["start_time"] in BREAK_TIMES:
        return jsonify({"error": "This time is reserved for break."}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM time_slot WHERE slot_id = :1", (d["slot_id"],))
                if cur.fetchone():
                    return jsonify({"error": "Slot ID already exists!"}), 400
                cur.execute("INSERT INTO time_slot VALUES (:1,:2,:3,:4)", (d["slot_id"], day, d["start_time"], d["end_time"]))
            conn.commit()
            return jsonify({"message": "Time slot added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/timeslot/<int:slot_id>", methods=["DELETE"])
def delete_timeslot(slot_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM time_slot WHERE slot_id = :1", (slot_id,))
                if not cur.fetchone():
                    return jsonify({"error": "Time slot not found!"}), 404
                ensure_supporting_tables(cur)
                cur.execute("DELETE FROM timetable WHERE slot_id = :1", (slot_id,))
                cur.execute("DELETE FROM faculty_availability WHERE slot_id = :1", (slot_id,))
                cur.execute("DELETE FROM time_slot WHERE slot_id = :1", (slot_id,))
            conn.commit()
            return jsonify({"message": "Time slot deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# BATCH
# ─────────────────────────────────────────
@app.route("/api/batch", methods=["GET"])
def get_batches():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT batch_id, batch_name, semester FROM batch ORDER BY semester")
                rows = cur.fetchall()
                return jsonify([{"batch_id": r[0], "batch_name": r[1], "semester": r[2]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/batch", methods=["POST"])
def add_batch():
    is_valid, result = validate_json(["batch_id", "batch_name", "semester"])
    if not is_valid:
        return result
    d = result

    try:
        batch_id = int(d["batch_id"])
        semester = int(d["semester"])
    except (ValueError, TypeError):
        return jsonify({"error": "batch_id and semester must be valid integers"}), 400

    if not (1 <= semester <= 8):
        return jsonify({"error": "Semester must be between 1 and 8"}), 400

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM batch WHERE batch_id = :1", (batch_id,))
                if cur.fetchone():
                    return jsonify({"error": "Batch ID already exists!"}), 400
                cur.execute("INSERT INTO batch VALUES (:1,:2,:3)", (batch_id, d["batch_name"], semester))
            conn.commit()
            return jsonify({"message": "Batch added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/batch/<int:batch_id>", methods=["DELETE"])
def delete_batch(batch_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM batch WHERE batch_id = :1", (batch_id,))
                if not cur.fetchone():
                    return jsonify({"error": "Batch not found!"}), 404
                cur.execute("DELETE FROM timetable WHERE batch_id = :1", (batch_id,))
                cur.execute("DELETE FROM batch WHERE batch_id = :1", (batch_id,))
            conn.commit()
            return jsonify({"message": "Batch deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# ASSIGN FACULTY

@app.route("/api/batch/<int:batch_id>", methods=["PUT"])
def update_batch(batch_id):
    is_valid, result = validate_json(["batch_name", "semester"])
    if not is_valid:
        return result
    d = result
    try:
        name = str(d["batch_name"]).strip()
        sem  = int(d["semester"])
        if not name:
            return api_error("Batch name cannot be empty.")
        if not (1 <= sem <= 8):
            return api_error("Semester must be 1–8.")
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM batch WHERE batch_id = :1", (batch_id,))
                if not cur.fetchone():
                    return api_error("Batch not found.", 404)
                cur.execute(
                    "UPDATE batch SET batch_name=:1, semester=:2 WHERE batch_id=:3",
                    (name, sem, batch_id)
                )
            conn.commit()
        return jsonify({"message": "Batch updated successfully!"})
    except (ValueError, TypeError):
        return api_error("semester must be an integer.")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# ASSIGN FACULTY TO SUBJECT
# ─────────────────────────────────────────
@app.route("/api/assign", methods=["GET"])
def get_assignments():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT fs.faculty_id, f.faculty_name, fs.subject_code, s.subject_name
                    FROM faculty_subject fs
                    JOIN faculty f ON fs.faculty_id = f.faculty_id
                    JOIN subject s ON fs.subject_code = s.subject_code
                    ORDER BY fs.faculty_id
                """)
                rows = cur.fetchall()
                return jsonify([{"faculty_id": r[0], "faculty_name": r[1], "subject_code": r[2], "subject_name": r[3]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/assign", methods=["POST"])
def assign_faculty():
    is_valid, result = validate_json(["faculty_id", "subject_code"])
    if not is_valid:
        return result
    d = result

    try:
        faculty_id = int(d["faculty_id"])
    except (ValueError, TypeError):
        return jsonify({"error": "faculty_id must be a valid integer"}), 400

    code = str(d["subject_code"]).upper().strip()

    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if not cur.fetchone():
                    return jsonify({"error": "Faculty does not exist!"}), 404
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (code,))
                if not cur.fetchone():
                    return jsonify({"error": "Subject does not exist!"}), 404
                cur.execute("SELECT 1 FROM faculty_subject WHERE subject_code = :1", (code,))
                if cur.fetchone():
                    return jsonify({"error": "A faculty is already assigned to this subject!"}), 400
                cur.execute("INSERT INTO faculty_subject VALUES (:1,:2)", (faculty_id, code))
            conn.commit()
            return jsonify({"message": "Faculty assigned successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/assign/<int:faculty_id>/<subject_code>", methods=["DELETE"])
def delete_assignment(faculty_id, subject_code):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM faculty_subject WHERE faculty_id = :1 AND subject_code = :2",
                    (faculty_id, str(subject_code).upper())
                )
            conn.commit()
            return jsonify({"message": "Assignment deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# CONSTRAINTS
# ─────────────────────────────────────────
@app.route("/api/constraint", methods=["GET"])
def get_constraints():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute("SELECT subject1, subject2, constraint_type FROM subject_constraints ORDER BY subject1, subject2")
                rows = cur.fetchall()
                return jsonify([{"id": constraint_id(r[0], r[1], r[2]), "s1": r[0], "s2": r[1], "type": r[2]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/constraint", methods=["POST"])
def add_constraint():
    try:
        is_valid, result = validate_json(["s1", "s2", "type"])
        if not is_valid:
            return result

        s1 = str(result.get("s1", "")).upper().strip()
        s2 = str(result.get("s2", "")).upper().strip()
        ctype = str(result.get("type", "")).strip()

        if s1 == s2:
            return api_error("Constraint subjects must be different.")
        if ctype not in {"not_consecutive", "consecutive"}:
            return api_error("Invalid constraint type.")

        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (s1,))
                if not cur.fetchone():
                    return api_error(f"Subject does not exist: {s1}")
                cur.execute("SELECT 1 FROM subject WHERE subject_code = :1", (s2,))
                if not cur.fetchone():
                    return api_error(f"Subject does not exist: {s2}")
                # Canonical ordering prevents symmetric duplicates
                if s1 > s2:
                    s1, s2 = s2, s1
                cur.execute(
                    "SELECT 1 FROM subject_constraints WHERE subject1 = :1 AND subject2 = :2 AND constraint_type = :3",
                    (s1, s2, ctype)
                )
                if cur.fetchone():
                    return api_error("Constraint already exists.")
                cur.execute(
                    "INSERT INTO subject_constraints (subject1, subject2, constraint_type) VALUES (:1, :2, :3)",
                    (s1, s2, ctype)
                )
            conn.commit()
        return jsonify({"message": "Constraint added successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/constraint/<cid>", methods=["DELETE"])
def delete_constraint(cid):
    try:
        parsed = parse_constraint_id(cid)
        if not parsed:
            return api_error("Invalid constraint id.")
        s1, s2, ctype = parsed
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute(
                    "DELETE FROM subject_constraints WHERE subject1 = :1 AND subject2 = :2 AND constraint_type = :3",
                    (s1, s2, ctype)
                )
            conn.commit()
        return jsonify({"message": "Constraint deleted successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# FACULTY AVAILABILITY
# ─────────────────────────────────────────
@app.route("/api/availability/<int:faculty_id>", methods=["GET"])
def get_faculty_availability(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute(
                    "SELECT day, slot_id FROM faculty_availability WHERE faculty_id = :1 ORDER BY day, slot_id",
                    (faculty_id,)
                )
                rows = cur.fetchall()
        return jsonify([{"day": r[0], "slot_id": r[1]} for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/availability", methods=["POST"])
def add_faculty_availability():
    is_valid, result = validate_json(["faculty_id", "day", "slot_id"])
    if not is_valid:
        return result

    try:
        faculty_id = int(result["faculty_id"])
        slot_id = int(result["slot_id"])
    except (ValueError, TypeError):
        return api_error("faculty_id and slot_id must be integers.")

    day = str(result["day"]).capitalize().strip()
    if day not in VALID_DAYS:
        return api_error("Invalid day.")

    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute("SELECT 1 FROM faculty WHERE faculty_id = :1", (faculty_id,))
                if not cur.fetchone():
                    return api_error("Faculty not found.", 404)
                cur.execute("SELECT day FROM time_slot WHERE slot_id = :1", (slot_id,))
                slot = cur.fetchone()
                if not slot:
                    return api_error("Invalid slot id.")
                if slot[0] != day:
                    return api_error("Slot day does not match selected day.")
                cur.execute(
                    "SELECT 1 FROM faculty_availability WHERE faculty_id = :1 AND day = :2 AND slot_id = :3",
                    (faculty_id, day, slot_id)
                )
                if cur.fetchone():
                    return jsonify({"message": "Already marked unavailable."})
                cur.execute(
                    "INSERT INTO faculty_availability (faculty_id, day, slot_id) VALUES (:1, :2, :3)",
                    (faculty_id, day, slot_id)
                )
            conn.commit()
        return jsonify({"message": "Faculty unavailability saved."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/availability/<int:faculty_id>/<day>/<int:slot_id>", methods=["DELETE"])
def delete_faculty_availability(faculty_id, day, slot_id):
    try:
        normalized_day = str(day).capitalize().strip()
        if normalized_day not in VALID_DAYS:
            return api_error("Invalid day.")
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                cur.execute(
                    "DELETE FROM faculty_availability WHERE faculty_id = :1 AND day = :2 AND slot_id = :3",
                    (faculty_id, normalized_day, slot_id)
                )
            conn.commit()
        return jsonify({"message": "Faculty unavailability removed."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# VIEW TIMETABLE (by batch)
# ─────────────────────────────────────────
@app.route("/api/timetable/batch/<int:batch_id>", methods=["GET"])
def view_timetable(batch_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM batch WHERE batch_id = :1", (batch_id,))
                if not cur.fetchone():
                    return api_error("Batch not found.", 404)

                # Fetch all timetable rows for this batch, ordered by day + time.
                # We also pull lab_sessions so we can identify lab-capable subjects,
                # and slot_id so we can detect consecutive same-subject pairs.
                cur.execute("""
                    SELECT ts.day, ts.start_time, ts.end_time,
                           s.subject_name, s.subject_code,
                           f.initials, c.room_number,
                           s.lab_sessions, ts.slot_id
                    FROM timetable t
                    LEFT JOIN subject   s  ON t.subject_code = s.subject_code
                    LEFT JOIN faculty   f  ON t.faculty_id   = f.faculty_id
                    LEFT JOIN classroom c  ON t.room_id      = c.room_id
                    JOIN  time_slot     ts ON t.slot_id      = ts.slot_id
                    WHERE t.batch_id = :1
                    ORDER BY
                        CASE ts.day
                            WHEN 'Mon' THEN 1 WHEN 'Tue' THEN 2 WHEN 'Wed' THEN 3
                            WHEN 'Thu' THEN 4 WHEN 'Fri' THEN 5
                        END,
                        ts.start_time
                """, (batch_id,))
                rows = cur.fetchall()

                # Detect lab pairs: two consecutive rows on the same day with
                # the same subject_code are the two halves of a lab block.
                # We tag both with is_lab=True and lab_part=1 or 2.
                result = []
                for idx, r in enumerate(rows):
                    day, start, end, subj_name, subj_code, initials, room, lab_sessions, slot_id = r

                    # Determine if this slot is part of a lab pair by checking
                    # whether the adjacent row (same day, same subject) is consecutive.
                    is_lab = False
                    lab_part = None  # 1 = first half, 2 = second half

                    if lab_sessions and lab_sessions > 0:
                        # Check previous row
                        if idx > 0:
                            pr = rows[idx - 1]
                            if (pr[0] == day and pr[4] == subj_code
                                    and int(pr[8]) == int(slot_id) - 1):
                                is_lab = True
                                lab_part = 2
                        # Check next row
                        if not is_lab and idx < len(rows) - 1:
                            nr = rows[idx + 1]
                            if (nr[0] == day and nr[4] == subj_code
                                    and int(nr[8]) == int(slot_id) + 1):
                                is_lab = True
                                lab_part = 1

                    result.append({
                        "day":          day,
                        "start_time":   start,
                        "end_time":     end,
                        "subject_name": subj_name or "FREE",
                        "subject_code": subj_code or "",
                        "faculty":      initials or "-",
                        "room":         room or "-",
                        "is_lab":       is_lab,
                        "lab_part":     lab_part,
                        "lab_sessions": int(lab_sessions) if lab_sessions else 0,
                    })

                return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# VIEW TIMETABLE (by faculty)
# ─────────────────────────────────────────
@app.route("/api/timetable/faculty/<int:faculty_id>", methods=["GET"])
def view_faculty_timetable(faculty_id):
    try:
        with get() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT faculty_name FROM faculty WHERE faculty_id = :1", (faculty_id,))
                row = cur.fetchone()
                if not row:
                    return api_error("Faculty not found.", 404)
                faculty_name = row[0]

                cur.execute("""
                    SELECT ts.day, ts.start_time, ts.end_time,
                           s.subject_name, s.subject_code,
                           b.batch_id, c.room_number,
                           s.lab_sessions, ts.slot_id
                    FROM timetable t
                    JOIN subject   s  ON t.subject_code = s.subject_code
                    JOIN batch     b  ON t.batch_id     = b.batch_id
                    JOIN classroom c  ON t.room_id      = c.room_id
                    JOIN time_slot ts ON t.slot_id      = ts.slot_id
                    WHERE t.faculty_id = :1
                    ORDER BY
                        CASE ts.day
                            WHEN 'Mon' THEN 1 WHEN 'Tue' THEN 2 WHEN 'Wed' THEN 3
                            WHEN 'Thu' THEN 4 WHEN 'Fri' THEN 5
                        END,
                        ts.start_time
                """, (faculty_id,))
                rows = cur.fetchall()

                result_rows = []
                for idx, r in enumerate(rows):
                    day, start, end, subj_name, subj_code, batch_id, room, lab_sessions, slot_id = r

                    is_lab = False
                    lab_part = None
                    if lab_sessions and lab_sessions > 0:
                        if idx > 0:
                            pr = rows[idx - 1]
                            if (pr[0] == day and pr[4] == subj_code
                                    and int(pr[8]) == int(slot_id) - 1):
                                is_lab = True
                                lab_part = 2
                        if not is_lab and idx < len(rows) - 1:
                            nr = rows[idx + 1]
                            if (nr[0] == day and nr[4] == subj_code
                                    and int(nr[8]) == int(slot_id) + 1):
                                is_lab = True
                                lab_part = 1

                    result_rows.append({
                        "day":          day,
                        "start_time":   start,
                        "end_time":     end,
                        "subject_name": subj_name,
                        "subject_code": subj_code,
                        "batch_id":     batch_id,
                        "room":         room,
                        "is_lab":       is_lab,
                        "lab_part":     lab_part,
                    })

                return jsonify({
                    "faculty_name": faculty_name,
                    "rows": result_rows,
                })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────
# GENERATE TIMETABLE
# ─────────────────────────────────────────
@app.route("/api/generate", methods=["POST"])
def generate_timetable():
    """
    KEY FIXES applied here:

    BUG 1 — time_slot prerequisite removed:
        The engine deletes and repopulates time_slot on every run.
        Checking for an empty time_slot before calling the engine always
        blocked generation on a freshly seeded database.

    BUG 2 — double conn.commit() removed:
        generate_optimized_timetable() calls conn.commit() internally.
        The original code called conn.commit() again after the engine
        returned, inside the outer `with conn.cursor()` block. This caused
        a double-commit / transaction conflict on oracledb thin mode,
        leaving the timetable table empty even when the engine reported success.
        Fix: engine owns the commit; app.py does NOT call commit here.

    BUG 3 — safe rollback on failure:
        The rollback is attempted in a try/except so a closed-cursor state
        after an engine exception doesn't mask the real error.
    """
    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)

                blockers = generation_prerequisites(cur)
                if blockers:
                    return api_error(
                        "Generation prerequisites not met.",
                        400,
                        blockers=blockers
                    )

                success, results, workload, error = generate_optimized_timetable(conn, cur)

                if not success:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    return jsonify({
                        "error": error or "Solver failed — no solution found.",
                        "details": results
                    }), 500

            # engine already committed — no conn.commit() here
            return jsonify({
                "message": "Done!",
                "details": results,
                "workload": workload
            })

    except Exception as e:
        import traceback
        return jsonify({
            "error": str(e),
            "trace": traceback.format_exc()
        }), 500


# ─────────────────────────────────────────
# RESET DATABASE
# ─────────────────────────────────────────
@app.route("/api/reset", methods=["POST"])
def reset_database():
    try:
        with get() as conn:
            with conn.cursor() as cur:
                ensure_supporting_tables(cur)
                for table in [
                    "timetable", "faculty_availability", "subject_constraints",
                    "faculty_subject", "batch", "subject", "faculty",
                    "classroom", "time_slot"
                ]:
                    try:
                        cur.execute(f"DELETE FROM {table}")
                    except Exception as e:
                        print(f"Warning clearing {table}: {e}")
            conn.commit()
            return jsonify({"message": "Database cleared successfully!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(debug=True, port=5000)