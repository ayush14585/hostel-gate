"""
JNV Student Movement System - APP (Streamlit, pure Python)  -  version 3
Run:  streamlit run app.py
Set API_URL to your backend address (default http://localhost:8000)

Gate: the guard enters the student's SR number, then the PIN given by the person at the gate.
After a correct PIN the registered guardian photos appear next to the live camera photo,
and the guard decides "matches" or "does NOT match".
"""
import datetime as dt
import os
import time

import pandas as pd
import requests
import streamlit as st

API = os.getenv("API_URL", "https://hostel-gate.onrender.com").rstrip("/")
st.set_page_config(page_title="JNV Student Movement System", page_icon="🏫", layout="wide")


# ------------------------------------------------------------------ api helpers
def call(method, path, **kw):
    headers = {"Authorization": f"Bearer {st.session_state.token}"} if st.session_state.get("token") else {}
    try:
        r = requests.request(method, API + path, headers=headers, timeout=90, **kw)
    except requests.RequestException as e:
        st.error(f"Cannot reach server: {e}")
        return None
    if r.status_code >= 400:
        if r.status_code == 401 and st.session_state.get("token"):
            st.session_state.clear()
            st.warning("Session expired. Please login again.")
            st.rerun()
        try:
            detail = r.json().get("detail", r.text)
        except Exception:
            detail = r.text
        st.error(detail if isinstance(detail, str) else str(detail))
        return None
    return r


def get_json(path, **kw):
    r = call("GET", path, **kw)
    return r.json() if r else None


def post_json(path, body):
    r = call("POST", path, json=body)
    return r.json() if r else None


def show_photo(path, width=140):
    r = call("GET", path)
    if r:
        st.image(r.content, width=width)


def photo_input(label, key, camera_only=False):
    """Live camera photo. With camera_only=True there is no file upload (used at the gate,
    so nobody can verify with an old photo). Returns bytes or None."""
    if camera_only:
        f = st.camera_input(label, key=f"{key}_cam")
        return f.getvalue() if f else None
    mode = st.radio(f"{label} - how?", ["Camera", "Upload"], horizontal=True, key=f"{key}_mode")
    f = st.camera_input(label, key=f"{key}_cam") if mode == "Camera" else \
        st.file_uploader(label, type=["jpg", "jpeg", "png"], key=f"{key}_up")
    return f.getvalue() if f else None


def hhmm(t):
    return t.strftime("%H:%M")


# ------------------------------------------------------------------ login
def login_page():
    st.title("🏫 JNV Student Movement System")
    t1, t2 = st.tabs(["👪 Parent login", "🧑‍💼 Staff login (Admin / Teacher / Guard)"])
    with t1:
        with st.form("parent_login"):
            code = st.text_input("School code (e.g. JNV-PUNE)")
            sr = st.text_input("Student SR number")
            pw = st.text_input("Password", type="password")
            if st.form_submit_button("Login"):
                r = call("POST", "/login/parent", json={"school_code": code, "sr_no": sr, "password": pw})
                if r:
                    d = r.json()
                    st.session_state.update(token=d["token"], role=d["role"], name=d["name"])
                    st.rerun()
    with t2:
        with st.form("staff_login"):
            u = st.text_input("Username")
            pw = st.text_input("Password", type="password", key="staffpw")
            if st.form_submit_button("Login"):
                r = call("POST", "/login/staff", json={"username": u, "password": pw})
                if r:
                    d = r.json()
                    st.session_state.update(token=d["token"], role=d["role"], name=d["name"])
                    st.rerun()


# ------------------------------------------------------------------ shared pieces
def status_banner(d):
    o = d.get("outside")
    if o:
        msg = f"🔴 OUTSIDE the hostel since {o['left_at']}.  Must be back by {o['expected_return']}."
        if o["overdue"]:
            st.error(msg + "   ⏰ OVERDUE")
        else:
            st.warning(msg)
    elif d["on_leave_today"]:
        st.info("🟡 On approved leave today (has not left yet)")
    else:
        st.success("🟢 In school")


def movement_table(rows, key):
    """Gate movements with times, late flag, duration and a viewer for the live gate photo."""
    if not rows:
        st.write("No gate movement yet.")
        return
    df = pd.DataFrame(rows)
    df["late"] = df["late"].map(lambda x: "LATE" if x else "")
    cols = [c for c in ["time", "sr_no", "name", "direction", "result", "person", "guard",
                        "expected_return", "late", "duration", "note"] if c in df.columns]
    st.dataframe(df[cols], use_container_width=True, hide_index=True)
    with_photo = [r for r in rows if r.get("has_photo")]
    if with_photo:
        opts = {f"#{r['id']}  {r['time']}  {r['direction']}  {r['result']}": r["id"] for r in with_photo}
        pick = st.selectbox("View the gate photo of the person", ["-"] + list(opts), key=key)
        if pick != "-":
            show_photo(f"/photo/movement/{opts[pick]}", 240)


def outside_table():
    rows = get_json("/gate/outside") or []
    if not rows:
        st.info("No student is outside right now.")
        return
    over = sum(1 for r in rows if r["overdue"])
    c1, c2 = st.columns(2)
    c1.metric("Outside now", len(rows))
    c2.metric("Overdue", over)
    df = pd.DataFrame(rows)
    df["status"] = df["overdue"].map(lambda x: "⏰ OVERDUE" if x else "On time")
    st.dataframe(df[["sr_no", "name", "class_name", "left_at", "expected_return", "reason", "person", "status"]],
                 use_container_width=True, hide_index=True)


def remarks_ui(sid, can_delete=False):
    """Add a remark for a student and list the earlier ones (teacher and admin)."""
    with st.form(f"remark_form_{sid}", clear_on_submit=True):
        subject = st.text_input("Subject / role (e.g. Maths, House master)")
        text = st.text_area("Remark")
        if st.form_submit_button("Add remark"):
            if post_json("/remarks", {"student_id": sid, "text": text, "subject": subject}):
                st.success("Remark added.")
    st.subheader("Earlier remarks")
    rows = get_json(f"/remarks/student/{sid}") or []
    if not rows:
        st.write("No remarks yet.")
    for r in rows:
        who = f"{r['author']} ({r['subject']})" if r["subject"] else r["author"]
        st.markdown(f"**{r['date']}** · {who}")
        st.write(r["text"])
        if can_delete and st.button("Delete remark", key=f"delr{r['id']}"):
            if call("DELETE", f"/remarks/{r['id']}"):
                st.rerun()
        st.divider()


# ------------------------------------------------------------------ shared student view
def student_view(d, admin=False):
    s = d["student"]
    c1, c2 = st.columns([1, 3])
    with c1:
        show_photo(f"/photo/student/{s['id']}", 160)
    with c2:
        st.subheader(f"{s['name']}  (SR {s['sr_no']})")
        st.write(f"**Class:** {s['class_name']}   |   **House:** {s['house']}   |   **DOB:** {s['dob']}")
        st.write(f"**Father:** {s['father_name']}   |   **Mother:** {s['mother_name']}")
        st.write(f"**Phone:** {s['parent_phone']}   |   **Address:** {s['address']}")
        status_banner(d)

    tabs = st.tabs(["Attendance", "Academics", "Teacher remarks", "Leave", "Movement", "Guardians"])
    with tabs[0]:
        a = d["attendance"]
        m1, m2, m3 = st.columns(3)
        m1.metric("Total days", a["total_days"])
        m2.metric("Present", a["present"])
        m3.metric("Attendance %", a["percent"] if a["percent"] is not None else "-")
        if a["recent"]:
            st.dataframe(pd.DataFrame(a["recent"]), use_container_width=True, hide_index=True)
    with tabs[1]:
        if d["marks"]:
            df = pd.DataFrame(d["marks"])
            df["percent"] = (100 * df["marks"] / df["max_marks"]).round(1)
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.write("No marks yet.")
    with tabs[2]:
        if d["remarks"]:
            for r in d["remarks"]:
                who = f"{r['author']} ({r['subject']})" if r["subject"] else r["author"]
                st.markdown(f"**{r['date']}** · {who}")
                st.write(r["text"])
                st.divider()
        else:
            st.write("No teacher remarks yet.")
    with tabs[3]:
        if d["leaves"]:
            df = pd.DataFrame(d["leaves"])[["from_date", "to_date", "days", "return_by", "reason",
                                            "status", "requested_by"]]
            df = df.rename(columns={"return_by": "report back by"})
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.write("No leave records.")
    with tabs[4]:
        movement_table(d["movements"], key=f"mvp_{s['id']}")
    with tabs[5]:
        for g in d["guardians"]:
            c1, c2 = st.columns([1, 4])
            with c1:
                show_photo(f"/photo/guardian/{g['id']}", 100)
            with c2:
                st.write(f"**{g['name']}** ({g['relation']})  📞 {g['phone']}")
                if admin and st.button("Remove", key=f"delg{g['id']}"):
                    if call("DELETE", f"/admin/guardians/{g['id']}"):
                        st.rerun()
        if not d["guardians"]:
            st.write("No guardians registered.")


# ------------------------------------------------------------------ PARENT
def parent_page():
    st.title(f"👪 {st.session_state.name}'s Progress")
    d = get_json("/parent/me")
    if not d:
        return
    student_view(d)
    st.divider()
    st.subheader("Request leave")
    with st.form("leave_req"):
        c1, c2, c3 = st.columns(3)
        f = c1.date_input("From", dt.date.today())
        t = c2.date_input("To", dt.date.today())
        back = c3.time_input("Will report back by (on the last day)", dt.time(18, 0))
        reason = st.text_area("Reason of leave")
        if st.form_submit_button("Send request"):
            if post_json("/parent/leave", {"from_date": str(f), "to_date": str(t),
                                           "return_by": hhmm(back), "reason": reason}):
                st.success("Leave request sent. Waiting for approval.")
                st.rerun()


# ------------------------------------------------------------------ GUARD
def finish_gate(info, result):
    """After a decision: show the result, forget the PIN check, clear the camera for the next person."""
    n = st.session_state.get("gate_n", 0)
    st.session_state.gate_result = result
    st.session_state.gate = get_json(f"/gate/student/{info['sr_no']}")
    st.session_state.pop("gate_auth", None)
    st.session_state.gate_n = n + 1
    st.rerun()


def guard_page():
    st.title("🚧 Gate Verification")
    n = st.session_state.get("gate_n", 0)
    sr = st.text_input("Student SR number")
    if st.button("🔍 Look up student") and sr:
        found = get_json(f"/gate/student/{sr}")
        st.session_state.gate = found
        st.session_state.pop("gate_result", None)
        st.session_state.pop("gate_auth", None)
        if found:  # on a failed lookup stay on this run so the error message stays visible
            st.session_state.gate_n = n + 1
            st.rerun()
    info = st.session_state.get("gate")
    if info:
        c1, c2 = st.columns([1, 3])
        with c1:
            show_photo(f"/photo/student/{info['id']}", 180)
        with c2:
            st.subheader(f"{info['name']}  (SR {info['sr_no']})")
            st.write(f"Class {info['class_name']}  |  House {info['house']}")
            out = info.get("outside")
            if out:
                msg = f"🔴 Student is OUTSIDE since {out['left_at']}. Must be back by {out['expected_return']}."
                (st.error if out["overdue"] else st.warning)(msg + ("  ⏰ OVERDUE" if out["overdue"] else ""))
            l = info["leave"]
            if l:
                st.success(f"✅ Approved leave: {l['from_date']} to {l['to_date']} ({l['days']} days)  |  "
                           f"Reason: {l['reason']}  |  Must report back by: {l['expected_return']}")
            elif not out:
                st.warning("⚠️ No approved leave today - student cannot go OUT.")
        st.divider()
        direction = st.radio("Direction", ["OUT", "IN"], horizontal=True, index=1 if info.get("outside") else 0,
                             key=f"dir_{info['id']}_{n}",
                             format_func=lambda x: "Pickup (leaving school)" if x == "OUT" else "Drop (coming back)")

        auth = st.session_state.get("gate_auth")
        if auth and (auth["sr_no"] != info["sr_no"] or time.time() - auth["at"] > 280):
            st.session_state.pop("gate_auth", None)
            auth = None
            st.warning("The PIN check has expired. Enter the PIN again.")

        if not auth:
            # ---- step 1: the PIN
            if not info.get("pin_set"):
                st.error("No gate PIN is set for this student. Ask the office to set one.")
            elif info["guardian_count"] == 0:
                st.warning("No guardian photo is registered for this student. Ask the office to register guardians.")
            pin = st.text_input("Step 1 - enter the PIN told by the person at the gate", type="password",
                                key=f"pin_{n}")
            if st.button("🔑 Check PIN", disabled=not pin or not info.get("pin_set")):
                r = call("POST", "/gate/pin", json={"sr_no": info["sr_no"], "pin": pin, "direction": direction})
                if r:
                    d = r.json()
                    imgs = {}
                    for g in d["guardians"]:
                        pr = call("GET", f"/photo/guardian/{g['id']}", params={"gt": d["gate_token"]})
                        imgs[g["id"]] = pr.content if pr else None
                    st.session_state.gate_auth = {"sr_no": info["sr_no"], "token": d["gate_token"],
                                                  "guardians": d["guardians"], "imgs": imgs, "at": time.time()}
                    st.rerun()
        else:
            # ---- step 2: compare the registered photos with the person and decide
            st.success("✅ PIN is correct. Compare the person at the gate with the registered photos.")
            left, right = st.columns(2)
            with left:
                st.subheader("Registered photos")
                if not auth["guardians"]:
                    st.warning("No guardian photo is registered. The student cannot be handed over. "
                               "Ask the office to register guardians.")
                for g in auth["guardians"]:
                    if auth["imgs"].get(g["id"]):
                        st.image(auth["imgs"][g["id"]], width=240, caption=f"{g['name']} ({g['relation']})")
            with right:
                st.subheader("Live photo of the person at the gate")
                img = photo_input("Take a LIVE photo of the person standing at the gate", f"gate{n}",
                                  camera_only=True)
            opts = {f"{g['name']} ({g['relation']})": g["id"] for g in auth["guardians"]}
            who = st.selectbox("If it matches, who is this person?", list(opts) or ["-"], disabled=not opts,
                               key=f"who_{n}")
            note = st.text_input("Note (optional, saved if you deny)", key=f"note_{n}")
            b1, b2 = st.columns(2)
            ok = b1.button("✅ Photo MATCHES - record it", type="primary", disabled=(img is None or not opts))
            no = b2.button("⛔ Photo does NOT match - deny", disabled=(img is None))
            if ok or no:
                data = {"gate_token": auth["token"], "direction": direction,
                        "decision": "MATCH" if ok else "NO_MATCH", "note": note}
                if ok:
                    data["guardian_id"] = opts[who]
                r = call("POST", "/gate/decide", data=data, files={"photo": ("gate.jpg", img, "image/jpeg")})
                if r:
                    finish_gate(info, r.json())
            if st.button("Cancel (enter the PIN again)"):
                st.session_state.pop("gate_auth", None)
                st.session_state.gate_n = n + 1
                st.rerun()

    res = st.session_state.get("gate_result")
    if res:
        if res["result"] == "ALLOWED":
            st.success(f"✅ ALLOWED - {res['note']}")
            if res.get("late"):
                st.warning("⏰ This student returned LATE.")
            if res.get("expected_return"):
                st.info(f"Student must report back by {res['expected_return']}.")
        else:
            st.error(f"⛔ DENIED - {res['note']}")
    st.divider()
    st.subheader("Students currently outside")
    outside_table()


# ------------------------------------------------------------------ TEACHER
def teacher_page():
    st.title("👩‍🏫 Teacher Remarks")
    st.caption("Choose a student and write a remark. Parents and the school office can read it.")
    sid = pick_student("Student", "tsel", class_filter=True)
    if sid:
        remarks_ui(sid)


# ------------------------------------------------------------------ ADMIN
def pick_student(label="Select student", key="pick", class_filter=False):
    cls = st.text_input("Class filter (blank = all)", key=f"{key}_cls") if class_filter else ""
    studs = get_json("/staff/students", params={"class_name": cls}) or []
    opts = {f"{s['sr_no']} - {s['name']} ({s['class_name']})": s["id"] for s in studs}
    if not opts:
        st.info("No students found.")
        return None
    return opts[st.selectbox(label, list(opts), key=key)]


def admin_page():
    st.title("🧑‍💼 Admin Panel")
    menu = st.sidebar.radio("Menu", ["Students", "Add student", "Add guardian", "Attendance", "Marks",
                                     "Teacher remarks", "Leaves", "Currently outside", "Movement log",
                                     "Staff accounts"])
    if menu == "Students":
        studs = get_json("/admin/students") or []
        if studs:
            df = pd.DataFrame(studs).drop(columns=["id"])
            df["gate_pin_set"] = df["gate_pin_set"].map(lambda x: "yes" if x else "NO - set one")
            st.dataframe(df.rename(columns={"gate_pin_set": "gate PIN"}), use_container_width=True, hide_index=True)
            sid = pick_student("Open student", "open")
            if sid:
                d = get_json(f"/admin/students/{sid}/overview")
                if d:
                    student_view(d, admin=True)
                    b1, b2 = st.columns(2)
                    if b1.button("🔑 Reset parent password"):
                        r = call("POST", f"/admin/students/{sid}/reset-password")
                        if r:
                            st.success(f"New parent password (note it down, shown once): "
                                       f"**{r.json()['parent_password']}**")
                    if b2.button("🔢 Set a new gate PIN"):
                        r = call("POST", f"/admin/students/{sid}/reset-gate-pin")
                        if r:
                            st.success(f"New gate PIN (give it to the parent, shown once): "
                                       f"**{r.json()['gate_pin']}**")
        else:
            st.info("No students yet.")

    elif menu == "Add student":
        with st.form("add_student"):
            c1, c2 = st.columns(2)
            sr = c1.text_input("SR number *")
            name = c2.text_input("Student name *")
            cls = c1.text_input("Class (e.g. 9-A)")
            house = c2.text_input("House")
            dob = c1.date_input("Date of birth", dt.date(2012, 1, 1), min_value=dt.date(1990, 1, 1))
            phone = c2.text_input("Parent phone")
            father = c1.text_input("Father name")
            mother = c2.text_input("Mother name")
            addr = st.text_area("Address")
            pw = st.text_input("Parent portal password (leave blank to auto-generate)")
            pin = st.text_input("Gate PIN, 4 to 6 digits (leave blank to auto-generate)")
            photo = st.file_uploader("Student photo *", type=["jpg", "jpeg", "png"])
            if st.form_submit_button("Save student"):
                if not (sr and name and photo):
                    st.error("SR number, name and photo are required.")
                else:
                    r = call("POST", "/admin/students",
                             data={"sr_no": sr, "name": name, "class_name": cls, "house": house, "dob": str(dob),
                                   "father_name": father, "mother_name": mother, "parent_phone": phone,
                                   "address": addr, "password": pw, "gate_pin": pin},
                             files={"photo": (photo.name, photo.getvalue(), "image/jpeg")})
                    if r:
                        d = r.json()
                        st.success(f"Student added. Give these to the parent (shown once):  "
                                   f"portal password **{d['parent_password']}**   |   gate PIN **{d['gate_pin']}**")

    elif menu == "Add guardian":
        st.caption("Register every person allowed to pick up / drop this student. Their photo is shown to the "
                   "guard at the gate after the PIN is entered, so it must show the face clearly.")
        sid = pick_student(key="gsel")
        if sid:
            name = st.text_input("Guardian name")
            rel = st.text_input("Relation (Father, Uncle...)")
            phone = st.text_input("Phone")
            img = photo_input("Guardian photo", "gphoto")
            if st.button("Save guardian", disabled=not (name and img)):
                r = call("POST", "/admin/guardians",
                         data={"student_id": sid, "name": name, "relation": rel, "phone": phone},
                         files={"photo": ("g.jpg", img, "image/jpeg")})
                if r:
                    st.success("Guardian saved.")

    elif menu == "Attendance":
        c1, c2 = st.columns(2)
        day = c1.date_input("Date", dt.date.today())
        cls = c2.text_input("Class filter (blank = all)")
        rows = get_json("/admin/attendance", params={"date": str(day), "class_name": cls}) or []
        if rows:
            df = pd.DataFrame(rows)
            edited = st.data_editor(
                df, hide_index=True, use_container_width=True, disabled=["student_id", "sr_no", "name"],
                column_config={"student_id": None,
                               "status": st.column_config.SelectboxColumn(options=["Present", "Absent", "Leave"])})
            if st.button("💾 Save attendance", type="primary"):
                body = [{"student_id": int(r.student_id), "date": str(day), "status": r.status}
                        for r in edited.itertuples()]
                res = post_json("/admin/attendance", body)
                if res:
                    st.success(f"Saved {res['saved']} records.")
        else:
            st.info("No students found.")

    elif menu == "Marks":
        sid = pick_student(key="msel")
        if sid:
            with st.form("marks"):
                c1, c2, c3, c4 = st.columns(4)
                exam = c1.text_input("Exam (e.g. Half-yearly)")
                subj = c2.text_input("Subject")
                mk = c3.number_input("Marks", 0.0, 1000.0, 0.0)
                mx = c4.number_input("Out of", 1.0, 1000.0, 100.0)
                if st.form_submit_button("Add marks"):
                    if post_json("/admin/marks", {"student_id": sid, "exam": exam, "subject": subj,
                                                   "marks": mk, "max_marks": mx}):
                        st.success("Marks added.")
            d = get_json(f"/admin/students/{sid}/overview")
            if d and d["marks"]:
                st.dataframe(pd.DataFrame(d["marks"]), use_container_width=True, hide_index=True)

    elif menu == "Teacher remarks":
        sid = pick_student(key="rsel", class_filter=True)
        if sid:
            remarks_ui(sid, can_delete=True)

    elif menu == "Leaves":
        st.subheader("Add approved leave")
        sid = pick_student(key="lsel")
        if sid:
            c1, c2, c3 = st.columns(3)
            f = c1.date_input("From", dt.date.today(), key="lf")
            t = c2.date_input("To", dt.date.today(), key="lt")
            back = c3.time_input("Report back by (on the last day)", dt.time(18, 0), key="lb")
            reason = st.text_input("Reason of leave")
            if st.button("Approve and save leave"):
                if post_json("/admin/leaves", {"student_id": sid, "from_date": str(f), "to_date": str(t),
                                                "return_by": hhmm(back), "reason": reason}):
                    st.success("Leave saved.")
        st.divider()
        st.subheader("Pending requests from parents")
        for l in get_json("/admin/leaves", params={"status": "Pending"}) or []:
            c1, c2, c3 = st.columns([5, 1, 1])
            c1.write(f"**{l['name']}** (SR {l['sr_no']}, {l['class_name']}) - {l['from_date']} to {l['to_date']} "
                     f"({l['days']} days), back by {l['return_by']} - {l['reason']}")
            if c2.button("Approve", key=f"a{l['id']}"):
                post_json(f"/admin/leaves/{l['id']}/decision", {"status": "Approved"})
                st.rerun()
            if c3.button("Reject", key=f"r{l['id']}"):
                post_json(f"/admin/leaves/{l['id']}/decision", {"status": "Rejected"})
                st.rerun()
        st.subheader("All leaves")
        allv = get_json("/admin/leaves") or []
        if allv:
            st.dataframe(pd.DataFrame(allv)[["sr_no", "name", "from_date", "to_date", "days", "return_by",
                                             "status", "reason"]],
                         use_container_width=True, hide_index=True)

    elif menu == "Currently outside":
        st.subheader("Students outside the hostel right now")
        outside_table()

    elif menu == "Movement log":
        rows = get_json("/admin/movements") or []
        if rows:
            movement_table(rows, key="admin_mvp")
            if st.button("Prepare CSV file of the full log"):
                r = call("GET", "/admin/movements/export")
                if r:
                    st.session_state.csv = r.content
            if st.session_state.get("csv"):
                st.download_button("⬇️ Download movement-log.csv", st.session_state.csv,
                                   file_name="movement-log.csv", mime="text/csv")
        else:
            st.info("No movement yet.")

    elif menu == "Staff accounts":
        for role, label in (("guard", "Guard"), ("teacher", "Teacher")):
            with st.form(f"{role}_form"):
                st.subheader(f"Create {label.lower()} account")
                u = st.text_input(f"{label} username", key=f"{role}_u")
                pw = st.text_input("Password (min 8 characters)", type="password", key=f"{role}_p")
                if st.form_submit_button(f"Create {label.lower()} account"):
                    if post_json(f"/admin/{role}s", {"username": u, "password": pw}):
                        st.success(f"{label} account created.")


# ------------------------------------------------------------------ SUPERADMIN
def super_page():
    st.title("🛡️ Super Admin (all JNVs)")
    st.subheader("Schools")
    sch = get_json("/super/schools") or []
    if sch:
        st.dataframe(pd.DataFrame(sch), use_container_width=True, hide_index=True)
    with st.form("school"):
        code = st.text_input("School code (e.g. JNV-PUNE)")
        name = st.text_input("School name")
        if st.form_submit_button("Add school"):
            if post_json("/super/schools", {"code": code, "name": name}):
                st.success("School added.")
                st.rerun()
    st.subheader("Create school admin")
    with st.form("admin"):
        code = st.text_input("School code", key="ac")
        u = st.text_input("Admin username")
        pw = st.text_input("Password (min 8 characters)", type="password")
        if st.form_submit_button("Create admin"):
            if post_json("/super/admins", {"school_code": code, "username": u, "password": pw}):
                st.success("Admin created.")


# ------------------------------------------------------------------ main
if "token" not in st.session_state:
    login_page()
else:
    st.sidebar.write(f"Logged in: **{st.session_state.name}** ({st.session_state.role})")
    if st.sidebar.button("Logout"):
        st.session_state.clear()
        st.rerun()
    {"parent": parent_page, "guard": guard_page, "teacher": teacher_page, "admin": admin_page,
     "superadmin": super_page}[st.session_state.role]()
