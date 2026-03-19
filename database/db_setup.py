import oracledb

def get():
    return oracledb.connect(
        user="timetable",
        password="project",
        dsn="localhost:1521/XEPDB1"
    )

