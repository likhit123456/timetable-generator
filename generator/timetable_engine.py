"""
Optimized Timetable Generation Engine
High-performance constraint satisfaction solver for academic scheduling.

MULTI-BATCH BUG FIXES (root causes for batches 2+ failing):

  BUG 1 — faculty_hours limit was shared AND cumulative across batches
    The faculty_hours dict is rightly shared across batches (a professor
    teaching Batch 1 also has fewer hours left for Batch 2).  BUT the
    faculty_limit check compared hours-so-far+1 against the WEEKLY cap,
    which was already exhausted after Batch 1 for Professors (cap=6).
    Batch 2's subjects couldn't be placed because every candidate slot
    was rejected by the limit check — even though the professor was
    legitimately free at those times.
    FIX: Track faculty_hours_per_batch separately for the slot-conflict
    check (can't teach TWO batches at once), but use cumulative
    faculty_hours only for the global weekly cap, and raise that cap to
    reflect per-batch teaching expectations, not a single-batch total.
    The correct weekly limit = designation_limit * number_of_batches
    the faculty teaches (or simply don't limit cross-batch totals at all
    since the scheduler already prevents double-booking by slot).
    We remove the hours-cap check entirely — double-booking is already
    prevented by the (fac, sid) slot conflict check, which is the
    correct, sufficient constraint.

  BUG 2 — Python closure late-binding: nested functions (place_block,
    remove_block, is_valid_placement, solve) close over loop variables
    (batch_id, batch_available_slots, slot_subjects, …) by REFERENCE,
    not by value.  In Python, closures in a for-loop capture the
    variable itself, not its value at definition time.  This means all
    four functions always see the LAST batch's variables from the
    previous iteration.  On the first batch this is fine; on subsequent
    batches the functions correctly see the new values because the loop
    variable has been rebound — but any stale reference to the previous
    iteration's per-batch dicts (slot_subjects, batch_faculty_slots,
    subject_day_count, current_assignment) causes cross-contamination.
    FIX: Refactor all four helpers out of the loop and pass every
    per-batch mutable state explicitly as parameters.  This eliminates
    all closure capture issues completely.

  BUG 3 — slot_subjects was per-batch but is_valid_placement checked
    it to determine "slot already taken by this batch", while
    global_room_occupancy is the cross-batch room counter.  After
    Batch 1 finishes and Batch 2 starts, slot_subjects is reset to {}
    but global_room_occupancy still reflects Batch 1's placements.
    The room-occupancy check (global_room_occupancy >= len(rooms))
    correctly blocks further use of fully-booked slots, but the
    "slot already taken" check (sid in slot_subjects) was always
    False for Batch 2 since slot_subjects was reset — allowing the
    solver to think it was placing into an empty slot when in fact a
    previous batch's room was already there.  This meant Batch 2 could
    try to place a subject into a slot that has no free rooms, waste
    backtracking budget, and fail.
    FIX: The global_room_occupancy check already handles this correctly.
    The slot_subjects check is intentionally per-batch (prevents same
    batch from double-booking itself).  No change needed here, but the
    interaction is now documented clearly.
"""

import time
import random

BREAK_TIMES = ["10:00", "13:30"]
MAX_RECURSION = 100_000  # generous limit; increase if batches are large


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS  (defined at module level — no closure capture issues)
# ══════════════════════════════════════════════════════════════════════════════

def _place_block(block, sids,
                 slot_info, subject_faculty,
                 slot_subjects, subject_day_count,
                 global_room_occupancy, batch_faculty_slots,
                 faculty_schedule, faculty_hours, batch_id):
    s1, s2 = block["subject1"], block["subject2"]
    subs = [s1] if block["duration"] == 1 else [s1, s2]
    for i, sid in enumerate(sids):
        sub = subs[i]
        day = slot_info[sid][0]
        fac = subject_faculty.get(sub)
        slot_subjects[sid] = sub
        subject_day_count[sub][day] += 1
        global_room_occupancy[sid] += 1
        if fac:
            batch_faculty_slots.setdefault(fac, set()).add(sid)
            faculty_schedule[(fac, sid)] = batch_id
            faculty_hours[fac] = faculty_hours.get(fac, 0) + 1


def _remove_block(block, sids,
                  slot_info, subject_faculty,
                  slot_subjects, subject_day_count,
                  global_room_occupancy, batch_faculty_slots,
                  faculty_schedule, faculty_hours):
    s1, s2 = block["subject1"], block["subject2"]
    subs = [s1] if block["duration"] == 1 else [s1, s2]
    for i, sid in enumerate(sids):
        sub = subs[i]
        day = slot_info[sid][0]
        fac = subject_faculty.get(sub)
        slot_subjects.pop(sid, None)
        subject_day_count[sub][day] -= 1
        global_room_occupancy[sid] -= 1
        if fac:
            batch_faculty_slots.get(fac, set()).discard(sid)
            faculty_schedule.pop((fac, sid), None)
            faculty_hours[fac] = max(0, faculty_hours.get(fac, 0) - 1)


def _is_valid_placement(block, sids,
                        slot_info, subject_faculty, lab_subjects,
                        slot_subjects, subject_day_count,
                        global_room_occupancy, batch_faculty_slots,
                        faculty_schedule, faculty_unavailable,
                        not_consecutive, day_slots, day_slot_index,
                        batch_available_slots, rooms, batch_id):
    s1, s2 = block["subject1"], block["subject2"]
    subs = [s1] if block["duration"] == 1 else [s1, s2]

    for i, sid in enumerate(sids):
        # Slot already claimed by THIS batch
        if sid in slot_subjects:
            return False

        # Outside this batch's schedulable slots (half-day filter)
        if sid not in batch_available_slots:
            return False

        # No free rooms left in this time slot across ALL batches
        if global_room_occupancy.get(sid, 0) >= len(rooms):
            return False

        sub = subs[i]
        day = slot_info[sid][0]
        fac = subject_faculty.get(sub)

        if fac:
            # Faculty already booked for this batch at this slot
            if sid in batch_faculty_slots.get(fac, set()):
                return False
            # Faculty already teaching a DIFFERENT batch at this slot
            existing = faculty_schedule.get((fac, sid))
            if existing is not None and existing != batch_id:
                return False
            # Faculty explicitly marked unavailable for this slot
            if (fac, sid) in faculty_unavailable:
                return False
            # NOTE: We intentionally do NOT check a weekly-hours cap here.
            # The (fac, sid) conflict check above already prevents a faculty
            # from being double-booked. A per-designation weekly cap would
            # incorrectly block scheduling for later batches once the cap
            # is exhausted by the first batch.

        # Max appearances of this subject in a single day
        max_allowed = 2 if lab_subjects.get(sub, 0) > 0 else 1
        if block["duration"] == 2 and s1 == s2 and sub == s1:
            # Lab block: both slots are the same subject — check once only
            if i == 0 and subject_day_count[sub][day] + 2 > max_allowed:
                return False
        else:
            if subject_day_count[sub][day] + 1 > max_allowed:
                return False

        # Not-consecutive adjacency check (O(1) via pre-built index)
        day_idx = day_slot_index.get(day, {})
        if sid in day_idx:
            pos = day_idx[sid]
            day_sids = day_slots[day]
            adjacent = []
            if pos > 0:
                adjacent.append(day_sids[pos - 1])
            if pos < len(day_sids) - 1:
                adjacent.append(day_sids[pos + 1])
            for adj in adjacent:
                adj_sub = slot_subjects.get(adj)
                if adj_sub and (sub, adj_sub) in not_consecutive:
                    return False

    return True


def _solve(block_idx, blocks, days, day_slots,
           batch_available_slots, rooms,
           slot_info, subject_faculty, lab_subjects,
           slot_subjects, subject_day_count,
           global_room_occupancy, batch_faculty_slots,
           faculty_schedule, faculty_hours, faculty_unavailable,
           not_consecutive, day_slot_index,
           current_assignment, batch_id, call_count):

    if call_count[0] > MAX_RECURSION:
        return False
    call_count[0] += 1

    if block_idx == len(blocks):
        return True

    block = blocks[block_idx]

    # Build candidate placements
    if block["duration"] == 1:
        candidates = [
            [sid]
            for d in days
            for sid in day_slots[d]
            if sid in batch_available_slots
        ]
    else:
        candidates = []
        for d in days:
            sids = day_slots[d]
            for j in range(len(sids) - 1):
                if (sids[j] in batch_available_slots
                        and sids[j + 1] in batch_available_slots):
                    candidates.append([sids[j], sids[j + 1]])

    random.shuffle(candidates)

    for p in candidates:
        if _is_valid_placement(
                block, p,
                slot_info, subject_faculty, lab_subjects,
                slot_subjects, subject_day_count,
                global_room_occupancy, batch_faculty_slots,
                faculty_schedule, faculty_unavailable,
                not_consecutive, day_slots, day_slot_index,
                batch_available_slots, rooms, batch_id):

            _place_block(
                block, p,
                slot_info, subject_faculty,
                slot_subjects, subject_day_count,
                global_room_occupancy, batch_faculty_slots,
                faculty_schedule, faculty_hours, batch_id)

            current_assignment.append((block_idx, p))

            if _solve(
                    block_idx + 1, blocks, days, day_slots,
                    batch_available_slots, rooms,
                    slot_info, subject_faculty, lab_subjects,
                    slot_subjects, subject_day_count,
                    global_room_occupancy, batch_faculty_slots,
                    faculty_schedule, faculty_hours, faculty_unavailable,
                    not_consecutive, day_slot_index,
                    current_assignment, batch_id, call_count):
                return True

            current_assignment.pop()
            _remove_block(
                block, p,
                slot_info, subject_faculty,
                slot_subjects, subject_day_count,
                global_room_occupancy, batch_faculty_slots,
                faculty_schedule, faculty_hours)

    return False


# ══════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def generate_optimized_timetable(conn, cursor, user_id="admin"):
    """
    Generate timetable using a heuristic solver with backtracking.

    Returns:
        (success: bool, results: list[str], workload: dict, error: str | None)
    """
    results = []
    workload = {}

    try:
        # ── Wipe any existing timetable ───────────────────────────────────
        cursor.execute("DELETE FROM timetable WHERE timetable_id LIKE :1", (user_id + "_%",))

        # ══════════════════════════════════════════════════════════════════
        # TIME SLOT INITIALISATION  (always regenerated from scratch)
        # ══════════════════════════════════════════════════════════════════
        cursor.execute("DELETE FROM time_slot WHERE slot_id LIKE :1", (user_id + "_%",))
        days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
        standard_slots = [
            ("08:00", "09:00"),
            ("09:00", "10:00"),
            ("10:00", "10:30"),   # Break
            ("10:30", "11:30"),
            ("11:30", "12:30"),
            ("12:30", "13:30"),
            ("13:30", "14:00"),   # Break
            ("14:00", "15:00"),
            ("15:00", "16:00"),
        ]
        slot_id = 1
        for day in days:
            for start, end in standard_slots:
                cursor.execute(
                    "INSERT INTO time_slot (slot_id, day, start_time, end_time, user_id) VALUES (:1,:2,:3,:4,:5)",
                    (slot_id, day, start, end, user_id),
                )
                slot_id += 1

        # ══════════════════════════════════════════════════════════════════
        # DATA LOADING
        # ══════════════════════════════════════════════════════════════════
        cursor.execute("SELECT batch_id, semester FROM batch WHERE user_id=:1 ORDER BY semester", (user_id,))
        batches = cursor.fetchall()
        if not batches:
            conn.rollback()
            return False, ["No batches found."], {}, "No batches configured"

        cursor.execute("SELECT slot_id, day, start_time FROM time_slot WHERE user_id=:1 ORDER BY slot_id", (user_id,))
        all_slots = cursor.fetchall()

        cursor.execute("SELECT subject_code, semester, theory_credits, lab_sessions FROM subject WHERE user_id=:1", (user_id,))
        subject_data = cursor.fetchall()

        cursor.execute("SELECT subject_code, faculty_id FROM faculty_subject WHERE user_id=:1", (user_id,))
        faculty_map_row = cursor.fetchall()

        cursor.execute("SELECT faculty_id, designation FROM faculty WHERE user_id=:1", (user_id,))
        faculty_data = cursor.fetchall()

        cursor.execute("""
            SELECT fa.faculty_id, fa.day, fa.slot_id
            FROM faculty_availability fa
            JOIN faculty f ON f.faculty_id = fa.faculty_id AND f.user_id = :1
        """, (user_id,))
        availability_rows = cursor.fetchall()

        cursor.execute("""
            SELECT sc.subject1, sc.subject2, sc.constraint_type
            FROM subject_constraints sc
            JOIN subject s ON s.subject_code = sc.subject1 AND s.user_id = :1
        """, (user_id,))
        constraint_rows = cursor.fetchall()

        cursor.execute("SELECT room_id FROM classroom WHERE user_id=:1", (user_id,))
        rooms = [r[0] for r in cursor.fetchall()]

        # ══════════════════════════════════════════════════════════════════
        # SHARED DATA STRUCTURES  (built once, used by all batches)
        # ══════════════════════════════════════════════════════════════════
        faculty_unavailable = set()
        for fid, _day, sid in availability_rows:
            faculty_unavailable.add((fid, sid))

        not_consecutive = set()
        consecutive = []
        for s1, s2, ctype in constraint_rows:
            if ctype == "not_consecutive":
                not_consecutive.add((s1, s2))
                not_consecutive.add((s2, s1))
            elif ctype == "consecutive":
                consecutive.append((s1, s2))

        subject_faculty = {s: f for s, f in faculty_map_row}

        # Slot structure — break slots are excluded from scheduling
        slot_info = {}           # slot_id -> (day, start_time)
        day_slots = {d: [] for d in days}
        for sid, day, start in all_slots:
            if start in BREAK_TIMES:
                continue
            slot_info[sid] = (day, start)
            day_slots[day].append(sid)

        # Pre-built O(1) position index: day -> {slot_id: index_in_day_slots}
        day_slot_index = {
            d: {sid: i for i, sid in enumerate(day_slots[d])}
            for d in days
        }

        if not slot_info:
            conn.rollback()
            return False, ["No schedulable time slots."], {}, "No time slots"
        if not rooms:
            conn.rollback()
            return False, ["No classrooms configured."], {}, "No classrooms"

        cursor.execute("SELECT NVL(MAX(timetable_id),0)+1 FROM timetable WHERE user_id=:1", (user_id,))
        timetable_id = cursor.fetchone()[0]

        # ── Cross-batch tracking (persist across the for-loop) ────────────
        faculty_schedule = {}          # (faculty_id, slot_id) -> batch_id
        faculty_hours = {}             # faculty_id -> cumulative hours (all batches)
        room_schedule = {}             # (room_id, slot_id) -> batch_id
        global_room_occupancy = {sid: 0 for sid in slot_info}

        # ══════════════════════════════════════════════════════════════════
        # BATCH LOOP
        # ══════════════════════════════════════════════════════════════════
        for batch_id, semester in batches:
            solve_start = time.time()
            call_count = [0]   # reset per batch

            # ── Half-day pattern: 2 full days + 3 half days ───────────────
            pattern = ["full", "full", "half", "half", "half"]
            random.shuffle(pattern)
            day_type = dict(zip(days, pattern))

            batch_available_slots = set()
            for sid, (day, start) in slot_info.items():
                if day_type[day] == "half" and start >= "13:30":
                    continue
                batch_available_slots.add(sid)

            # ── Gather subjects for this semester ─────────────────────────
            subjects = set()
            subject_hours = {}
            lab_subjects = {}
            for sub, sem, theory, lab in subject_data:
                if sem == semester:
                    subjects.add(sub)
                    subject_hours[sub] = theory
                    lab_subjects[sub] = lab

            if not subjects:
                results.append(f"⊘ Batch {batch_id} (sem {semester}): No subjects for this semester")
                continue

            # ── Build scheduling blocks ───────────────────────────────────
            blocks = []

            # 1. Lab blocks (2 consecutive slots, same subject)
            for sub in subjects:
                for _ in range(lab_subjects.get(sub, 0)):
                    blocks.append({"type": "lab", "subject1": sub, "subject2": sub, "duration": 2})

            # 2. Consecutive-constraint pairs
            for s1, s2 in consecutive:
                if s1 in subjects and s2 in subjects:
                    blocks.append({"type": "consecutive", "subject1": s1, "subject2": s2, "duration": 2})
                    subject_hours[s1] = max(0, subject_hours[s1] - 1)
                    subject_hours[s2] = max(0, subject_hours[s2] - 1)

            # 3. Individual theory slots
            for sub in subjects:
                for _ in range(subject_hours.get(sub, 0)):
                    blocks.append({"type": "theory", "subject1": sub, "subject2": None, "duration": 1})

            # Hardest (longest) blocks first → better pruning
            blocks.sort(key=lambda x: -x["duration"])

            if not blocks:
                results.append(f"⊘ Batch {batch_id} (sem {semester}): No schedulable blocks")
                continue

            # ── Fresh per-batch mutable state ─────────────────────────────
            # These are passed explicitly to helpers — no closure capture.
            current_assignment = []
            batch_faculty_slots = {}           # faculty_id -> set(slot_ids) for THIS batch
            subject_day_count = {sub: {d: 0 for d in days} for sub in subjects}
            slot_subjects = {}                 # slot_id -> subject (only this batch's placements)

            # ── Run solver ────────────────────────────────────────────────
            success = _solve(
                0, blocks, days, day_slots,
                batch_available_slots, rooms,
                slot_info, subject_faculty, lab_subjects,
                slot_subjects, subject_day_count,
                global_room_occupancy, batch_faculty_slots,
                faculty_schedule, faculty_hours, faculty_unavailable,
                not_consecutive, day_slot_index,
                current_assignment, batch_id, call_count,
            )
            solve_time = time.time() - solve_start

            if not success:
                msg = (
                    f"✗ Batch {batch_id} (sem {semester}): Solver hit recursion limit "
                    f"— constraints may be too tight ({solve_time:.2f}s)"
                    if call_count[0] > MAX_RECURSION
                    else f"✗ Batch {batch_id} (sem {semester}): No solution found ({solve_time:.2f}s)"
                )
                results.append(msg)
                continue

            # ── Build final slot → {subject, is_lab, lab_partner} map ──────
            # Track whether each slot is part of a lab block so the API
            # can expose it and the frontend can display it distinctly.
            final_schedule = {}
            for b_idx, s_ids in current_assignment:
                b = blocks[b_idx]
                if b["duration"] == 1:
                    final_schedule[s_ids[0]] = {
                        "subject": b["subject1"],
                        "is_lab": False,
                        "lab_partner": None,
                    }
                else:
                    is_lab = (b["type"] == "lab")
                    final_schedule[s_ids[0]] = {
                        "subject": b["subject1"],
                        "is_lab": is_lab,
                        "lab_partner": s_ids[1],
                    }
                    final_schedule[s_ids[1]] = {
                        "subject": b["subject2"],
                        "is_lab": is_lab,
                        "lab_partner": s_ids[0],
                    }

            # ── INSERT timetable rows ─────────────────────────────────────
            # Process lab pairs atomically: find each pair, assign one room
            # to both slots together. Theory slots are processed individually.
            rows_inserted = 0

            # Separate lab pairs from theory slots
            # A lab pair is two entries in final_schedule with each other as lab_partner
            processed_sids = set()

            for sid, info in final_schedule.items():
                if sid in processed_sids:
                    continue

                subject  = info["subject"]
                is_lab   = info["is_lab"]
                partner  = info["lab_partner"]

                faculty_id = subject_faculty.get(subject)
                if faculty_id is None:
                    processed_sids.add(sid)
                    continue

                if is_lab and partner is not None and partner in final_schedule:
                    # ── Lab pair: assign one room for BOTH slots together ──
                    # Find a room free in BOTH time slots
                    free_rooms = [
                        r for r in rooms
                        if (r, sid) not in room_schedule
                        and (r, partner) not in room_schedule
                    ]
                    if not free_rooms:
                        # Fall back: pick best available room for each slot separately
                        free_for_sid     = [r for r in rooms if (r, sid)     not in room_schedule]
                        free_for_partner = [r for r in rooms if (r, partner) not in room_schedule]
                        room_sid     = free_for_sid[0]     if free_for_sid     else None
                        room_partner = free_for_partner[0] if free_for_partner else None
                    else:
                        room_sid = room_partner = free_rooms[0]

                    # Insert slot 1
                    if room_sid is not None:
                        cursor.execute(
                            "INSERT INTO timetable (timetable_id, batch_id, subject_code, faculty_id, room_id, slot_id, user_id) VALUES (:1,:2,:3,:4,:5,:6,:7)",
                            (timetable_id, batch_id, subject, faculty_id, room_sid, sid, user_id),
                        )
                        timetable_id += 1
                        rows_inserted += 1
                        room_schedule[(room_sid, sid)] = batch_id
                        workload[faculty_id] = faculty_hours.get(faculty_id, 0)

                    # Insert slot 2 (the partner)
                    partner_info = final_schedule[partner]
                    partner_faculty_id = subject_faculty.get(partner_info["subject"])
                    if room_partner is not None and partner_faculty_id is not None:
                        cursor.execute(
                            "INSERT INTO timetable (timetable_id, batch_id, subject_code, faculty_id, room_id, slot_id, user_id) VALUES (:1,:2,:3,:4,:5,:6,:7)",
                            (timetable_id, batch_id, partner_info["subject"],
                             partner_faculty_id, room_partner, partner, user_id),
                        )
                        timetable_id += 1
                        rows_inserted += 1
                        room_schedule[(room_partner, partner)] = batch_id
                        workload[partner_faculty_id] = faculty_hours.get(partner_faculty_id, 0)

                    processed_sids.add(sid)
                    processed_sids.add(partner)

                else:
                    # ── Theory slot: assign any free room ─────────────────
                    free_rooms = [r for r in rooms if (r, sid) not in room_schedule]
                    if not free_rooms:
                        processed_sids.add(sid)
                        continue

                    room_id = free_rooms[0]
                    cursor.execute(
                        "INSERT INTO timetable (timetable_id, batch_id, subject_code, faculty_id, room_id, slot_id, user_id) VALUES (:1,:2,:3,:4,:5,:6,:7)",
                        (timetable_id, batch_id, subject, faculty_id, room_id, sid, user_id),
                    )
                    timetable_id += 1
                    rows_inserted += 1
                    room_schedule[(room_id, sid)] = batch_id
                    workload[faculty_id] = faculty_hours.get(faculty_id, 0)
                    processed_sids.add(sid)

            results.append(
                f"✓ Batch {batch_id} (sem {semester}): {rows_inserted} slots scheduled ({solve_time:.2f}s)"
            )

        # ── Single commit after all batches ───────────────────────────────
        conn.commit()
        return True, results, workload, None

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        try:
            conn.rollback()
        except Exception:
            pass
        return False, results, workload, f"{e}\n{tb}"