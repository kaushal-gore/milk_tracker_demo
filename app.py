import calendar
import os
import sqlite3
from datetime import date, datetime, time, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request, session

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dairy-hisab-prod-secret-2026")
app.permanent_session_lifetime = timedelta(days=30)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "milk_tracker.db")
IST = ZoneInfo("Asia/Kolkata")


# ---------------------------------------------------------------------------
# Database Helpers & Schema Initialization
# ---------------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now_ist() -> datetime:
    return datetime.now(IST)


def is_cutoff_passed(date_str: str, time_str: str, cutoff_mins: int) -> bool:
    """Strict IST check: blocks customer edits after (delivery_time - cutoff_mins)."""
    target_date = date.fromisoformat(date_str)
    hh, mm = map(int, time_str.split(":"))
    delivery_dt = datetime.combine(target_date, time(hh, mm), tzinfo=IST)
    cutoff_dt = delivery_dt - timedelta(minutes=int(cutoff_mins))
    return now_ist() > cutoff_dt


def is_month_frozen(conn, customer_id: int, month_key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM frozen_months WHERE customer_id = ? AND month_key = ?",
        (customer_id, month_key),
    ).fetchone()
    return row is not None


def get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            pin TEXT NOT NULL,
            rate_per_liter REAL NOT NULL DEFAULT 64.0,
            morning_qty REAL NOT NULL DEFAULT 1.0,
            morning_time TEXT NOT NULL DEFAULT '07:00',
            evening_qty REAL NOT NULL DEFAULT 0.0,
            evening_time TEXT NOT NULL DEFAULT '18:00',
            cutoff_minutes INTEGER NOT NULL DEFAULT 30,
            start_date TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            delivery_date TEXT NOT NULL,
            shift TEXT NOT NULL CHECK(shift IN ('morning', 'evening')),
            status TEXT NOT NULL CHECK(status IN ('scheduled', 'delivered', 'cancelled')),
            quantity REAL NOT NULL,
            rate_snapshot REAL NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            has_flag INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            UNIQUE(customer_id, delivery_date, shift),
            FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS frozen_months (
            customer_id INTEGER NOT NULL,
            month_key TEXT NOT NULL,
            amount_paid REAL NOT NULL DEFAULT 0,
            paid_at TEXT NOT NULL,
            PRIMARY KEY (customer_id, month_key),
            FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE CASCADE
        );
        """
    )

    # Default shop settings
    cur.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_name', 'Shree Krishna Daily Dairy')"
    )
    cur.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('admin_pin', ?)",
        (os.environ.get("ADMIN_PIN", "1234"),),
    )

    # commented Seed realistic demo data ONLY if customers table is completely empty
    # existing = cur.execute("SELECT COUNT(*) AS cnt FROM customers").fetchone()["cnt"]
    # if existing == 0:
    #     seed_demo_data(conn)

    conn.commit()
    conn.close()


def seed_demo_data(conn):
    """Creates 3 realistic customers & current-month history for instant vendor demos."""
    today = now_ist().date()
    first_of_month = today.replace(day=1).isoformat()

    demo_customers = [
        ("Rahul Sharma (Flat 102)", "9876543210", "1111", 64.0, 1.0, "07:00", 0.0, "18:00", 30, first_of_month),
        ("Priya Patil (B-204)", "9876543211", "2222", 66.0, 1.0, "06:45", 0.5, "18:30", 30, first_of_month),
        ("Amit Kulkarni (Row House 4)", "9876543212", "3333", 64.0, 0.5, "07:15", 0.0, "18:00", 30, first_of_month),
    ]

    cur = conn.cursor()
    cids = []
    for c in demo_customers:
        cur.execute(
            """
            INSERT INTO customers
            (name, phone, pin, rate_per_liter, morning_qty, morning_time, evening_qty, evening_time, cutoff_minutes, start_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            c,
        )
        cids.append(cur.lastrowid)

    # Populate past days of current month so billing & icons look rich immediately
    stamp = now_ist().strftime("%Y-%m-%d %H:%M")
    for day_num in range(1, today.day):
        d_str = today.replace(day=day_num).isoformat()

        # Rahul: mostly delivered, 1 cancelled day, 1 extra milk + comment day
        if day_num == 3:
            cur.execute(
                "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (cids[0], d_str, "morning", "cancelled", 1.0, 64.0, "", 0, stamp),
            )
        elif day_num == max(1, today.day - 1):
            cur.execute(
                "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (cids[0], d_str, "morning", "delivered", 1.5, 64.0, "[Customer]: Took extra 500ml packet for guests", 1, stamp),
            )
        else:
            cur.execute(
                "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (cids[0], d_str, "morning", "delivered", 1.0, 64.0, "", 0, stamp),
            )

        # Priya: Morning + Evening dual-shift customer
        cur.execute(
            "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (cids[1], d_str, "morning", "delivered", 1.0, 66.0, "", 0, stamp),
        )
        e_status = "cancelled" if day_num == 2 else "delivered"
        cur.execute(
            "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (cids[1], d_str, "evening", e_status, 0.5, 66.0, "", 0, stamp),
        )

        # Amit: 0.5L daily
        cur.execute(
            "INSERT INTO deliveries (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (cids[2], d_str, "morning", "delivered", 0.5, 64.0, "", 0, stamp),
        )


# ---------------------------------------------------------------------------
# Auth Decorators
# ---------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if "role" not in session:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapped


def vendor_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if session.get("role") != "vendor":
            return jsonify({"error": "Vendor access required"}), 403
        return f(*args, **kwargs)
    return wrapped


# ---------------------------------------------------------------------------
# Core Shift & Billing Builder
# ---------------------------------------------------------------------------
def build_day_shifts(customer_row, date_str: str, existing_rows: dict):
    """
    Auto-schedules active shifts on/after customer.start_date without requiring
    daily database inserts. Preserves rate_snapshot for Rate Change Protection.
    """
    if date_str < customer_row["start_date"]:
        return []

    shifts_out = []
    for shift_name in ("morning", "evening"):
        default_qty = float(customer_row[f"{shift_name}_qty"])
        delivery_time = customer_row[f"{shift_name}_time"]
        row = existing_rows.get((date_str, shift_name))

        if row is None and default_qty <= 0:
            continue

        status = row["status"] if row else "scheduled"
        qty = float(row["quantity"]) if row else default_qty
        rate = float(row["rate_snapshot"]) if row else float(customer_row["rate_per_liter"])
        comment = row["comment"] if row else ""
        has_flag = bool(row["has_flag"]) if row else False

        shifts_out.append(
            {
                "shift": shift_name,
                "status": status,
                "quantity": qty,
                "default_qty": default_qty,
                "rate": rate,
                "amount": round(qty * rate, 2) if status == "delivered" else 0.0,
                "expected_amount": round(qty * rate, 2),
                "delivery_time": delivery_time,
                "cutoff_minutes": int(customer_row["cutoff_minutes"]),
                "cutoff_passed": is_cutoff_passed(
                    date_str, delivery_time, customer_row["cutoff_minutes"]
                ),
                "comment": comment,
                "has_flag": has_flag,
            }
        )
    return shifts_out


def summarize_range(customer_row, start_str: str, end_str: str, conn):
    rows = conn.execute(
        """
        SELECT * FROM deliveries
        WHERE customer_id = ? AND delivery_date >= ? AND delivery_date <= ?
        """,
        (customer_row["id"], start_str, end_str),
    ).fetchall()
    row_map = {(r["delivery_date"], r["shift"]): r for r in rows}

    cur_d = date.fromisoformat(start_str)
    end_d = date.fromisoformat(end_str)

    days_delivered = 0
    days_cancelled = 0
    total_liters = 0.0
    total_amount = 0.0

    while cur_d <= end_d:
        d_str = cur_d.isoformat()
        day_shifts = build_day_shifts(customer_row, d_str, row_map)
        if day_shifts:
            any_delivered = any(s["status"] == "delivered" for s in day_shifts)
            all_cancelled = all(s["status"] == "cancelled" for s in day_shifts)
            if any_delivered:
                days_delivered += 1
            elif all_cancelled:
                days_cancelled += 1

            for s in day_shifts:
                if s["status"] == "delivered":
                    total_liters += s["quantity"]
                    total_amount += s["quantity"] * s["rate"]
        cur_d += timedelta(days=1)

    return {
        "start_date": start_str,
        "end_date": end_str,
        "days_delivered": days_delivered,
        "days_cancelled": days_cancelled,
        "total_liters": round(total_liters, 2),
        "total_amount": round(total_amount, 2),
    }


# ---------------------------------------------------------------------------
# Routes: Pages & Session Auth
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/me")
def api_me():
    conn = get_db()
    shop_name = get_setting(conn, "shop_name", "Shree Krishna Daily Dairy")
    today_str = now_ist().date().isoformat()
    role = session.get("role")

    if role == "customer":
        cust = conn.execute(
            "SELECT * FROM customers WHERE id = ? AND is_active = 1",
            (session.get("customer_id"),),
        ).fetchone()
        conn.close()
        if not cust:
            session.clear()
            return jsonify({"role": None, "shop_name": shop_name, "today": today_str})
        return jsonify(
            {
                "role": "customer",
                "shop_name": shop_name,
                "today": today_str,
                "customer": dict(cust),
            }
        )

    conn.close()
    return jsonify({"role": role, "shop_name": shop_name, "today": today_str})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(force=True)
    mode = data.get("mode", "customer")
    pin = str(data.get("pin", "")).strip()

    conn = get_db()
    if mode == "vendor":
        admin_pin = get_setting(conn, "admin_pin", "1234")
        conn.close()
        if pin == admin_pin:
            session.clear()
            session.permanent = True
            session["role"] = "vendor"
            return jsonify({"ok": True, "role": "vendor"})
        return jsonify({"error": "Invalid Admin PIN"}), 401

    phone = "".join(ch for ch in str(data.get("phone", "")) if ch.isdigit())[-10:]
    cust = conn.execute(
        "SELECT * FROM customers WHERE phone = ? AND pin = ? AND is_active = 1",
        (phone, pin),
    ).fetchone()
    conn.close()

    if not cust:
        return jsonify({"error": "Invalid Phone Number or 4-digit PIN"}), 401

    session.clear()
    session.permanent = True
    session["role"] = "customer"
    session["customer_id"] = cust["id"]
    return jsonify({"ok": True, "role": "customer", "customer": dict(cust)})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Routes: Calendar, Day Actions, Vacation Pause & Billing
# ---------------------------------------------------------------------------
@app.route("/api/calendar")
@login_required
def api_calendar():
    role = session["role"]
    month_key = request.args.get("month") or now_ist().strftime("%Y-%m")
    year, month = map(int, month_key.split("-"))

    if role == "customer":
        cid = session["customer_id"]
    else:
        cid = request.args.get("customer_id", type=int)

    conn = get_db()
    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    if not cust:
        conn.close()
        return jsonify({"error": "Customer not found"}), 404

    _, num_days = calendar.monthrange(year, month)
    start_str = f"{year:04d}-{month:02d}-01"
    end_str = f"{year:04d}-{month:02d}-{num_days:02d}"

    rows = conn.execute(
        """
        SELECT * FROM deliveries
        WHERE customer_id = ? AND delivery_date >= ? AND delivery_date <= ?
        """,
        (cid, start_str, end_str),
    ).fetchall()
    row_map = {(r["delivery_date"], r["shift"]): r for r in rows}

    frozen_row = conn.execute(
        "SELECT * FROM frozen_months WHERE customer_id = ? AND month_key = ?",
        (cid, month_key),
    ).fetchone()

    days_list = []
    for d in range(1, num_days + 1):
        d_str = f"{year:04d}-{month:02d}-{d:02d}"
        shifts = build_day_shifts(cust, d_str, row_map)

        if not shifts:
            icon = ""
            day_liters = 0.0
        else:
            has_flag = any(s["has_flag"] for s in shifts)
            all_cancelled = all(s["status"] == "cancelled" for s in shifts)
            non_cancelled = [s for s in shifts if s["status"] != "cancelled"]
            all_delivered = bool(non_cancelled) and all(
                s["status"] == "delivered" for s in non_cancelled
            )

            if has_flag:
                icon = "⚠️"
            elif all_cancelled:
                icon = "❌"
            elif all_delivered:
                icon = "✅"
            else:
                icon = "⏳"

            day_liters = round(
                sum(s["quantity"] for s in shifts if s["status"] != "cancelled"), 2
            )

        days_list.append(
            {
                "date": d_str,
                "day": d,
                "icon": icon,
                "day_liters": day_liters,
                "shifts": shifts,
            }
        )

    summary = summarize_range(cust, start_str, end_str, conn)
    conn.close()

    cust_dict = dict(cust)
    if role == "customer":
        cust_dict.pop("pin", None)

    return jsonify(
        {
            "customer": cust_dict,
            "month": month_key,
            "first_weekday": calendar.monthrange(year, month)[0],  # 0 = Mon
            "is_frozen": frozen_row is not None,
            "frozen_info": dict(frozen_row) if frozen_row else None,
            "days": days_list,
            "summary": summary,
        }
    )


@app.route("/api/delivery/update", methods=["POST"])
@login_required
def api_delivery_update():
    data = request.get_json(force=True)
    role = session["role"]
    cid = session["customer_id"] if role == "customer" else int(data.get("customer_id"))
    date_str = data.get("date", "")
    shift = data.get("shift", "morning")
    action = data.get("action", "")

    if shift not in ("morning", "evening"):
        return jsonify({"error": "Invalid shift"}), 400

    month_key = date_str[:7]
    conn = get_db()

    if is_month_frozen(conn, cid, month_key):
        conn.close()
        return jsonify({"error": "This month is marked PAID & FROZEN. Edits are locked."}), 400

    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    if not cust:
        conn.close()
        return jsonify({"error": "Customer not found"}), 404

    delivery_time = cust[f"{shift}_time"]
    default_qty = float(cust[f"{shift}_qty"])
    cutoff_passed = is_cutoff_passed(date_str, delivery_time, cust["cutoff_minutes"])

    existing = conn.execute(
        "SELECT * FROM deliveries WHERE customer_id = ? AND delivery_date = ? AND shift = ?",
        (cid, date_str, shift),
    ).fetchone()

    cur_status = existing["status"] if existing else "scheduled"
    cur_qty = float(existing["quantity"]) if existing else (default_qty if default_qty > 0 else 0.5)
    # Rate Change Protection: keep locked snapshot if row already exists
    cur_rate = float(existing["rate_snapshot"]) if existing else float(cust["rate_per_liter"])
    cur_comment = existing["comment"] if existing else ""
    cur_flag = int(existing["has_flag"]) if existing else 0

    if action in ("cancel", "schedule", "quantity"):
        if role == "customer" and cutoff_passed:
            conn.close()
            return jsonify({"error": "Cutoff time passed."}), 400
        if role == "customer" and cur_status == "delivered":
            conn.close()
            return jsonify({"error": "Already marked delivered."}), 400

        if action == "cancel":
            cur_status = "cancelled"
        elif action == "schedule":
            cur_status = "scheduled"
            if cur_qty <= 0:
                cur_qty = default_qty if default_qty > 0 else 0.5
        elif action == "quantity":
            new_qty = round(float(data.get("quantity", cur_qty)), 2)
            if new_qty <= 0 or new_qty > 50:
                conn.close()
                return jsonify({"error": "Quantity must be between 0.25 L and 50 L"}), 400
            cur_qty = new_qty
            if cur_status == "cancelled":
                cur_status = "scheduled"

    elif action == "deliver":
        if role != "vendor":
            conn.close()
            return jsonify({"error": "Only vendor can mark delivered"}), 403
        cur_status = "delivered"
        if "quantity" in data and data["quantity"] is not None:
            cur_qty = round(float(data["quantity"]), 2)

    elif action == "comment":
        note = str(data.get("comment", "")).strip()
        if not note:
            conn.close()
            return jsonify({"error": "Comment cannot be empty"}), 400
        author = "Customer" if role == "customer" else "Vendor"
        ts = now_ist().strftime("%d %b %I:%M %p")
        entry = f"[{author} • {ts}]: {note}"
        cur_comment = f"{cur_comment}\n{entry}".strip() if cur_comment else entry
        # Flag date whenever customer posts or vendor explicitly flags
        if role == "customer" or data.get("flag", False):
            cur_flag = 1

    elif action == "resolve_flag":
        if role != "vendor":
            conn.close()
            return jsonify({"error": "Only vendor can resolve flags"}), 403
        cur_flag = 0
    else:
        conn.close()
        return jsonify({"error": "Unknown action"}), 400

    stamp = now_ist().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO deliveries
        (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_id, delivery_date, shift) DO UPDATE SET
            status = excluded.status,
            quantity = excluded.quantity,
            comment = excluded.comment,
            has_flag = excluded.has_flag,
            updated_at = excluded.updated_at
        """,
        (cid, date_str, shift, cur_status, cur_qty, cur_rate, cur_comment, cur_flag, stamp),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/vacation", methods=["POST"])
@login_required
def api_vacation():
    data = request.get_json(force=True)
    role = session["role"]
    cid = session["customer_id"] if role == "customer" else int(data.get("customer_id"))
    start_str = data.get("start_date", "")
    end_str = data.get("end_date", "")

    try:
        start_d = date.fromisoformat(start_str)
        end_d = date.fromisoformat(end_str)
    except ValueError:
        return jsonify({"error": "Select valid start and end dates"}), 400

    if end_d < start_d or (end_d - start_d).days > 90:
        return jsonify({"error": "Invalid date range (max 90 days at once)"}), 400

    today_d = now_ist().date()
    if role == "customer" and start_d < today_d:
        return jsonify({"error": "Vacation start date cannot be in the past"}), 400

    conn = get_db()
    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    if not cust:
        conn.close()
        return jsonify({"error": "Customer not found"}), 404

    paused_shifts = 0
    skipped_cutoff = 0
    cur_d = start_d
    stamp = now_ist().strftime("%Y-%m-%d %H:%M:%S")

    while cur_d <= end_d:
        d_str = cur_d.isoformat()
        if not is_month_frozen(conn, cid, d_str[:7]):
            for shift_name in ("morning", "evening"):
                default_qty = float(cust[f"{shift_name}_qty"])
                if default_qty <= 0:
                    continue
                if role == "customer" and is_cutoff_passed(
                    d_str, cust[f"{shift_name}_time"], cust["cutoff_minutes"]
                ):
                    skipped_cutoff += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO deliveries
                    (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at)
                    VALUES (?, ?, ?, 'cancelled', ?, ?, '', 0, ?)
                    ON CONFLICT(customer_id, delivery_date, shift) DO UPDATE SET
                        status = CASE WHEN deliveries.status = 'delivered' THEN 'delivered' ELSE 'cancelled' END,
                        updated_at = excluded.updated_at
                    """,
                    (cid, d_str, shift_name, default_qty, float(cust["rate_per_liter"]), stamp),
                )
                paused_shifts += 1
        cur_d += timedelta(days=1)

    conn.commit()
    conn.close()
    msg = f"Paused {paused_shifts} scheduled delivery shift(s)."
    if skipped_cutoff:
        msg += f" ({skipped_cutoff} today shift skipped as cutoff passed)."
    return jsonify({"ok": True, "message": msg})


@app.route("/api/billing/range")
@login_required
def api_billing_range():
    role = session["role"]
    cid = session["customer_id"] if role == "customer" else request.args.get("customer_id", type=int)
    start_str = request.args.get("start_date", "")
    end_str = request.args.get("end_date", "")

    try:
        s_d = date.fromisoformat(start_str)
        e_d = date.fromisoformat(end_str)
        if e_d < s_d:
            raise ValueError
    except ValueError:
        return jsonify({"error": "Invalid start or end date"}), 400

    conn = get_db()
    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    if not cust:
        conn.close()
        return jsonify({"error": "Customer not found"}), 404

    result = summarize_range(cust, start_str, end_str, conn)
    conn.close()
    return jsonify(result)


# ---------------------------------------------------------------------------
# Routes: Vendor 5-Second Daily Workflow, Customer Setup & Month Freeze
# ---------------------------------------------------------------------------
@app.route("/api/vendor/today")
@vendor_required
def api_vendor_today():
    target_date = request.args.get("date") or now_ist().date().isoformat()
    shift = request.args.get("shift", "morning")
    if shift not in ("morning", "evening"):
        shift = "morning"

    conn = get_db()
    customers = conn.execute(
        "SELECT * FROM customers WHERE is_active = 1 ORDER BY name ASC"
    ).fetchall()

    rows = conn.execute(
        "SELECT * FROM deliveries WHERE delivery_date = ? AND shift = ?",
        (target_date, shift),
    ).fetchall()
    row_by_cid = {r["customer_id"]: r for r in rows}

    active_list = []
    cancelled_list = []
    total_liters_needed = 0.0
    delivered_count = 0

    for cust in customers:
        if target_date < cust["start_date"]:
            continue
        default_qty = float(cust[f"{shift}_qty"])
        row = row_by_cid.get(cust["id"])
        if row is None and default_qty <= 0:
            continue

        status = row["status"] if row else "scheduled"
        qty = float(row["quantity"]) if row else default_qty
        rate = float(row["rate_snapshot"]) if row else float(cust["rate_per_liter"])
        frozen = is_month_frozen(conn, cust["id"], target_date[:7])

        item = {
            "customer_id": cust["id"],
            "name": cust["name"],
            "phone": cust["phone"],
            "delivery_time": cust[f"{shift}_time"],
            "status": status,
            "quantity": qty,
            "rate": rate,
            "comment": row["comment"] if row else "",
            "has_flag": bool(row["has_flag"]) if row else False,
            "is_frozen": frozen,
        }

        if status == "cancelled":
            cancelled_list.append(item)
        else:
            active_list.append(item)
            total_liters_needed += qty
            if status == "delivered":
                delivered_count += 1

    # Fetch any unresolved flagged comments across all dates so vendor never misses an issue
    flagged_rows = conn.execute(
        """
        SELECT d.customer_id, d.delivery_date, d.shift, d.comment, c.name
        FROM deliveries d
        JOIN customers c ON c.id = d.customer_id
        WHERE d.has_flag = 1
        ORDER BY d.delivery_date DESC
        LIMIT 15
        """
    ).fetchall()

    conn.close()
    return jsonify(
        {
            "date": target_date,
            "shift": shift,
            "active": active_list,
            "cancelled": cancelled_list,
            "stats": {
                "active_customers": len(active_list),
                "delivered_customers": delivered_count,
                "cancelled_customers": len(cancelled_list),
                "total_liters_needed": round(total_liters_needed, 2),
            },
            "flagged": [dict(f) for f in flagged_rows],
        }
    )


@app.route("/api/vendor/bulk-deliver", methods=["POST"])
@vendor_required
def api_vendor_bulk_deliver():
    data = request.get_json(force=True)
    target_date = data.get("date") or now_ist().date().isoformat()
    shift = data.get("shift", "morning")
    month_key = target_date[:7]

    conn = get_db()
    customers = conn.execute(
        "SELECT * FROM customers WHERE is_active = 1"
    ).fetchall()

    updated = 0
    stamp = now_ist().strftime("%Y-%m-%d %H:%M:%S")

    for cust in customers:
        if target_date < cust["start_date"] or is_month_frozen(conn, cust["id"], month_key):
            continue

        default_qty = float(cust[f"{shift}_qty"])
        existing = conn.execute(
            "SELECT * FROM deliveries WHERE customer_id = ? AND delivery_date = ? AND shift = ?",
            (cust["id"], target_date, shift),
        ).fetchone()

        if existing is None and default_qty <= 0:
            continue
        if existing and existing["status"] == "cancelled":
            continue

        qty = float(existing["quantity"]) if existing else default_qty
        rate = float(existing["rate_snapshot"]) if existing else float(cust["rate_per_liter"])

        conn.execute(
            """
            INSERT INTO deliveries
            (customer_id, delivery_date, shift, status, quantity, rate_snapshot, comment, has_flag, updated_at)
            VALUES (?, ?, ?, 'delivered', ?, ?, '', 0, ?)
            ON CONFLICT(customer_id, delivery_date, shift) DO UPDATE SET
                status = 'delivered',
                updated_at = excluded.updated_at
            """,
            (cust["id"], target_date, shift, qty, rate, stamp),
        )
        updated += 1

    conn.commit()
    conn.close()
    return jsonify({"ok": True, "updated": updated})


@app.route("/api/customers", methods=["GET", "POST"])
@vendor_required
def api_customers():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute(
            "SELECT * FROM customers ORDER BY is_active DESC, name ASC"
        ).fetchall()
        conn.close()
        return jsonify([dict(r) for r in rows])

    data = request.get_json(force=True)
    cid = data.get("id")
    name = str(data.get("name", "")).strip()
    phone = "".join(ch for ch in str(data.get("phone", "")) if ch.isdigit())[-10:]
    pin = str(data.get("pin", "")).strip()
    rate = float(data.get("rate_per_liter", 64))
    m_qty = float(data.get("morning_qty", 1.0))
    m_time = str(data.get("morning_time", "07:00")).strip()
    e_qty = float(data.get("evening_qty", 0.0))
    e_time = str(data.get("evening_time", "18:00")).strip()
    cutoff = int(data.get("cutoff_minutes", 30))
    start_date = data.get("start_date") or now_ist().date().isoformat()
    is_active = 1 if data.get("is_active", True) else 0

    if not name or len(phone) != 10 or len(pin) != 4 or not pin.isdigit():
        conn.close()
        return jsonify({"error": "Enter valid Name, 10-digit Phone, and 4-digit numeric PIN"}), 400
    if m_qty <= 0 and e_qty <= 0:
        conn.close()
        return jsonify({"error": "Set at least Morning or Evening quantity above 0 L"}), 400

    try:
        if cid:
            conn.execute(
                """
                UPDATE customers SET
                    name=?, phone=?, pin=?, rate_per_liter=?,
                    morning_qty=?, morning_time=?, evening_qty=?, evening_time=?,
                    cutoff_minutes=?, start_date=?, is_active=?
                WHERE id=?
                """,
                (name, phone, pin, rate, m_qty, m_time, e_qty, e_time, cutoff, start_date, is_active, cid),
            )
        else:
            conn.execute(
                """
                INSERT INTO customers
                (name, phone, pin, rate_per_liter, morning_qty, morning_time, evening_qty, evening_time, cutoff_minutes, start_date, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (name, phone, pin, rate, m_qty, m_time, e_qty, e_time, cutoff, start_date),
            )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "A customer with this phone number already exists"}), 400

    conn.close()
    return jsonify({"ok": True})


@app.route("/api/customers/<int:cid>", methods=["DELETE"])
@vendor_required
def api_delete_customer(cid):
    conn = get_db()
    conn.execute("DELETE FROM customers WHERE id = ?", (cid,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/month/freeze", methods=["POST"])
@vendor_required
def api_month_freeze():
    data = request.get_json(force=True)
    cid = int(data["customer_id"])
    month_key = data["month"]
    freeze = bool(data.get("freeze", True))
    amount_paid = float(data.get("amount_paid", 0))

    conn = get_db()
    if freeze:
        conn.execute(
            """
            INSERT OR REPLACE INTO frozen_months (customer_id, month_key, amount_paid, paid_at)
            VALUES (?, ?, ?, ?)
            """,
            (cid, month_key, amount_paid, now_ist().strftime("%d %b %Y %I:%M %p")),
        )
    else:
        conn.execute(
            "DELETE FROM frozen_months WHERE customer_id = ? AND month_key = ?",
            (cid, month_key),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/settings", methods=["POST"])
@vendor_required
def api_settings():
    data = request.get_json(force=True)
    conn = get_db()
    shop_name = str(data.get("shop_name", "")).strip()
    new_pin = str(data.get("admin_pin", "")).strip()

    if shop_name:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('shop_name', ?)",
            (shop_name,),
        )
    if new_pin:
        if len(new_pin) < 4 or not new_pin.isdigit():
            conn.close()
            return jsonify({"error": "Admin PIN must be at least 4 digits"}), 400
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('admin_pin', ?)",
            (new_pin,),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
