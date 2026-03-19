import sys
import os

# Add the parent directory to sys.path to allow imports from app, database, etc.
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))) 

from database.db_setup import get

def seed_database():
    with get() as conn:
        with conn.cursor() as cur:
            # Clear existing data to avoid Primary Key conflicts
            print("Clearing old data...")
            tables = [
                "timetable",
                "faculty_availability",
                "subject_constraints",
                "faculty_subject",
                "batch",
                "subject",
                "faculty",
                "classroom",
                "time_slot"
            ]
            for table in tables:
                try:
                    cur.execute(f"DELETE FROM {table}")
                except Exception as e:
                    print(f"Warning clearing {table}: {e}")

            print("Inserting Faculty...")
            faculties = [
                (101, "Dr. Alan Turing", "AT", "Professor"),
                (102, "Prof. Ada Lovelace", "AL", "Associate Professor"),
                (103, "Dr. Claude Shannon", "CS", "Assistant Professor"),
                (104, "Prof. Grace Hopper", "GH", "Professor"),
                (105, "Dr. John von Neumann", "JV", "Associate Professor")
            ]
            cur.executemany("INSERT INTO faculty (faculty_id, faculty_name, initials, designation) VALUES (:1, :2, :3, :4)", faculties)

            print("Inserting Subjects...")
            subjects = [
                ("CS101", "Introduction to Programming", 1, 4, 1),
                ("MA101", "Calculus I", 1, 3, 0),
                ("PH101", "Physics Fundamentals", 1, 3, 1),
                ("CS201", "Data Structures & Algorithms", 3, 4, 2),
                ("EE201", "Digital Logic Design", 3, 3, 1),
                ("MA201", "Discrete Mathematics", 3, 4, 0)
            ]
            cur.executemany("INSERT INTO subject (subject_code, subject_name, semester, theory_credits, lab_sessions) VALUES (:1, :2, :3, :4, :5)", subjects)

            print("Inserting Batches...")
            batches = [
                (1, "CS-A Sem 1", 1),
                (2, "CS-B Sem 1", 1),
                (3, "CS-A Sem 3", 3)
            ]
            cur.executemany("INSERT INTO batch (batch_id, batch_name, semester) VALUES (:1, :2, :3)", batches)

            print("Inserting Classrooms...")
            classrooms = [
                (101, "Room A-1", 60),
                (102, "Room A-2", 60),
                (201, "Room B-1", 80),
                (301, "Lab 1", 30),
                (302, "Lab 2", 30)
            ]
            cur.executemany("INSERT INTO classroom (room_id, room_number, capacity) VALUES (:1, :2, :3)", classrooms)

            print("Inserting Assignments...")
            assignments = [
                (101, "CS101"),
                (102, "MA101"),
                (103, "PH101"),
                (104, "CS201"),
                (105, "EE201"),
                (102, "MA201")
            ]
            cur.executemany("INSERT INTO faculty_subject (faculty_id, subject_code) VALUES (:1, :2)", assignments)

        conn.commit()
        print("Database seeded successfully with dummy data!")

if __name__ == "__main__":
    seed_database()
