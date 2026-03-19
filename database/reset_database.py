import sys
import os

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.db_setup import get

connection = get()
cursor = connection.cursor()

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
        cursor.execute(f"DELETE FROM {table}")
    except Exception as e:
        print(f"Warning clearing {table}: {e}")

connection.commit()

print("Database cleared successfully!")

cursor.close()
connection.close()
