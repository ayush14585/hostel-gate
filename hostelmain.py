"""
JNV Student Movement System - BACKEND (FastAPI)  -  version 3
Roles: superadmin (creates schools), admin (school office), teacher (writes remarks),
       guard (gate), parent (read-only + leave request)
Run:  uvicorn main:app --host 0.0.0.0 --port 8000

How the gate works in this version (no face recognition):
  1. Guard looks up the student and enters the PIN given by the person at the gate.
  2. After a correct PIN, the registered guardian photos appear for the guard.
  3. Guard compares them with the person and a live photo, then presses
     "matches" (and picks who it is) or "does NOT match". Both decisions are recorded.

Optional environment variables:
  SECRET_KEY            key that signs logins. If not set, one is created once in ./.secret_key
  SUPERADMIN_USER       first-run super admin name (default: superadmin)
  SUPERADMIN_PASSWORD   first-run super admin password (if not set, a random one is printed once)
  REPORT_BY             default time (HH:MM) a student must be back on the last day of leave (default 18:00)
  DATABASE_URL, UPLOAD_DIR
"""
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Literal, Optional

import jwt
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from PIL import Image
from pydantic import BaseModel
from sqlalchemy import (Column, Date, DateTime, Float, ForeignKey, Integer,
                        String, Text, UniqueConstraint, create_engine, func, inspect)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ----------------------------------------------------------------- config
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
BASE_DIR = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./jnv.db").replace("postgres://", "postgresql://")
UPLOADS = Path(os.getenv("UPLOAD_DIR", "./uploads"))
UPLOADS.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD = 5 * 1024 * 1024
GATE_TOKEN_SECONDS = 300      # after the PIN is accepted, the guard has 5 minutes to decide
PIN_TRIES = 5                 # wrong PINs allowed before a 10-minute lock


def parse_hhmm(s: str) -> dt.time:
    h, m = str(s).strip().split(":")
    return dt.time(int(h), int(m))


try:
    DEFAULT_REPORT_BY = parse_hhmm(os.getenv("REPORT_BY", "18:00"))
except ValueError:
    print("[!] REPORT_BY must look like 18:00. Using 18:00.")
    DEFAULT_REPORT_BY = dt.time(18, 0)


def load_secret_key() -> str:
    """Use SECRET_KEY if set; otherwise create one once and keep it, so logins survive a restart."""
    env = os.getenv("SECRET_KEY")
    if env:
        return env
    f = BASE_DIR / ".secret_key"
    try:
        if f.exists() and f.read_text().strip():
            return f.read_text().strip()
        key = secrets.token_hex(32)
        f.write_text(key)
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass
        return key
    except OSError:
        print("[!] Cannot save a secret key file. Set the SECRET_KEY environment variable, "
              "otherwise everyone is logged out whenever the server restarts.")
        return secrets.token_hex(32)


SECRET_KEY = load_secret_key()


def now():
    return dt.datetime.now(IST).replace(tzinfo=None)


def today():
    return dt.datetime.now(IST).date()


engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False)
Base = declarative_base()


# ----------------------------------------------------------------- models
class School(Base):
    __tablename__ = "schools"
    id = Column(Integer, primary_key=True)
    code = Column(String(20), unique=True, nullable=False)  # e.g. "JNV-PUNE"
    name = Column(String(200), nullable=False)


class User(Base):  # superadmin / admin / teacher / guard
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.id"), nullable=True)
    username = Column(String(60), unique=True, nullable=False)
    password_hash = Column(String(300), nullable=False)
    role = Column(String(20), nullable=False)


class Student(Base):
    __tablename__ = "students"
    __table_args__ = (UniqueConstraint("school_id", "sr_no"),)
    id = Column(Integer, primary_key=True)
    school_id = Column(Integer, ForeignKey("schools.id"), nullable=False)
    sr_no = Column(String(30), nullable=False)
    name = Column(String(120), nullable=False)
    class_name = Column(String(20), default="")
    house = Column(String(40), default="")
    dob = Column(Date, nullable=True)
    father_name = Column(String(120), default="")
    mother_name = Column(String(120), default="")
    parent_phone = Column(String(20), default="")
    address = Column(Text, default="")
    photo = Column(String(100), default="")
    password_hash = Column(String(300), nullable=False)  # parent portal password
    gate_pin_hash = Column(String(300), default="")      # short PIN the person at the gate must know


class Guardian(Base):  # people allowed to pick up / drop; their photo is shown to the guard after the PIN
    __tablename__ = "guardians"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    name = Column(String(120), nullable=False)
    relation = Column(String(40), default="")
    phone = Column(String(20), default="")
    photo = Column(String(100), nullable=False)
    encoding = Column(Text, nullable=False, default="")  # no longer used (old face data, now always empty)


class Attendance(Base):
    __tablename__ = "attendance"
    __table_args__ = (UniqueConstraint("student_id", "date"),)
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    date = Column(Date, nullable=False)
    status = Column(String(10), nullable=False)  # Present / Absent / Leave


class Mark(Base):
    __tablename__ = "marks"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    exam = Column(String(60), nullable=False)
    subject = Column(String(60), nullable=False)
    marks = Column(Float, nullable=False)
    max_marks = Column(Float, nullable=False, default=100)


class Leave(Base):
    __tablename__ = "leaves"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    from_date = Column(Date, nullable=False)
    to_date = Column(Date, nullable=False)
    return_by = Column(String(5), default="")  # "HH:MM" on the last day; blank = REPORT_BY
    reason = Column(Text, default="")
    status = Column(String(12), default="Pending")  # Pending / Approved / Rejected
    requested_by = Column(String(10), default="admin")  # admin / parent


class Movement(Base):
    __tablename__ = "movements"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    guardian_id = Column(Integer, ForeignKey("guardians.id"), nullable=True)
    guard_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # the guard who decided
    leave_id = Column(Integer, nullable=True)           # the approved leave this trip belongs to
    direction = Column(String(3), nullable=False)       # OUT / IN
    time = Column(DateTime, default=now)
    distance = Column(Float, nullable=True)             # no longer used (old face data)
    result = Column(String(10), nullable=False)         # ALLOWED / DENIED
    note = Column(Text, default="")
    person = Column(String(160), default="")            # who was at the gate (guardian the guard picked)
    photo = Column(String(100), default="")             # live photo taken at the gate
    expected_return = Column(DateTime, nullable=True)   # set on OUT rows
    out_id = Column(Integer, nullable=True)             # set on IN rows: the OUT it closes
    late = Column(Integer, default=0)                   # set on IN rows
    duration_min = Column(Integer, nullable=True)       # set on IN rows


class Remark(Base):  # teacher / house master remarks
    __tablename__ = "remarks"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("students.id"), nullable=False)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    author = Column(String(60), default="")    # login name of who wrote it
    subject = Column(String(60), default="")   # e.g. Maths, House master
    body = Column(Text, nullable=False)
    created = Column(DateTime, default=now)


def migrate():
    """Adds the new columns to an older database (create_all does not change existing tables)."""
    wanted = {
        "movements": {"leave_id": "INTEGER", "person": "VARCHAR(160) DEFAULT ''",
                      "photo": "VARCHAR(100) DEFAULT ''", "expected_return": "TIMESTAMP",
                      "out_id": "INTEGER", "late": "INTEGER DEFAULT 0", "duration_min": "INTEGER"},
        "leaves": {"return_by": "VARCHAR(5) DEFAULT ''"},
        "students": {"gate_pin_hash": "VARCHAR(300) DEFAULT ''"},
    }
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    with engine.begin() as con:
        for table, cols in wanted.items():
            if table not in tables:
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, typ in cols.items():
                if name not in have:
                    con.execute(sql_text(f"ALTER TABLE {table} ADD COLUMN {name} {typ}"))


def wipe_face_data(db):
    """Version 3 does not use face recognition: delete any face data an older version stored."""
    n = db.execute(sql_text("UPDATE guardians SET encoding = '' WHERE encoding IS NOT NULL AND encoding <> ''")).rowcount
    db.execute(sql_text("UPDATE movements SET distance = NULL WHERE distance IS NOT NULL"))
    db.commit()
    if n:
        print(f"[!] Deleted stored face data of {n} guardian record(s).")


# ----------------------------------------------------------------- security helpers
def hash_pw(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${h}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split("$")
    except ValueError:
        return False
    test = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return hmac.compare_digest(test, h)


_fails = {}  # simple brute-force lock: key -> [count, first_time]


def check_lock(key: str):
    c = _fails.get(key)
    if c and c[0] >= PIN_TRIES and (now() - c[1]).total_seconds() < 600:
        raise HTTPException(429, "Too many wrong attempts. Try again after 10 minutes.")
    if c and (now() - c[1]).total_seconds() >= 600:
        _fails.pop(key, None)


def register_fail(key: str) -> int:
    c = _fails.setdefault(key, [0, now()])
    c[0] += 1
    return c[0]


def clear_fail(key: str):
    _fails.pop(key, None)


def new_gate_pin(typed: str = "") -> str:
    """A typed PIN (4 to 6 digits) or a random 4-digit one."""
    pin = (typed or "").strip() or f"{secrets.randbelow(10000):04d}"
    if not (pin.isdigit() and 4 <= len(pin) <= 6):
        raise HTTPException(400, "Gate PIN must be 4 to 6 digits.")
    return pin


def make_token(role, uid, school_id, name, hours=12):
    payload = {
        "uid": uid, "role": role, "school_id": school_id, "name": name,
        "exp": dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def make_gate_token(student_id: int, guard_id: int, school_id: int) -> str:
    """Proof that this guard entered the right PIN for this student a moment ago."""
    payload = {
        "purpose": "gate", "sid": student_id, "gid": guard_id, "school_id": school_id,
        "exp": dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=GATE_TOKEN_SECONDS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def read_gate_token(token: str, p) -> dict:
    """Checks a gate token. It must be valid, not expired, made for gate use, and made for THIS guard."""
    try:
        tok = jwt.decode(token or "", SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(403, "The PIN check has expired. Enter the PIN again.")
    if tok.get("purpose") != "gate" or tok.get("gid") != p["uid"] or tok.get("school_id") != p["school_id"]:
        raise HTTPException(403, "The PIN check is not valid. Enter the PIN again.")
    return tok


bearer = HTTPBearer()


def current(creds: HTTPAuthorizationCredentials = Depends(bearer)):
    try:
        payload = jwt.decode(creds.credentials, SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Session expired. Please login again.")
    if "role" not in payload:  # e.g. a gate token used as a login
        raise HTTPException(401, "Session expired. Please login again.")
    return payload


def need(*roles):
    def dep(p=Depends(current)):
        if p["role"] not in roles:
            raise HTTPException(403, "You are not allowed to do this.")
        return p
    return dep


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ----------------------------------------------------------------- image helpers
async def read_image(file: UploadFile) -> bytes:
    """Validate that upload is a real image; return clean JPEG bytes."""
    raw = await file.read()
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(400, "Photo too big (max 5 MB).")
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.thumbnail((1280, 1280))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=90)
        return out.getvalue()
    except Exception:
        raise HTTPException(400, "Invalid image file.")


def save_photo(jpeg: bytes) -> str:
    name = f"{uuid.uuid4().hex}.jpg"
    (UPLOADS / name).write_bytes(jpeg)
    return name


# ----------------------------------------------------------------- time / leave helpers
def fmt_dt(d: Optional[dt.datetime]) -> str:
    return d.strftime("%Y-%m-%d %H:%M") if d else ""


def fmt_minutes(m: int) -> str:
    days, rest = divmod(int(m), 1440)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    parts.append(f"{mins} m")
    return " ".join(parts)


def clean_return_by(v: str) -> str:
    v = (v or "").strip()
    if not v:
        return ""
    try:
        return parse_hhmm(v).strftime("%H:%M")
    except Exception:
        raise HTTPException(400, "Return time must look like 18:00 (24-hour).")


def expected_return_for(l) -> dt.datetime:
    """Student must be back on the last day of the leave, at the return time."""
    t = parse_hhmm(l.return_by) if l.return_by else DEFAULT_REPORT_BY
    return dt.datetime.combine(l.to_date, t)


def open_out(db, student_id: int) -> Optional[Movement]:
    """The OUT record if the student is outside right now, else None."""
    last = (db.query(Movement).filter(Movement.student_id == student_id, Movement.result == "ALLOWED")
            .order_by(Movement.id.desc()).first())
    return last if last and last.direction == "OUT" else None


def outside_info(db, student_id: int):
    o = open_out(db, student_id)
    if not o:
        return None
    return {"left_at": fmt_dt(o.time), "expected_return": fmt_dt(o.expected_return),
            "overdue": bool(o.expected_return and now() > o.expected_return)}


def outside_list(db, school_id: int):
    # latest ALLOWED movement of every student in this school ...
    sub = (db.query(func.max(Movement.id).label("mid"))
           .select_from(Movement)
           .join(Student, Movement.student_id == Student.id)
           .filter(Student.school_id == school_id, Movement.result == "ALLOWED")
           .group_by(Movement.student_id).subquery())
    # ... and keep those whose latest movement is an OUT
    rows = (db.query(Movement, Student).select_from(Movement)
            .join(Student, Movement.student_id == Student.id)
            .join(sub, Movement.id == sub.c.mid)
            .filter(Movement.direction == "OUT").order_by(Movement.time).all())
    out = []
    for m, s in rows:
        lv = db.get(Leave, m.leave_id) if m.leave_id else None
        out.append({"sr_no": s.sr_no, "name": s.name, "class_name": s.class_name,
                    "left_at": fmt_dt(m.time), "expected_return": fmt_dt(m.expected_return),
                    "overdue": bool(m.expected_return and now() > m.expected_return),
                    "reason": lv.reason if lv else "", "person": m.person})
    return out


def movement_dict(m: Movement):
    return {"id": m.id, "time": fmt_dt(m.time), "direction": m.direction, "result": m.result,
            "person": m.person or "", "note": m.note, "expected_return": fmt_dt(m.expected_return),
            "late": bool(m.late),
            "duration": fmt_minutes(m.duration_min) if m.duration_min is not None else "",
            "has_photo": bool(m.photo)}


def remark_list(db, student_id: int):
    rows = db.query(Remark).filter_by(student_id=student_id).order_by(Remark.id.desc()).all()
    return [{"id": r.id, "date": r.created.strftime("%Y-%m-%d %H:%M") if r.created else "",
             "author": r.author, "subject": r.subject, "text": r.body} for r in rows]


# ----------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(app_):
    Base.metadata.create_all(engine)
    migrate()
    db = SessionLocal()
    wipe_face_data(db)
    if not db.query(User).filter_by(role="superadmin").first():
        user = os.getenv("SUPERADMIN_USER", "nehaverma")
        pw = os.getenv("SUPERADMIN_PASSWORD","NewPass123")
        generated = not pw
        if generated:
            pw = secrets.token_urlsafe(10)
        db.add(User(username=user, password_hash=hash_pw(pw), role="superadmin"))
        db.commit()
        if generated:
            print(f"[!] Superadmin created. Username: {user}   Password: {pw}   (shown once - note it down)")
        else:
            print(f"[!] Superadmin '{user}' created with the password from SUPERADMIN_PASSWORD.")
    db.close()
    yield


app = FastAPI(title="JNV Student Movement System", lifespan=lifespan)


@app.get("/")
def health():
    return {"status": "ok"}


# ----------------------------------------------------------------- login
class StaffLogin(BaseModel):
    username: str
    password: str


class ParentLogin(BaseModel):
    school_code: str
    sr_no: str
    password: str


@app.post("/login/staff")
def login_staff(b: StaffLogin, db: Session = Depends(get_db)):
    key = f"staff:{b.username}"
    check_lock(key)
    u = db.query(User).filter_by(username=b.username).first()
    if not u or not check_pw(b.password, u.password_hash):
        register_fail(key)
        raise HTTPException(401, "Wrong username or password.")
    clear_fail(key)
    return {"token": make_token(u.role, u.id, u.school_id, u.username), "role": u.role, "name": u.username}


@app.post("/login/parent")
def login_parent(b: ParentLogin, db: Session = Depends(get_db)):
    key = f"parent:{b.school_code}:{b.sr_no}"
    check_lock(key)
    sch = db.query(School).filter_by(code=b.school_code.strip().upper()).first()
    s = sch and db.query(Student).filter_by(school_id=sch.id, sr_no=b.sr_no.strip()).first()
    if not s or not check_pw(b.password, s.password_hash):
        register_fail(key)
        raise HTTPException(401, "Wrong school code, SR number or password.")
    clear_fail(key)
    return {"token": make_token("parent", s.id, s.school_id, s.name), "role": "parent", "name": s.name}


# ----------------------------------------------------------------- superadmin
class SchoolIn(BaseModel):
    code: str
    name: str


class UserIn(BaseModel):
    username: str
    password: str


class AdminIn(UserIn):
    school_code: str


@app.post("/super/schools")
def create_school(b: SchoolIn, p=Depends(need("superadmin")), db: Session = Depends(get_db)):
    code = b.code.strip().upper()
    if db.query(School).filter_by(code=code).first():
        raise HTTPException(400, "School code already exists.")
    db.add(School(code=code, name=b.name.strip()))
    db.commit()
    return {"ok": True}


@app.get("/super/schools")
def list_schools(p=Depends(need("superadmin")), db: Session = Depends(get_db)):
    return [{"id": s.id, "code": s.code, "name": s.name} for s in db.query(School).all()]


@app.post("/super/admins")
def create_admin(b: AdminIn, p=Depends(need("superadmin")), db: Session = Depends(get_db)):
    sch = db.query(School).filter_by(code=b.school_code.strip().upper()).first()
    if not sch:
        raise HTTPException(404, "School not found.")
    if len(b.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if db.query(User).filter_by(username=b.username).first():
        raise HTTPException(400, "Username already taken.")
    db.add(User(username=b.username, password_hash=hash_pw(b.password), role="admin", school_id=sch.id))
    db.commit()
    return {"ok": True}


# ----------------------------------------------------------------- shared helpers
def student_of(db, p, student_id: int) -> Student:
    s = db.get(Student, student_id)
    if not s or s.school_id != p["school_id"]:
        raise HTTPException(404, "Student not found.")
    return s


def leave_dict(l: Leave):
    return {
        "id": l.id, "student_id": l.student_id, "from_date": str(l.from_date), "to_date": str(l.to_date),
        "days": (l.to_date - l.from_date).days + 1, "reason": l.reason, "status": l.status,
        "requested_by": l.requested_by,
        "return_by": l.return_by or DEFAULT_REPORT_BY.strftime("%H:%M"),
        "expected_return": fmt_dt(expected_return_for(l)),
    }


def active_leave(db, student_id):
    t = today()
    return (db.query(Leave).filter(Leave.student_id == student_id, Leave.status == "Approved",
                                   Leave.from_date <= t, Leave.to_date >= t).first())


def overview(db, s: Student):
    att = db.query(Attendance).filter_by(student_id=s.id).order_by(Attendance.date.desc()).all()
    present = sum(a.status == "Present" for a in att)
    marks = db.query(Mark).filter_by(student_id=s.id).all()
    leaves = db.query(Leave).filter_by(student_id=s.id).order_by(Leave.from_date.desc()).all()
    moves = db.query(Movement).filter_by(student_id=s.id).order_by(Movement.id.desc()).limit(50).all()
    guardians = db.query(Guardian).filter_by(student_id=s.id).all()
    return {
        "student": {
            "id": s.id, "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name, "house": s.house,
            "dob": str(s.dob or ""), "father_name": s.father_name, "mother_name": s.mother_name,
            "parent_phone": s.parent_phone, "address": s.address,
        },
        "attendance": {
            "total_days": len(att), "present": present,
            "percent": round(100 * present / len(att), 1) if att else None,
            "recent": [{"date": str(a.date), "status": a.status} for a in att[:30]],
        },
        "marks": [{"exam": m.exam, "subject": m.subject, "marks": m.marks, "max_marks": m.max_marks} for m in marks],
        "leaves": [leave_dict(l) for l in leaves],
        "movements": [movement_dict(m) for m in moves],
        "guardians": [{"id": g.id, "name": g.name, "relation": g.relation, "phone": g.phone} for g in guardians],
        "remarks": remark_list(db, s.id),
        "on_leave_today": active_leave(db, s.id) is not None,
        "outside": outside_info(db, s.id),
    }


# ----------------------------------------------------------------- admin: students
@app.post("/admin/students")
async def add_student(
    sr_no: str = Form(...), name: str = Form(...), class_name: str = Form(""), house: str = Form(""),
    dob: str = Form(""), father_name: str = Form(""), mother_name: str = Form(""),
    parent_phone: str = Form(""), address: str = Form(""), password: str = Form(""),
    gate_pin: str = Form(""),
    photo: UploadFile = File(...),
    p=Depends(need("admin")), db: Session = Depends(get_db),
):
    sr_no = sr_no.strip()
    if db.query(Student).filter_by(school_id=p["school_id"], sr_no=sr_no).first():
        raise HTTPException(400, "This SR number already exists.")
    try:
        dob_d = dt.date.fromisoformat(dob) if dob else None
    except ValueError:
        raise HTTPException(400, "DOB must be YYYY-MM-DD.")
    pin = new_gate_pin(gate_pin)
    jpeg = await read_image(photo)
    pw = password or secrets.token_urlsafe(6)
    s = Student(school_id=p["school_id"], sr_no=sr_no, name=name.strip(), class_name=class_name, house=house,
                dob=dob_d, father_name=father_name, mother_name=mother_name, parent_phone=parent_phone,
                address=address, photo=save_photo(jpeg), password_hash=hash_pw(pw), gate_pin_hash=hash_pw(pin))
    db.add(s)
    db.commit()
    return {"id": s.id, "parent_password": pw, "gate_pin": pin}  # both shown ONCE to admin


@app.get("/admin/students")
def list_students(class_name: str = "", p=Depends(need("admin")), db: Session = Depends(get_db)):
    q = db.query(Student).filter_by(school_id=p["school_id"])
    if class_name:
        q = q.filter(Student.class_name == class_name)
    return [{"id": s.id, "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name, "house": s.house,
             "gate_pin_set": bool(s.gate_pin_hash)}
            for s in q.order_by(Student.class_name, Student.name).all()]


@app.get("/staff/students")  # same list, also open to teachers (basic details only)
def staff_students(class_name: str = "", p=Depends(need("admin", "teacher")), db: Session = Depends(get_db)):
    q = db.query(Student).filter_by(school_id=p["school_id"])
    if class_name:
        q = q.filter(Student.class_name == class_name)
    return [{"id": s.id, "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name, "house": s.house}
            for s in q.order_by(Student.class_name, Student.name).all()]


@app.get("/admin/students/{sid}/overview")
def admin_overview(sid: int, p=Depends(need("admin")), db: Session = Depends(get_db)):
    return overview(db, student_of(db, p, sid))


@app.post("/admin/students/{sid}/reset-password")
def reset_password(sid: int, p=Depends(need("admin")), db: Session = Depends(get_db)):
    s = student_of(db, p, sid)
    pw = secrets.token_urlsafe(6)
    s.password_hash = hash_pw(pw)
    db.commit()
    return {"parent_password": pw}


@app.post("/admin/students/{sid}/reset-gate-pin")
def reset_gate_pin(sid: int, p=Depends(need("admin")), db: Session = Depends(get_db)):
    s = student_of(db, p, sid)
    pin = new_gate_pin()
    s.gate_pin_hash = hash_pw(pin)
    db.commit()
    _fails.pop(f"gatepin:{s.id}", None)  # also lifts a lock after wrong tries
    return {"gate_pin": pin}


@app.post("/admin/guardians")
async def add_guardian(
    student_id: int = Form(...), name: str = Form(...), relation: str = Form(""), phone: str = Form(""),
    photo: UploadFile = File(...), p=Depends(need("admin")), db: Session = Depends(get_db),
):
    s = student_of(db, p, student_id)
    if not name.strip():
        raise HTTPException(400, "Guardian name is required.")
    jpeg = await read_image(photo)
    g = Guardian(student_id=s.id, name=name.strip(), relation=relation, phone=phone,
                 photo=save_photo(jpeg), encoding="")
    db.add(g)
    db.commit()
    return {"id": g.id}


@app.delete("/admin/guardians/{gid}")
def delete_guardian(gid: int, p=Depends(need("admin")), db: Session = Depends(get_db)):
    g = db.get(Guardian, gid)
    if not g:
        raise HTTPException(404, "Not found.")
    student_of(db, p, g.student_id)
    # keep the gate history (the person's name is stored on each record) but release the link
    db.query(Movement).filter(Movement.guardian_id == g.id).update({"guardian_id": None})
    db.delete(g)
    db.commit()
    return {"ok": True}


# ----------------------------------------------------------------- admin: attendance / marks / leave
class AttendanceItem(BaseModel):
    student_id: int
    date: dt.date
    status: Literal["Present", "Absent", "Leave"]


class MarkIn(BaseModel):
    student_id: int
    exam: str
    subject: str
    marks: float
    max_marks: float = 100


class LeaveIn(BaseModel):
    student_id: Optional[int] = None
    from_date: dt.date
    to_date: dt.date
    return_by: str = ""
    reason: str = ""


class Decision(BaseModel):
    status: Literal["Approved", "Rejected"]


@app.post("/admin/attendance")
def save_attendance(items: List[AttendanceItem], p=Depends(need("admin")), db: Session = Depends(get_db)):
    for it in items:
        s = student_of(db, p, it.student_id)
        row = db.query(Attendance).filter_by(student_id=s.id, date=it.date).first()
        if row:
            row.status = it.status
        else:
            db.add(Attendance(student_id=s.id, date=it.date, status=it.status))
    db.commit()
    return {"saved": len(items)}


@app.get("/admin/attendance")
def get_attendance(date: dt.date, class_name: str = "", p=Depends(need("admin")), db: Session = Depends(get_db)):
    q = db.query(Student).filter_by(school_id=p["school_id"])
    if class_name:
        q = q.filter(Student.class_name == class_name)
    out = []
    for s in q.order_by(Student.name).all():
        a = db.query(Attendance).filter_by(student_id=s.id, date=date).first()
        out.append({"student_id": s.id, "sr_no": s.sr_no, "name": s.name,
                    "status": a.status if a else ("Leave" if active_leave(db, s.id) else "Present")})
    return out


@app.post("/admin/marks")
def add_mark(b: MarkIn, p=Depends(need("admin")), db: Session = Depends(get_db)):
    s = student_of(db, p, b.student_id)
    if b.marks < 0 or b.marks > b.max_marks:
        raise HTTPException(400, "Marks must be between 0 and max marks.")
    db.add(Mark(student_id=s.id, exam=b.exam, subject=b.subject, marks=b.marks, max_marks=b.max_marks))
    db.commit()
    return {"ok": True}


@app.get("/admin/leaves")
def admin_leaves(status: str = "", p=Depends(need("admin")), db: Session = Depends(get_db)):
    q = (db.query(Leave, Student).join(Student, Leave.student_id == Student.id)
         .filter(Student.school_id == p["school_id"]))
    if status:
        q = q.filter(Leave.status == status)
    return [{**leave_dict(l), "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name}
            for l, s in q.order_by(Leave.id.desc()).all()]


@app.post("/admin/leaves")
def admin_add_leave(b: LeaveIn, p=Depends(need("admin")), db: Session = Depends(get_db)):
    if not b.student_id:
        raise HTTPException(400, "student_id required.")
    s = student_of(db, p, b.student_id)
    if b.to_date < b.from_date:
        raise HTTPException(400, "To-date is before from-date.")
    if not b.reason.strip():
        raise HTTPException(400, "Reason of leave is required.")
    db.add(Leave(student_id=s.id, from_date=b.from_date, to_date=b.to_date, reason=b.reason.strip(),
                 return_by=clean_return_by(b.return_by), status="Approved", requested_by="admin"))
    db.commit()
    return {"ok": True}


@app.post("/admin/leaves/{lid}/decision")
def decide_leave(lid: int, b: Decision, p=Depends(need("admin")), db: Session = Depends(get_db)):
    l = db.get(Leave, lid)
    if not l:
        raise HTTPException(404, "Leave not found.")
    student_of(db, p, l.student_id)
    l.status = b.status
    db.commit()
    return {"ok": True}


def make_staff(b: UserIn, role: str, p, db):
    if len(b.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if db.query(User).filter_by(username=b.username).first():
        raise HTTPException(400, "Username already taken.")
    db.add(User(username=b.username, password_hash=hash_pw(b.password), role=role, school_id=p["school_id"]))
    db.commit()
    return {"ok": True}


@app.post("/admin/guards")
def create_guard(b: UserIn, p=Depends(need("admin")), db: Session = Depends(get_db)):
    return make_staff(b, "guard", p, db)


@app.post("/admin/teachers")
def create_teacher(b: UserIn, p=Depends(need("admin")), db: Session = Depends(get_db)):
    return make_staff(b, "teacher", p, db)


def school_users(db, school_id):
    return {u.id: u.username for u in db.query(User).filter(User.school_id == school_id)}


@app.get("/admin/movements")
def movements(limit: int = 200, p=Depends(need("admin")), db: Session = Depends(get_db)):
    limit = max(1, min(limit, 1000))
    users = school_users(db, p["school_id"])
    rows = (db.query(Movement, Student).join(Student, Movement.student_id == Student.id)
            .filter(Student.school_id == p["school_id"]).order_by(Movement.id.desc()).limit(limit).all())
    return [{**movement_dict(m), "guard": users.get(m.guard_id, ""),
             "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name} for m, s in rows]


def safe_cell(v):
    """Stops spreadsheet programs from running text that starts with = + - @ as a formula."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


@app.get("/admin/movements/export")
def export_movements(p=Depends(need("admin")), db: Session = Depends(get_db)):
    users = school_users(db, p["school_id"])
    rows = (db.query(Movement, Student).join(Student, Movement.student_id == Student.id)
            .filter(Student.school_id == p["school_id"]).order_by(Movement.id).all())
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Time", "SR no", "Name", "Class", "Direction", "Result", "Person at gate", "Guard who decided",
                "Expected return", "Late return", "Duration outside", "Note"])
    for m, s in rows:
        d = movement_dict(m)
        w.writerow([d["time"], safe_cell(s.sr_no), safe_cell(s.name), safe_cell(s.class_name), d["direction"],
                    d["result"], safe_cell(d["person"]), safe_cell(users.get(m.guard_id, "")),
                    d["expected_return"], "Yes" if d["late"] else "", d["duration"], safe_cell(d["note"])])
    return Response(content=out.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=movement-log.csv"})


# ----------------------------------------------------------------- teacher remarks
class RemarkIn(BaseModel):
    student_id: int
    text: str
    subject: str = ""


@app.post("/remarks")
def add_remark(b: RemarkIn, p=Depends(need("admin", "teacher")), db: Session = Depends(get_db)):
    s = student_of(db, p, b.student_id)
    body = b.text.strip()
    if not body:
        raise HTTPException(400, "Write the remark first.")
    if len(body) > 1000:
        raise HTTPException(400, "Remark is too long (max 1000 characters).")
    db.add(Remark(student_id=s.id, author_id=p["uid"], author=p["name"], subject=b.subject.strip()[:60], body=body))
    db.commit()
    return {"ok": True}


@app.get("/remarks/student/{sid}")
def student_remarks(sid: int, p=Depends(need("admin", "teacher")), db: Session = Depends(get_db)):
    return remark_list(db, student_of(db, p, sid).id)


@app.delete("/remarks/{rid}")
def delete_remark(rid: int, p=Depends(need("admin")), db: Session = Depends(get_db)):
    r = db.get(Remark, rid)
    if not r:
        raise HTTPException(404, "Remark not found.")
    student_of(db, p, r.student_id)
    db.delete(r)
    db.commit()
    return {"ok": True}


# ----------------------------------------------------------------- guard gate
@app.get("/gate/student/{sr_no}")
def gate_lookup(sr_no: str, p=Depends(need("guard")), db: Session = Depends(get_db)):
    s = db.query(Student).filter_by(school_id=p["school_id"], sr_no=sr_no.strip()).first()
    if not s:
        raise HTTPException(404, "No student with this SR number.")
    l = active_leave(db, s.id)
    return {
        "id": s.id, "sr_no": s.sr_no, "name": s.name, "class_name": s.class_name, "house": s.house,
        "leave": leave_dict(l) if l else None,
        "outside": outside_info(db, s.id),
        # names and photos of guardians are shown only after the PIN is entered
        "guardian_count": db.query(Guardian).filter_by(student_id=s.id).count(),
        "pin_set": bool(s.gate_pin_hash),
    }


@app.get("/gate/outside")
def gate_outside(p=Depends(need("guard", "admin")), db: Session = Depends(get_db)):
    """Students who are outside right now, with expected return and overdue flag."""
    return outside_list(db, p["school_id"])


class PinIn(BaseModel):
    sr_no: str
    pin: str
    direction: Literal["OUT", "IN"]


@app.post("/gate/pin")
def gate_pin(b: PinIn, p=Depends(need("guard")), db: Session = Depends(get_db)):
    """Step 1 at the gate: the PIN. A correct PIN unlocks the registered guardian photos for 5 minutes."""
    s = db.query(Student).filter_by(school_id=p["school_id"], sr_no=b.sr_no.strip()).first()
    if not s:
        raise HTTPException(404, "No student with this SR number.")
    if not s.gate_pin_hash:
        raise HTTPException(400, "No gate PIN is set for this student. Ask the office to set one.")
    key = f"gatepin:{s.id}"
    check_lock(key)
    if not check_pw(b.pin.strip(), s.gate_pin_hash):
        left = max(0, PIN_TRIES - register_fail(key))
        db.add(Movement(student_id=s.id, guard_id=p["uid"], direction=b.direction, result="DENIED",
                        note="Wrong gate PIN was entered."))
        db.commit()
        # 403, not 401: a 401 would log the guard out of the app
        raise HTTPException(403, f"Wrong PIN. {left} tr{'y' if left == 1 else 'ies'} left." if left
                            else "Wrong PIN. Too many wrong attempts - try again after 10 minutes.")
    clear_fail(key)
    guardians = db.query(Guardian).filter_by(student_id=s.id).order_by(Guardian.id).all()
    return {"gate_token": make_gate_token(s.id, p["uid"], p["school_id"]),
            "expires_in": GATE_TOKEN_SECONDS,
            "guardians": [{"id": g.id, "name": g.name, "relation": g.relation} for g in guardians]}


@app.post("/gate/decide")
async def gate_decide(
    gate_token: str = Form(...), direction: Literal["OUT", "IN"] = Form(...),
    decision: Literal["MATCH", "NO_MATCH"] = Form(...), guardian_id: Optional[int] = Form(None),
    note: str = Form(""), photo: UploadFile = File(...),
    p=Depends(need("guard")), db: Session = Depends(get_db),
):
    """Step 2 at the gate: the guard compared the photos and decides. The live photo is kept as a record."""
    tok = read_gate_token(gate_token, p)
    s = db.get(Student, tok["sid"])
    if not s or s.school_id != p["school_id"]:
        raise HTTPException(404, "Student not found.")
    jpeg = await read_image(photo)

    def log(result, text, gid=None, person="", **extra):
        m = Movement(student_id=s.id, guardian_id=gid, guard_id=p["uid"], direction=direction,
                     result=result, note=text, person=person, photo=save_photo(jpeg), **extra)
        db.add(m)
        db.commit()
        return {"result": result, "note": text, "student": s.name, "movement_id": m.id}

    outside = open_out(db, s.id)
    leave = None
    expected = None

    if direction == "OUT":
        if outside:
            raise HTTPException(409, f"This student is already marked OUTSIDE (left {fmt_dt(outside.time)}). "
                                     "Mark the return (IN) first.")
        leave = active_leave(db, s.id)
        if not leave:
            return log("DENIED", "No approved leave for today. Pickup not permitted.")
        expected = expected_return_for(leave)
        if expected <= now():
            return log("DENIED", f"The return time of this leave ({fmt_dt(expected)}) has already passed. "
                                 "Ask the office to update the leave.")

    if decision == "NO_MATCH":
        extra_note = note.strip()[:200]
        text = "The guard checked the photo: the person does NOT match the registered guardians."
        if direction == "OUT":
            text += " Student was not released. Inform the warden."
        if extra_note:
            text += f" Guard's note: {extra_note}"
        return log("DENIED", text)

    g = db.get(Guardian, guardian_id) if guardian_id else None
    if not g or g.student_id != s.id:
        raise HTTPException(400, "Choose which registered guardian this person is.")
    person = f"{g.name} ({g.relation})"
    text = f"Guard confirmed the photo matches {person}."

    if direction == "OUT":
        r = log("ALLOWED", text, g.id, person, leave_id=leave.id, expected_return=expected)
        r.update({"guardian": g.name, "relation": g.relation, "expected_return": fmt_dt(expected),
                  "reason": leave.reason})
        return r

    # direction == "IN"
    extra = {}
    late = False
    mins = None
    if outside:
        mins = max(0, int((now() - outside.time).total_seconds() // 60))
        late = bool(outside.expected_return and now() > outside.expected_return)
        extra = {"out_id": outside.id, "leave_id": outside.leave_id, "duration_min": mins, "late": int(late)}
        text += f" Outside for {fmt_minutes(mins)}."
        if late:
            late_min = int((now() - outside.expected_return).total_seconds() // 60)
            text += f" LATE by {fmt_minutes(late_min)}."
    else:
        text += " (No matching OUT record was found.)"
    r = log("ALLOWED", text, g.id, person, **extra)
    r.update({"guardian": g.name, "relation": g.relation, "late": late,
              "duration": fmt_minutes(mins) if mins is not None else ""})
    return r


# ----------------------------------------------------------------- photos
@app.get("/photo/{kind}/{oid}")
def get_photo(kind: Literal["student", "guardian", "movement"], oid: int, gt: str = "",
              p=Depends(current), db: Session = Depends(get_db)):
    if kind == "student":
        s = db.get(Student, oid)
        fname, sid = (s.photo, s.id) if s else (None, None)
    elif kind == "guardian":
        g = db.get(Guardian, oid)
        fname, sid = (g.photo, g.student_id) if g else (None, None)
    else:
        m = db.get(Movement, oid)
        fname, sid = (m.photo, m.student_id) if m else (None, None)
    if not fname:
        raise HTTPException(404, "Photo not found.")
    owner = db.get(Student, sid)
    if owner.school_id != p["school_id"] or (p["role"] == "parent" and p["uid"] != sid):
        raise HTTPException(403, "Not allowed.")
    if p["role"] == "teacher" and kind != "student":
        raise HTTPException(403, "Not allowed.")
    if p["role"] == "guard":
        if kind == "movement":
            raise HTTPException(403, "Not allowed.")
        if kind == "guardian":  # guardian photos only after a correct PIN for THIS student
            tok = read_gate_token(gt, p)
            if tok.get("sid") != sid:
                raise HTTPException(403, "The PIN was entered for another student.")
    path = UPLOADS / fname
    if not path.exists():
        raise HTTPException(404, "Photo file is missing.")
    return FileResponse(path, media_type="image/jpeg")


# ----------------------------------------------------------------- parent portal
@app.get("/parent/me")
def parent_me(p=Depends(need("parent")), db: Session = Depends(get_db)):
    return overview(db, db.get(Student, p["uid"]))


@app.post("/parent/leave")
def parent_leave(b: LeaveIn, p=Depends(need("parent")), db: Session = Depends(get_db)):
    if b.to_date < b.from_date or b.from_date < today():
        raise HTTPException(400, "Check the dates.")
    if not b.reason.strip():
        raise HTTPException(400, "Please write the reason of leave.")
    db.add(Leave(student_id=p["uid"], from_date=b.from_date, to_date=b.to_date, reason=b.reason.strip(),
                 return_by=clean_return_by(b.return_by), status="Pending", requested_by="parent"))
    db.commit()
    return {"ok": True}
