"""
Seoul Station Stock Management System - Main Flask Application
Inventory, dispatch, pricing, expiry tracking, invoices, PDF/email reports, and role-based workflows.
"""

import os
import io
import csv
import json
import datetime
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, jsonify, g, Response
)
from werkzeug.security import generate_password_hash, check_password_hash
import database
import pdf_utils

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'seoul-station-super-secret-key-2026')

DB_PATH = database.DB_PATH

# Ensure database schema, migrations, and seed data exist on WSGI / serverless startup
database.ensure_db_ready()


# --- Database Connection Helpers ---
def get_db():
    if 'db' not in g:
        database.ensure_db_ready()
        g.db = database.get_db()
    return g.db


@app.teardown_appcontext
def close_db(e=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()


# --- Shared Helpers ---
def is_ajax():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def generate_invoice_number(prefix, record_id):
    date_part = datetime.date.today().strftime('%Y%m%d')
    return f"{prefix}-{date_part}-{int(record_id):04d}"


def create_admin_alert(db, from_user_id, message, notif_type='activity', transfer_id=None, product_id=None):
    """Logs an activity notification visible on the Admin Alerts feed."""
    db.execute(
        """INSERT INTO notifications (transfer_id, from_user, to_role, message, is_read, notif_type, product_id)
           VALUES (?, ?, 'admin', ?, 0, ?, ?)""",
        (transfer_id, from_user_id, message, notif_type, product_id)
    )


def get_smtp_config(db):
    """Loads SMTP settings from app_settings table with environment variable fallback."""
    rows = db.execute("SELECT setting_key, setting_value FROM app_settings").fetchall()
    saved = {r['setting_key']: r['setting_value'] for r in rows}
    return {
        'smtp_host': saved.get('smtp_host') or os.environ.get('SMTP_HOST', 'smtp.gmail.com'),
        'smtp_port': saved.get('smtp_port') or os.environ.get('SMTP_PORT', '587'),
        'smtp_user': saved.get('smtp_user') or os.environ.get('SMTP_USER', ''),
        'smtp_pass': saved.get('smtp_pass') or os.environ.get('SMTP_PASS', ''),
        'smtp_from': saved.get('smtp_from') or os.environ.get('SMTP_FROM', ''),
    }


def get_expiring_batches(db, days=14, only_undismissed=False):
    """Returns batches expiring within `days` (or already expired) that still have stock on hand."""
    today = datetime.date.today()
    cutoff = (today + datetime.timedelta(days=days)).isoformat()
    rows = db.execute("""
        SELECT sb.id, sb.product_id, sb.quantity_added, sb.remaining_quantity,
               sb.expiry_date, sb.invoice_number, sb.notes, sb.is_alert_dismissed, sb.created_at,
               p.name as product_name, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM stock_batches sb
        JOIN products p ON sb.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
          AND sb.remaining_quantity > 0
          AND sb.expiry_date <= ?
        GROUP BY sb.id, p.id, c.id, p.name, c.name
        ORDER BY sb.expiry_date ASC, sb.id ASC
    """, (cutoff,)).fetchall()

    results = []
    for r in rows:
        if only_undismissed and r['is_alert_dismissed'] == 1:
            continue
        total_stock = r['main_stock'] + r['branch_stock']
        if total_stock <= 0:
            continue
        try:
            exp_date = datetime.date.fromisoformat(r['expiry_date'])
            days_left = (exp_date - today).days
        except ValueError:
            days_left = 0
        results.append({
            'id': r['id'],
            'product_id': r['product_id'],
            'product_name': r['product_name'],
            'category_name': r['category_name'],
            'expiry_date': r['expiry_date'],
            'days_left': days_left,
            'is_expired': days_left < 0,
            'remaining_quantity': min(r['remaining_quantity'], total_stock),
            'main_stock': r['main_stock'],
            'branch_stock': r['branch_stock'],
            'total_stock': total_stock,
            'invoice_number': r['invoice_number'] or f"PO-{r['id']:04d}",
            'is_alert_dismissed': r['is_alert_dismissed'],
            'notes': r['notes'] or ''
        })
    return results


def consume_product_batches(db, product_id, qty_sold):
    """Deducts sold units from active stock_batches using FEFO (earliest expiry first)."""
    if qty_sold <= 0:
        return
    batches = db.execute("""
        SELECT id, remaining_quantity
        FROM stock_batches
        WHERE product_id = ? AND remaining_quantity > 0
        ORDER BY expiry_date ASC, id ASC
    """, (product_id,)).fetchall()

    remaining_to_deduct = qty_sold
    for b in batches:
        if remaining_to_deduct <= 0:
            break
        take = min(b['remaining_quantity'], remaining_to_deduct)
        db.execute(
            "UPDATE stock_batches SET remaining_quantity = remaining_quantity - ? WHERE id = ?",
            (take, b['id'])
        )
        remaining_to_deduct -= take


def sync_batches_with_total_stock(db, product_id):
    """Caps active batch remaining_quantity to the product's actual total stock across Main + Branch."""
    row = db.execute(
        "SELECT COALESCE(SUM(quantity), 0) as total_qty FROM stock_levels WHERE product_id = ? AND location IN ('main_warehouse', 'branch_warehouse')",
        (product_id,)
    ).fetchone()
    total_qty = row['total_qty'] if row else 0

    batches = db.execute("""
        SELECT id, remaining_quantity
        FROM stock_batches
        WHERE product_id = ? AND remaining_quantity > 0
        ORDER BY expiry_date ASC, id ASC
    """, (product_id,)).fetchall()
    batch_sum = sum(b['remaining_quantity'] for b in batches)
    if batch_sum > total_qty:
        excess = batch_sum - total_qty
        for b in batches:
            if excess <= 0:
                break
            reduce_by = min(b['remaining_quantity'], excess)
            db.execute(
                "UPDATE stock_batches SET remaining_quantity = remaining_quantity - ? WHERE id = ?",
                (reduce_by, b['id'])
            )
            excess -= reduce_by


def get_opening_stock_for_date(db, product_id, date_str):
    """Gets automatic opening stock for date_str from previous day's closing stock or branch stock."""
    prev_row = db.execute("""
        SELECT closing_stock FROM daily_inventory
        WHERE product_id = ? AND date < ?
        ORDER BY date DESC LIMIT 1
    """, (product_id, date_str)).fetchone()

    if prev_row:
        return prev_row['closing_stock']

    stock_row = db.execute(
        "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
        (product_id,)
    ).fetchone()
    return stock_row['quantity'] if stock_row else 0


def record_branch_receipt_in_daily_inventory(db, product_id, qty_received, user_id):
    """Auto-adds confirmed received units into today's daily_inventory record."""
    today_str = datetime.date.today().isoformat()
    existing = db.execute(
        "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
        (today_str, product_id)
    ).fetchone()

    if existing:
        new_day_rcv = existing['day_received'] + qty_received
        new_closing = existing['opening_stock'] + new_day_rcv - existing['sold'] + existing['night_received']
        db.execute("""
            UPDATE daily_inventory
            SET day_received = ?, closing_stock = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (new_day_rcv, new_closing, existing['id']))
    else:
        # Since branch_warehouse stock was ALREADY incremented before or right after, compute opening carefully
        # Opening is previous day's closing (or current branch stock minus newly received qty if first day)
        prev_row = db.execute("""
            SELECT closing_stock FROM daily_inventory
            WHERE product_id = ? AND date < ?
            ORDER BY date DESC LIMIT 1
        """, (product_id, today_str)).fetchone()
        if prev_row:
            opening = prev_row['closing_stock']
        else:
            b_row = db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
                (product_id,)
            ).fetchone()
            curr_b = b_row['quantity'] if b_row else 0
            opening = max(0, curr_b - qty_received)

        closing = opening + qty_received
        db.execute("""
            INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by)
            VALUES (?, ?, ?, ?, 0, 0, ?, 'Auto-logged on receipt', ?)
        """, (today_str, product_id, opening, qty_received, closing, user_id))


# --- Context Processor & Before Request ---
@app.before_request
def load_global_state():
    if request.endpoint in (None, 'static', 'login', 'logout'):
        return

    if 'user_id' in session:
        db = get_db()
        user_exists = db.execute(
            "SELECT id, is_active, role FROM users WHERE id = ?",
            (session['user_id'],)
        ).fetchone()

        if not user_exists:
            if database.IS_VERCEL and not database.USE_POSTGRES and session.get('user_email'):
                db.execute(
                    """INSERT OR IGNORE INTO users (id, name, email, password_hash, role, is_active)
                       VALUES (?, ?, ?, '', ?, 1)""",
                    (
                        session['user_id'],
                        session.get('user_name', 'Staff'),
                        session.get('user_email'),
                        session.get('user_role', 'user'),
                    )
                )
                db.commit()
                user_exists = db.execute(
                    "SELECT id, is_active, role FROM users WHERE id = ?",
                    (session['user_id'],)
                ).fetchone()
            else:
                session.clear()
                if request.path.startswith('/api/') or is_ajax():
                    return jsonify({'ok': False, 'error': 'Session expired. Please sign in again.'}), 401
                return redirect(url_for('login'))

        if not user_exists or user_exists['is_active'] != 1:
            session.clear()
            if request.path.startswith('/api/') or is_ajax():
                return jsonify({'ok': False, 'error': 'Account inactive. Please sign in again.'}), 401
            return redirect(url_for('login'))

        session['user_role'] = user_exists['role']

        if user_exists['role'] == 'admin':
            row = db.execute(
                "SELECT COUNT(*) FROM notifications WHERE to_role = 'admin' AND is_read = 0"
            ).fetchone()
            notif_count = row[0] if row else 0
            expiring = get_expiring_batches(db, days=14, only_undismissed=True)
            session['unread_count'] = notif_count + len(expiring)
        elif user_exists['role'] == 'user':
            row = db.execute(
                "SELECT COUNT(*) FROM stock_transfers WHERE to_location = 'branch_warehouse' AND status = 'pending'"
            ).fetchone()
            session['pending_receive_count'] = row[0] if row else 0


@app.context_processor
def inject_globals():
    return {
        'now': datetime.datetime.now,
        'today_date': datetime.date.today().isoformat(),
        'is_ephemeral_vercel': database.IS_VERCEL and not database.USE_POSTGRES
    }


# --- Auth Decorators ---
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if is_ajax() or request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("Please sign in to access this page.", "warning")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if is_ajax():
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("Please sign in with administrator credentials.", "warning")
            return redirect(url_for('login'))
        if session.get('user_role') != 'admin':
            if is_ajax():
                return jsonify({'ok': False, 'error': 'Unauthorized'}), 403
            flash("Unauthorized: Access to Admin Area is restricted.", "danger")
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated_function


def dispatcher_or_admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if is_ajax():
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("Please sign in to access this page.", "warning")
            return redirect(url_for('login'))
        if session.get('user_role') not in ('admin', 'dispatcher'):
            if is_ajax():
                return jsonify({'ok': False, 'error': 'Unauthorized'}), 403
            flash("Unauthorized: Main Warehouse dispatch access only.", "danger")
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated_function


# ==========================================
# AUTHENTICATION ROUTES
# ==========================================

@app.route('/')
def index():
    return redirect(url_for('dashboard') if 'user_id' in session else url_for('login'))


@app.route('/dashboard')
@login_required
def dashboard():
    role = session.get('user_role')
    if role == 'admin':
        return redirect(url_for('admin_dashboard'))
    if role == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))
    return redirect(url_for('user_dashboard'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE LOWER(email) = ?", (email,)
        ).fetchone()

        if user and check_password_hash(user['password_hash'], password):
            if user['is_active'] != 1:
                flash("Your account has been deactivated. Please contact the administrator.", "danger")
                return render_template('login.html')

            session.clear()
            session['user_id'] = user['id']
            session['user_name'] = user['name']
            session['user_email'] = user['email']
            session['user_role'] = user['role']

            db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, ?, ?)",
                (user['id'], 'LOGIN', f"User {user['name']} ({user['role']}) logged in")
            )
            if user['role'] != 'admin':
                role_label = 'Warehouse Manager' if user['role'] == 'dispatcher' else 'Branch Staff'
                create_admin_alert(
                    db, user['id'],
                    f"{role_label} {user['name']} signed in.",
                    notif_type='activity'
                )
            db.commit()

            flash(f"Welcome back, {user['name']}!", "success")
            return redirect(url_for('dashboard'))

        flash("Invalid email or password. Only authorized personnel can sign in.", "danger")

    return render_template('login.html')


@app.route('/logout')
def logout():
    user_id = session.get('user_id')
    user_name = session.get('user_name')
    user_role = session.get('user_role')
    if user_id:
        db = get_db()
        db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, ?, ?)",
            (user_id, 'LOGOUT', f"User {user_name} logged out")
        )
        if user_role != 'admin':
            create_admin_alert(db, user_id, f"{user_name} signed out.", notif_type='activity')
        db.commit()

    session.clear()
    flash("You have been signed out safely.", "info")
    return redirect(url_for('login'))


# ==========================================
# ADMIN ROUTES (Secret & Protected)
# ==========================================

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    db = get_db()

    all_products = db.execute("""
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold,
               p.purchase_price, p.sell_price,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]
    total_products = len(all_products)
    total_units = sum(p['main_stock'] + p['branch_stock'] for p in all_products)

    pending_row = db.execute(
        "SELECT COUNT(*) FROM stock_transfers WHERE status = 'pending'"
    ).fetchone()
    pending_transfers_count = pending_row[0] if pending_row else 0

    expiring_batches = get_expiring_batches(db, days=14, only_undismissed=False)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    category_stats = []
    for cat in categories:
        cat_prods = [p for p in all_products if p['category_id'] == cat['id']]
        m = sum(p['main_stock'] for p in cat_prods)
        b = sum(p['branch_stock'] for p in cat_prods)
        category_stats.append({
            'id': cat['id'],
            'name': cat['name'],
            'product_count': len(cat_prods),
            'main_stock': m,
            'branch_stock': b,
            'total_stock': m + b
        })

    recent_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name,
               u1.name as creator_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u1 ON st.created_by = u1.id
        ORDER BY st.created_at DESC
        LIMIT 6
    """).fetchall()

    return render_template(
        'admin/dashboard.html',
        total_products=total_products,
        total_units=total_units,
        low_stock_items=low_stock_items,
        expiring_batches=expiring_batches,
        pending_transfers_count=pending_transfers_count,
        category_stats=category_stats,
        recent_transfers=recent_transfers
    )


# --- User Management (Admin Only - No Hard Deletion) ---
@app.route('/admin/users')
@admin_required
def admin_users():
    db = get_db()
    users = db.execute(
        "SELECT id, name, email, role, is_active, created_at FROM users ORDER BY role, name"
    ).fetchall()
    return render_template('admin/users.html', users=users)


@app.route('/admin/users/add', methods=['POST'])
@admin_required
def admin_user_add():
    name = request.form.get('name', '').strip()
    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')
    role = request.form.get('role', 'user')
    if role not in ('admin', 'dispatcher', 'user'):
        role = 'user'

    if not name or not email or not password:
        flash("Name, email, and password are required.", "danger")
        return redirect(url_for('admin_users'))

    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
    if existing:
        flash("A user with this email already exists.", "danger")
        return redirect(url_for('admin_users'))

    pwd_hash = generate_password_hash(password, method='pbkdf2:sha256')
    db.execute(
        "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, 1)",
        (name, email, pwd_hash, role)
    )
    db.execute(
        "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'CREATE_USER', ?)",
        (session['user_id'], f"Created account {name} ({email}) as {role}")
    )
    db.commit()
    flash(f"User account for '{name}' created successfully.", "success")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/toggle/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_toggle(user_id):
    if user_id == session.get('user_id'):
        flash("You cannot deactivate your own admin session.", "warning")
        return redirect(url_for('admin_users'))

    db = get_db()
    user = db.execute("SELECT is_active, name FROM users WHERE id = ?", (user_id,)).fetchone()
    if user:
        new_status = 0 if user['is_active'] == 1 else 1
        db.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
        db.commit()
        state_str = "activated" if new_status == 1 else "deactivated"
        flash(f"User '{user['name']}' has been {state_str}.", "info")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/edit/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_edit(user_id):
    new_password = request.form.get('new_password', '')
    new_role = request.form.get('role', '').strip()
    db = get_db()
    if new_password:
        pwd_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pwd_hash, user_id))
    if new_role in ('admin', 'dispatcher', 'user') and user_id != session.get('user_id'):
        db.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
    db.commit()
    flash("User account updated.", "success")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/delete/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_delete(user_id):
    """Soft-deactivates user so historical records & foreign keys are never deleted."""
    if user_id == session.get('user_id'):
        flash("You cannot deactivate your own admin session.", "warning")
        return redirect(url_for('admin_users'))

    db = get_db()
    db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
    db.commit()
    flash("User account deactivated (audit history preserved).", "info")
    return redirect(url_for('admin_users'))


# --- Product & Main Warehouse Stock Management ---
@app.route('/admin/products')
@admin_required
def admin_products():
    db = get_db()
    category_id = request.args.get('category', type=int)
    low_stock_only = request.args.get('low_stock', type=int)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    query = """
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold, p.is_active,
               p.purchase_price, p.sell_price,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               MIN(CASE WHEN sb.remaining_quantity > 0 THEN sb.expiry_date END) as next_expiry
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        LEFT JOIN stock_batches sb ON p.id = sb.product_id
        WHERE p.is_active = 1
    """
    params = []
    if category_id:
        query += " AND p.category_id = ?"
        params.append(category_id)

    query += " GROUP BY p.id, c.id, c.name, c.display_order ORDER BY c.display_order, p.name"
    products = db.execute(query, params).fetchall()

    if low_stock_only:
        products = [p for p in products if p['branch_stock'] <= p['low_stock_threshold']]

    total_count = db.execute("SELECT COUNT(*) FROM products WHERE is_active = 1").fetchone()[0]
    expiring_cutoff = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()

    recent_batches = db.execute("""
        SELECT sb.*, p.name as product_name, c.name as category_name
        FROM stock_batches sb
        JOIN products p ON sb.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        ORDER BY sb.created_at DESC, sb.id DESC
        LIMIT 15
    """).fetchall()

    return render_template(
        'admin/products.html',
        products=products,
        categories=categories,
        selected_category=category_id,
        low_stock_only=bool(low_stock_only),
        total_count=total_count,
        expiring_cutoff=expiring_cutoff,
        recent_batches=recent_batches
    )


@app.route('/admin/products/add', methods=['POST'])
@admin_required
def admin_product_add():
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int) or 20
    purchase_price = request.form.get('purchase_price', 0, type=float) or 0.0
    sell_price = request.form.get('sell_price', 0, type=float) or 0.0
    initial_main_stock = request.form.get('initial_main_stock', 0, type=int) or 0
    expiry_date = request.form.get('expiry_date', '').strip()

    if not name or not category_id:
        flash("Product name and category are required.", "danger")
        return redirect(url_for('admin_products'))

    if purchase_price < 0 or sell_price < 0:
        flash("Prices cannot be negative.", "danger")
        return redirect(url_for('admin_products'))

    if initial_main_stock > 0:
        if not expiry_date:
            flash("Expiry date is required whenever initial stock quantity is greater than 0.", "danger")
            return redirect(url_for('admin_products'))
        try:
            datetime.date.fromisoformat(expiry_date)
        except ValueError:
            flash("Invalid expiry date format.", "danger")
            return redirect(url_for('admin_products'))

    db = get_db()
    existing = db.execute(
        "SELECT id FROM products WHERE name = ? AND category_id = ?",
        (name, category_id)
    ).fetchone()
    if existing:
        flash(f"Product '{name}' already exists in this category.", "warning")
        return redirect(url_for('admin_products'))

    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO products (name, category_id, low_stock_threshold, purchase_price, sell_price, is_active)
           VALUES (?, ?, ?, ?, ?, 1)""",
        (name, category_id, threshold, purchase_price, sell_price)
    )
    product_id = cursor.lastrowid

    for loc in ['main_warehouse', 'branch_warehouse', 'floor']:
        qty = initial_main_stock if loc == 'main_warehouse' else 0
        cursor.execute(
            "INSERT INTO stock_levels (product_id, location, quantity) VALUES (?, ?, ?)",
            (product_id, loc, qty)
        )

    if initial_main_stock > 0:
        b_cursor = db.cursor()
        b_cursor.execute(
            """INSERT INTO stock_batches
               (product_id, quantity_added, remaining_quantity, expiry_date, purchase_price, sell_price, notes, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (product_id, initial_main_stock, initial_main_stock, expiry_date, purchase_price, sell_price,
             'Initial Main Warehouse stock', session['user_id'])
        )
        batch_id = b_cursor.lastrowid
        inv_num = generate_invoice_number('PO', batch_id)
        db.execute("UPDATE stock_batches SET invoice_number = ? WHERE id = ?", (inv_num, batch_id))

    db.execute(
        "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'ADD_PRODUCT', ?)",
        (session['user_id'], f"Added product {name} (Purchase: {purchase_price}, Sell: {sell_price})")
    )
    db.commit()
    flash(f"Product '{name}' added successfully.", "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/add-stock', methods=['POST'])
@admin_required
def admin_product_add_stock():
    """Adds stock units to Main Warehouse with mandatory expiry date, pricing, and purchase invoice."""
    product_id = request.form.get('product_id', type=int)
    quantity = request.form.get('quantity', type=int)
    expiry_date = request.form.get('expiry_date', '').strip()
    purchase_price = request.form.get('purchase_price', type=float)
    sell_price = request.form.get('sell_price', type=float)
    notes = request.form.get('notes', '').strip()

    if not product_id or not quantity or quantity <= 0:
        msg = "Please select a product and enter a valid positive quantity."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_products'))

    if not expiry_date:
        msg = "Expiry date is mandatory when adding stock to Main Warehouse."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_products'))

    try:
        datetime.date.fromisoformat(expiry_date)
    except ValueError:
        msg = "Invalid expiry date format."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_products'))

    db = get_db()
    prod = db.execute(
        "SELECT id, name, purchase_price, sell_price FROM products WHERE id = ? AND is_active = 1",
        (product_id,)
    ).fetchone()
    if not prod:
        msg = "Product not found."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 404
        flash(msg, "danger")
        return redirect(url_for('admin_products'))

    unit_purchase = purchase_price if (purchase_price is not None and purchase_price >= 0) else float(prod['purchase_price'] or 0)
    unit_sell = sell_price if (sell_price is not None and sell_price >= 0) else float(prod['sell_price'] or 0)

    # Keep catalog prices updated when supplied
    db.execute(
        "UPDATE products SET purchase_price = ?, sell_price = ? WHERE id = ?",
        (unit_purchase, unit_sell, product_id)
    )

    db.execute("""
        INSERT INTO stock_levels (product_id, location, quantity, updated_at)
        VALUES (?, 'main_warehouse', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(product_id, location) DO UPDATE SET
            quantity = stock_levels.quantity + excluded.quantity,
            updated_at = CURRENT_TIMESTAMP
    """, (product_id, quantity))

    b_cursor = db.cursor()
    b_cursor.execute("""
        INSERT INTO stock_batches
        (product_id, quantity_added, remaining_quantity, expiry_date, purchase_price, sell_price, notes, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (product_id, quantity, quantity, expiry_date, unit_purchase, unit_sell, notes or 'Main Warehouse stock-in', session['user_id']))
    batch_id = b_cursor.lastrowid
    inv_num = generate_invoice_number('PO', batch_id)
    db.execute("UPDATE stock_batches SET invoice_number = ? WHERE id = ?", (inv_num, batch_id))

    db.execute("""
        INSERT INTO activity_log (user_id, action, details)
        VALUES (?, 'STOCK_IN', ?)
    """, (session['user_id'], f"Added {quantity} units of {prod['name']} to Main Warehouse (Exp: {expiry_date}, {inv_num})"))

    db.commit()
    msg = f"Added {quantity} units of {prod['name']} to Main Warehouse ({inv_num}, Exp: {expiry_date})."
    if is_ajax():
        new_row = db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
            (product_id,)
        ).fetchone()
        return jsonify({
            'ok': True,
            'message': msg,
            'batch_id': batch_id,
            'invoice_number': inv_num,
            'main_stock': new_row['quantity'] if new_row else quantity
        })
    flash(msg, "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/edit/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_edit(product_id):
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int) or 20
    purchase_price = request.form.get('purchase_price', 0, type=float) or 0.0
    sell_price = request.form.get('sell_price', 0, type=float) or 0.0

    if not name or not category_id:
        flash("Product name and category are required.", "danger")
        return redirect(url_for('admin_products'))

    db = get_db()
    db.execute(
        """UPDATE products
           SET name = ?, category_id = ?, low_stock_threshold = ?, purchase_price = ?, sell_price = ?
           WHERE id = ?""",
        (name, category_id, threshold, purchase_price, sell_price, product_id)
    )
    db.commit()
    flash(f"Product '{name}' updated.", "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/delete/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_delete(product_id):
    db = get_db()
    db.execute("UPDATE products SET is_active = 0 WHERE id = ?", (product_id,))
    db.commit()
    flash("Product archived from active catalog (history preserved).", "info")
    return redirect(url_for('admin_products'))


# --- Shared Dispatch Logic (Main Warehouse -> Branch Warehouse ONLY) ---
def _execute_main_to_branch_dispatch(db, product_id, quantity, notes):
    """Validates and executes a Main Warehouse -> Branch Warehouse transfer with invoice & alerts."""
    src_row = db.execute(
        "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
        (product_id,)
    ).fetchone()
    avail_stock = src_row['quantity'] if src_row else 0
    if avail_stock < quantity:
        return False, f"Insufficient stock! Available at Main Warehouse: {avail_stock} units. You requested {quantity}.", None

    prod = db.execute(
        "SELECT id, name, purchase_price, sell_price FROM products WHERE id = ? AND is_active = 1",
        (product_id,)
    ).fetchone()
    if not prod:
        return False, "Product not found.", None

    db.execute(
        "UPDATE stock_levels SET quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP WHERE product_id = ? AND location = 'main_warehouse'",
        (quantity, product_id)
    )

    cursor = db.cursor()
    cursor.execute(
        """INSERT INTO stock_transfers
           (product_id, from_location, to_location, quantity, status, unit_purchase_price, unit_sell_price, notes, created_by)
           VALUES (?, 'main_warehouse', 'branch_warehouse', ?, 'pending', ?, ?, ?, ?)""",
        (product_id, quantity, float(prod['purchase_price'] or 0), float(prod['sell_price'] or 0), notes, session['user_id'])
    )
    transfer_id = cursor.lastrowid
    inv_num = generate_invoice_number('TR', transfer_id)
    db.execute("UPDATE stock_transfers SET invoice_number = ? WHERE id = ?", (inv_num, transfer_id))

    prod_name = prod['name']
    # Notify Staff of incoming shipment
    db.execute(
        """INSERT INTO notifications (transfer_id, from_user, to_role, message, notif_type, product_id)
           VALUES (?, ?, 'user', ?, 'dispatch', ?)""",
        (transfer_id, session['user_id'],
         f"Main Warehouse dispatched {quantity} units of {prod_name} ({inv_num}). Please confirm receipt.",
         product_id)
    )

    # Notify Admin if a Warehouse Manager (dispatcher) performed this dispatch
    if session.get('user_role') == 'dispatcher':
        create_admin_alert(
            db, session['user_id'],
            f"Warehouse Manager {session.get('user_name')} dispatched {quantity} units of {prod_name} to Branch ({inv_num}).",
            notif_type='dispatch', transfer_id=transfer_id, product_id=product_id
        )

    db.execute(
        "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'DISPATCH', ?)",
        (session['user_id'], f"Dispatched {quantity} units of {prod_name} Main -> Branch ({inv_num})")
    )
    db.commit()

    return True, f"Dispatched {quantity} units of {prod_name} to Branch Warehouse ({inv_num}).", {
        'transfer_id': transfer_id,
        'invoice_number': inv_num,
        'product_name': prod_name,
        'quantity': quantity,
        'remaining_main': avail_stock - quantity
    }


@app.route('/admin/transfer', methods=['GET', 'POST'])
@admin_required
def admin_transfer():
    db = get_db()

    if request.method == 'POST':
        product_id = request.form.get('product_id', type=int)
        quantity = request.form.get('quantity', type=int)
        notes = request.form.get('notes', '').strip()

        if not product_id or not quantity or quantity <= 0:
            msg = "Please select a product and enter a valid positive quantity."
            if is_ajax():
                return jsonify({'ok': False, 'error': msg}), 400
            flash(msg, "danger")
            return redirect(url_for('admin_transfer'))

        ok, msg, info = _execute_main_to_branch_dispatch(db, product_id, quantity, notes)
        if is_ajax():
            return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'data': info}), (200 if ok else 400)
        flash(msg, "success" if ok else "danger")
        return redirect(url_for('admin_transfer'))

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, c.name as category_name,
               p.purchase_price, p.sell_price,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name,
               u1.name as creator_name, u2.name as receiver_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u1 ON st.created_by = u1.id
        LEFT JOIN users u2 ON st.received_by = u2.id
        ORDER BY st.created_at DESC
        LIMIT 50
    """).fetchall()

    return render_template(
        'admin/transfer.html',
        categories=categories,
        products=products,
        transfers=transfers
    )


# --- Admin Daily Inventory ---
@app.route('/admin/inventory')
@admin_required
def admin_inventory():
    date_str = request.args.get('date', datetime.date.today().isoformat())
    return render_inventory_view('admin/inventory.html', date_str)


@app.route('/admin/inventory/save', methods=['POST'])
@admin_required
def admin_inventory_save():
    date_str = request.form.get('date')
    json_data = request.form.get('inventory_json')
    return save_inventory_data(date_str, json_data, redirect_url='admin_inventory')


def render_inventory_view(template_name, date_str):
    db = get_db()
    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    products = db.execute("""
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold, c.name as category_name
        FROM products p
        JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1
        ORDER BY c.display_order, p.name
    """).fetchall()

    inventory_data = []
    for p in products:
        row = db.execute(
            "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
            (date_str, p['id'])
        ).fetchone()

        if row:
            inventory_data.append({
                'product_id': p['id'],
                'product_name': p['name'],
                'category_id': p['category_id'],
                'category_name': p['category_name'],
                'low_stock_threshold': p['low_stock_threshold'],
                'opening_stock': row['opening_stock'],
                'day_received': row['day_received'],
                'sold': row['sold'],
                'night_received': row['night_received'],
                'closing_stock': row['closing_stock'],
                'notes': row['notes'] or ''
            })
        else:
            opening_stock = get_opening_stock_for_date(db, p['id'], date_str)
            inventory_data.append({
                'product_id': p['id'],
                'product_name': p['name'],
                'category_id': p['category_id'],
                'category_name': p['category_name'],
                'low_stock_threshold': p['low_stock_threshold'],
                'opening_stock': opening_stock,
                'day_received': 0,
                'sold': 0,
                'night_received': 0,
                'closing_stock': opening_stock,
                'notes': ''
            })

    return render_template(
        template_name,
        categories=categories,
        products=products,
        inventory_data=inventory_data,
        selected_date=date_str
    )


def save_inventory_data(date_str, json_data, redirect_url):
    if not date_str or not json_data:
        if is_ajax():
            return jsonify({'ok': False, 'error': 'Invalid inventory payload.'}), 400
        flash("Invalid inventory payload.", "danger")
        return redirect(url_for(redirect_url, date=date_str))

    try:
        items = json.loads(json_data)
    except Exception as e:
        if is_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        flash(f"Error parsing inventory data: {str(e)}", "danger")
        return redirect(url_for(redirect_url, date=date_str))

    db = get_db()
    total_sold_delta = 0
    for item in items:
        prod_id = int(item['product_id'])
        opening = int(item.get('opening_stock', 0))
        day_rcv = int(item.get('day_received', 0))
        sold = int(item.get('sold', 0))
        night_rcv = int(item.get('night_received', 0))
        notes = item.get('notes', '')

        closing = opening + day_rcv - sold + night_rcv

        existing_inv = db.execute(
            "SELECT sold FROM daily_inventory WHERE date = ? AND product_id = ?",
            (date_str, prod_id)
        ).fetchone()
        prev_sold = existing_inv['sold'] if existing_inv else 0
        delta_sold = max(0, sold - prev_sold)
        total_sold_delta += delta_sold

        db.execute("""
            INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(date, product_id) DO UPDATE SET
                opening_stock = excluded.opening_stock,
                day_received = excluded.day_received,
                sold = excluded.sold,
                night_received = excluded.night_received,
                closing_stock = excluded.closing_stock,
                notes = excluded.notes,
                updated_at = CURRENT_TIMESTAMP
        """, (date_str, prod_id, opening, day_rcv, sold, night_rcv, closing, notes, session.get('user_id', 1)))

        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (prod_id, closing))

        if delta_sold > 0:
            consume_product_batches(db, prod_id, delta_sold)

    if session.get('user_role') != 'admin':
        create_admin_alert(
            db, session['user_id'],
            f"Staff {session.get('user_name')} updated daily inventory for {date_str}.",
            notif_type='sales'
        )

    db.commit()
    msg = f"Inventory for {date_str} saved permanently to history."
    if is_ajax():
        return jsonify({'ok': True, 'message': msg})
    flash(msg, "success")
    return redirect(url_for(redirect_url, date=date_str))


# --- Stock Corrections (Admin Only) ---
@app.route('/admin/corrections', methods=['GET', 'POST'])
@admin_required
def admin_corrections():
    db = get_db()

    if request.method == 'POST':
        product_id = request.form.get('product_id', type=int)
        location = request.form.get('location')
        new_quantity = request.form.get('new_quantity', type=int)
        reason = request.form.get('reason', '').strip()

        if location not in ('main_warehouse', 'branch_warehouse'):
            location = 'branch_warehouse'

        if not product_id or new_quantity is None or new_quantity < 0 or not reason:
            flash("All fields including a valid quantity and detailed reason are required.", "danger")
            return redirect(url_for('admin_corrections'))

        row = db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = ?",
            (product_id, location)
        ).fetchone()
        old_quantity = row['quantity'] if row else 0

        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, location, new_quantity))

        db.execute("""
            INSERT INTO stock_corrections (product_id, location, old_quantity, new_quantity, reason, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (product_id, location, old_quantity, new_quantity, reason, session['user_id']))

        prod = db.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()
        prod_name = prod['name'] if prod else f"ID {product_id}"
        db.execute("""
            INSERT INTO activity_log (user_id, action, details)
            VALUES (?, 'CORRECTION', ?)
        """, (session['user_id'], f"Corrected {prod_name} at {location} from {old_quantity} to {new_quantity}. Reason: {reason}"))

        sync_batches_with_total_stock(db, product_id)
        db.commit()
        flash(f"Correction applied for {prod_name}: adjusted from {old_quantity} to {new_quantity}.", "success")
        return redirect(url_for('admin_corrections'))

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    corrections = db.execute("""
        SELECT sc.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_corrections sc
        JOIN products p ON sc.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON sc.created_by = u.id
        ORDER BY sc.created_at DESC
        LIMIT 50
    """).fetchall()

    return render_template(
        'admin/corrections.html',
        categories=categories,
        products=products,
        corrections=corrections
    )


# --- History Query Helper ---
def _query_history_data(db, from_date='', to_date='', category_id=None):
    inv_query = """
        SELECT di.*, p.name as product_name, p.sell_price, p.purchase_price,
               c.name as category_name, u.name as creator_name
        FROM daily_inventory di
        JOIN products p ON di.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON di.created_by = u.id
        WHERE 1=1
    """
    inv_params = []
    if from_date:
        inv_query += " AND di.date >= ?"
        inv_params.append(from_date)
    if to_date:
        inv_query += " AND di.date <= ?"
        inv_params.append(to_date)
    if category_id:
        inv_query += " AND p.category_id = ?"
        inv_params.append(category_id)
    inv_query += " ORDER BY di.date DESC, c.display_order, p.name LIMIT 300"
    inventory_records = db.execute(inv_query, inv_params).fetchall()

    trans_query = """
        SELECT st.*, p.name as product_name, c.name as category_name,
               u1.name as creator_name, u2.name as receiver_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u1 ON st.created_by = u1.id
        LEFT JOIN users u2 ON st.received_by = u2.id
        WHERE 1=1
    """
    trans_params = []
    if from_date:
        trans_query += " AND DATE(st.created_at) >= ?"
        trans_params.append(from_date)
    if to_date:
        trans_query += " AND DATE(st.created_at) <= ?"
        trans_params.append(to_date)
    if category_id:
        trans_query += " AND p.category_id = ?"
        trans_params.append(category_id)
    trans_query += " ORDER BY st.created_at DESC LIMIT 300"
    transfer_records = db.execute(trans_query, trans_params).fetchall()

    corr_query = """
        SELECT sc.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_corrections sc
        JOIN products p ON sc.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON sc.created_by = u.id
        WHERE 1=1
    """
    corr_params = []
    if from_date:
        corr_query += " AND DATE(sc.created_at) >= ?"
        corr_params.append(from_date)
    if to_date:
        corr_query += " AND DATE(sc.created_at) <= ?"
        corr_params.append(to_date)
    if category_id:
        corr_query += " AND p.category_id = ?"
        corr_params.append(category_id)
    corr_query += " ORDER BY sc.created_at DESC LIMIT 300"
    correction_records = db.execute(corr_query, corr_params).fetchall()

    batch_query = """
        SELECT sb.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_batches sb
        JOIN products p ON sb.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON sb.created_by = u.id
        WHERE 1=1
    """
    batch_params = []
    if from_date:
        batch_query += " AND DATE(sb.created_at) >= ?"
        batch_params.append(from_date)
    if to_date:
        batch_query += " AND DATE(sb.created_at) <= ?"
        batch_params.append(to_date)
    if category_id:
        batch_query += " AND p.category_id = ?"
        batch_params.append(category_id)
    batch_query += " ORDER BY sb.created_at DESC, sb.id DESC LIMIT 300"
    batch_records = db.execute(batch_query, batch_params).fetchall()

    short_query = """
        SELECT p.id, p.name, p.low_stock_threshold, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
    """
    short_params = []
    if category_id:
        short_query += " AND p.category_id = ?"
        short_params.append(category_id)
    short_query += " GROUP BY p.id, c.id, c.name, c.display_order ORDER BY c.display_order, p.name"
    all_prods = db.execute(short_query, short_params).fetchall()
    short_items = [p for p in all_prods if p['branch_stock'] <= p['low_stock_threshold']]

    return inventory_records, transfer_records, correction_records, batch_records, short_items


# --- System History + PDF + Email + CSV Export (Admin Only) ---
@app.route('/admin/history')
@admin_required
def admin_history():
    db = get_db()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    inventory_records, transfer_records, correction_records, batch_records, short_items = _query_history_data(
        db, from_date, to_date, category_id
    )
    smtp_cfg = get_smtp_config(db)

    return render_template(
        'admin/history.html',
        categories=categories,
        inventory_records=inventory_records,
        transfer_records=transfer_records,
        correction_records=correction_records,
        batch_records=batch_records,
        short_items=short_items,
        from_date=from_date,
        to_date=to_date,
        selected_category=category_id,
        smtp_cfg=smtp_cfg
    )


@app.route('/admin/history/pdf')
@admin_required
def admin_history_pdf():
    db = get_db()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)
    download = request.args.get('download', type=int)

    cat_label = 'All'
    if category_id:
        crow = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
        if crow:
            cat_label = crow['name']

    inventory_records, transfer_records, correction_records, _, short_items = _query_history_data(
        db, from_date, to_date, category_id
    )
    pdf_bytes = pdf_utils.build_history_pdf(
        from_date, to_date, cat_label, short_items, inventory_records, transfer_records, correction_records
    )

    disp = 'attachment' if download else 'inline'
    filename = f"seoul_station_history_{datetime.date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'{disp}; filename={filename}'}
    )


@app.route('/admin/history/email-pdf', methods=['POST'])
@admin_required
def admin_history_email_pdf():
    to_email = request.form.get('to_email', '').strip()
    subject = request.form.get('subject', '').strip() or f"Seoul Station Inventory & Shortage Report ({datetime.date.today().isoformat()})"
    message_body = request.form.get('message', '').strip() or "Attached is the Seoul Station inventory, shortage, and stock movement PDF report."
    from_date = request.form.get('from_date', '')
    to_date = request.form.get('to_date', '')
    category_id = request.form.get('category', type=int)

    if not to_email or '@' not in to_email:
        msg = "Please enter a valid recipient email address."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_history', from_date=from_date, to_date=to_date, category=category_id))

    db = get_db()
    cat_label = 'All'
    if category_id:
        crow = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
        if crow:
            cat_label = crow['name']

    inventory_records, transfer_records, correction_records, _, short_items = _query_history_data(
        db, from_date, to_date, category_id
    )
    pdf_bytes = pdf_utils.build_history_pdf(
        from_date, to_date, cat_label, short_items, inventory_records, transfer_records, correction_records
    )
    filename = f"seoul_station_report_{datetime.date.today().isoformat()}.pdf"
    smtp_cfg = get_smtp_config(db)

    try:
        pdf_utils.send_pdf_email(to_email, subject, message_body, pdf_bytes, filename, smtp_cfg)
        db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'EMAIL_REPORT', ?)",
            (session['user_id'], f"Emailed history PDF report to {to_email}")
        )
        db.commit()
        msg = f"Report PDF emailed successfully to {to_email}."
        if is_ajax():
            return jsonify({'ok': True, 'message': msg})
        flash(msg, "success")
    except Exception as e:
        err = f"Failed to send email: {str(e)}"
        if is_ajax():
            return jsonify({'ok': False, 'error': err}), 400
        flash(err, "danger")

    return redirect(url_for('admin_history', from_date=from_date, to_date=to_date, category=category_id))


@app.route('/admin/settings/email', methods=['POST'])
@admin_required
def admin_save_email_settings():
    db = get_db()
    fields = ['smtp_host', 'smtp_port', 'smtp_user', 'smtp_pass', 'smtp_from']
    for k in fields:
        val = request.form.get(k, '').strip()
        if k == 'smtp_pass' and not val:
            continue
        db.execute("""
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value
        """, (k, val))
    db.commit()
    if is_ajax():
        return jsonify({'ok': True, 'message': 'Email SMTP settings saved.'})
    flash("Email SMTP settings saved.", "success")
    return redirect(url_for('admin_history'))


@app.route('/admin/export/<dataset>')
@admin_required
def admin_export_csv(dataset):
    """Downloads any dataset as clean CSV (Excel compatible)."""
    db = get_db()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    inventory_records, transfer_records, correction_records, batch_records, short_items = _query_history_data(
        db, from_date, to_date, category_id
    )

    output = io.StringIO()
    writer = csv.writer(output)

    if dataset == 'inventory':
        writer.writerow(['Date', 'Product', 'Category', 'Opening', 'Received', 'Sold', 'Closing', 'Sell Price/pc', 'Sold Value', 'Recorded By', 'Notes'])
        for r in inventory_records:
            recv = r['day_received'] + r['night_received']
            sell_val = float(r['sold']) * float(r['sell_price'] or 0)
            writer.writerow([r['date'], r['product_name'], r['category_name'], r['opening_stock'], recv, r['sold'], r['closing_stock'], r['sell_price'], f"{sell_val:.2f}", r['creator_name'], r['notes'] or ''])
    elif dataset == 'transfers':
        writer.writerow(['Date', 'Invoice #', 'Product', 'Category', 'From', 'To', 'Quantity', 'Purchase/pc', 'Sell/pc', 'Status', 'Created By', 'Received By', 'Notes'])
        for r in transfer_records:
            writer.writerow([r['created_at'], r['invoice_number'] or f"TR-{r['id']}", r['product_name'], r['category_name'], r['from_location'], r['to_location'], r['quantity'], r['unit_purchase_price'], r['unit_sell_price'], r['status'], r['creator_name'], r['receiver_name'] or '', r['notes'] or ''])
    elif dataset == 'batches':
        writer.writerow(['Date', 'Invoice #', 'Product', 'Category', 'Qty Added', 'Remaining Qty', 'Expiry Date', 'Purchase/pc', 'Sell/pc', 'Added By', 'Notes'])
        for r in batch_records:
            writer.writerow([r['created_at'], r['invoice_number'] or f"PO-{r['id']}", r['product_name'], r['category_name'], r['quantity_added'], r['remaining_quantity'], r['expiry_date'], r['purchase_price'], r['sell_price'], r['creator_name'], r['notes'] or ''])
    elif dataset == 'corrections':
        writer.writerow(['Date', 'Product', 'Category', 'Location', 'Old Qty', 'New Qty', 'Diff', 'Reason', 'By'])
        for r in correction_records:
            writer.writerow([r['created_at'], r['product_name'], r['category_name'], r['location'], r['old_quantity'], r['new_quantity'], r['new_quantity'] - r['old_quantity'], r['reason'], r['creator_name']])
    elif dataset == 'products':
        writer.writerow(['ID', 'Product', 'Category', 'Main Warehouse', 'Branch Warehouse', 'Low Limit', 'Purchase Price/pc', 'Sell Price/pc'])
        prods = db.execute("""
            SELECT p.id, p.name, c.name as category_name, p.low_stock_threshold, p.purchase_price, p.sell_price,
                   COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
                   COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
            FROM products p
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN stock_levels sl ON p.id = sl.product_id
            WHERE p.is_active = 1
            GROUP BY p.id, c.id, c.name, c.display_order
            ORDER BY c.display_order, p.name
        """).fetchall()
        for p in prods:
            writer.writerow([p['id'], p['name'], p['category_name'], p['main_stock'], p['branch_stock'], p['low_stock_threshold'], p['purchase_price'], p['sell_price']])
    else:
        # Full combined export
        writer.writerow(['=== SHORTAGE SUMMARY ==='])
        writer.writerow(['Product', 'Category', 'Main Stock', 'Branch Stock', 'Threshold', 'Short By'])
        for s in short_items:
            writer.writerow([s['name'], s['category_name'], s['main_stock'], s['branch_stock'], s['low_stock_threshold'], max(0, s['low_stock_threshold'] - s['branch_stock'])])
        writer.writerow([])
        writer.writerow(['=== DAILY INVENTORY ==='])
        writer.writerow(['Date', 'Product', 'Category', 'Opening', 'Received', 'Sold', 'Closing', 'Recorded By', 'Notes'])
        for r in inventory_records:
            writer.writerow([r['date'], r['product_name'], r['category_name'], r['opening_stock'], r['day_received'] + r['night_received'], r['sold'], r['closing_stock'], r['creator_name'], r['notes'] or ''])
        writer.writerow([])
        writer.writerow(['=== TRANSFERS ==='])
        writer.writerow(['Date', 'Invoice #', 'Product', 'Category', 'Quantity', 'Purchase/pc', 'Sell/pc', 'Status', 'By'])
        for r in transfer_records:
            writer.writerow([r['created_at'], r['invoice_number'] or f"TR-{r['id']}", r['product_name'], r['category_name'], r['quantity'], r['unit_purchase_price'], r['unit_sell_price'], r['status'], r['creator_name']])
        writer.writerow([])
        writer.writerow(['=== CORRECTIONS ==='])
        writer.writerow(['Date', 'Product', 'Location', 'Old', 'New', 'Reason', 'By'])
        for r in correction_records:
            writer.writerow([r['created_at'], r['product_name'], r['location'], r['old_quantity'], r['new_quantity'], r['reason'], r['creator_name']])

    csv_bytes = output.getvalue().encode('utf-8-sig')
    filename = f"seoul_station_{dataset}_{datetime.date.today().isoformat()}.csv"
    return Response(
        csv_bytes,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


# --- Invoices (Transfer & Stock-In Batch) ---
def _get_invoice_payload(db, inv_type, record_id):
    if inv_type == 'transfer':
        t = db.execute("""
            SELECT st.*, p.name as product_name, c.name as category_name,
                   u1.name as creator_name, u2.name as receiver_name
            FROM stock_transfers st
            JOIN products p ON st.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u1 ON st.created_by = u1.id
            LEFT JOIN users u2 ON st.received_by = u2.id
            WHERE st.id = ?
        """, (record_id,)).fetchone()
        if not t:
            return None
        inv_num = t['invoice_number'] or f"TR-{t['id']:04d}"
        qty = int(t['quantity'])
        p_price = float(t['unit_purchase_price'] or 0)
        s_price = float(t['unit_sell_price'] or 0)
        return {
            'title': 'Dispatch Transfer Invoice',
            'invoice_number': inv_num,
            'inv_type': 'transfer',
            'record_id': record_id,
            'meta': [
                ('Date', t['created_at'][:16]),
                ('From', t['from_location'].replace('_', ' ').title()),
                ('To', t['to_location'].replace('_', ' ').title()),
                ('Status', t['status'].replace('_', ' ').title()),
                ('Dispatched By', t['creator_name'] or '-'),
                ('Confirmed By', t['receiver_name'] or 'Pending'),
                ('Notes', t['notes'] or '-'),
            ],
            'items': [{
                'name': t['product_name'],
                'category': t['category_name'],
                'quantity': qty,
                'purchase_price': p_price,
                'sell_price': s_price,
                'line_purchase': qty * p_price,
                'line_sell': qty * s_price,
            }],
            'total_purchase': qty * p_price,
            'total_sell': qty * s_price,
        }

    b = db.execute("""
        SELECT sb.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_batches sb
        JOIN products p ON sb.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON sb.created_by = u.id
        WHERE sb.id = ?
    """, (record_id,)).fetchone()
    if not b:
        return None
    inv_num = b['invoice_number'] or f"PO-{b['id']:04d}"
    qty = int(b['quantity_added'])
    p_price = float(b['purchase_price'] or 0)
    s_price = float(b['sell_price'] or 0)
    return {
        'title': 'Main Warehouse Stock-In Invoice',
        'invoice_number': inv_num,
        'inv_type': 'batch',
        'record_id': record_id,
        'meta': [
            ('Date', b['created_at'][:16]),
            ('Warehouse', 'Main Warehouse'),
            ('Expiry Date', b['expiry_date']),
            ('Added By', b['creator_name'] or '-'),
            ('Notes', b['notes'] or '-'),
        ],
        'items': [{
            'name': b['product_name'],
            'category': b['category_name'],
            'quantity': qty,
            'purchase_price': p_price,
            'sell_price': s_price,
            'line_purchase': qty * p_price,
            'line_sell': qty * s_price,
        }],
        'total_purchase': qty * p_price,
        'total_sell': qty * s_price,
    }


@app.route('/invoice/<inv_type>/<int:record_id>')
@dispatcher_or_admin_required
def view_invoice(inv_type, record_id):
    if inv_type not in ('transfer', 'batch'):
        flash("Invalid invoice type.", "danger")
        return redirect(url_for('dashboard'))
    if inv_type == 'batch' and session.get('user_role') != 'admin':
        flash("Unauthorized.", "danger")
        return redirect(url_for('dashboard'))

    db = get_db()
    payload = _get_invoice_payload(db, inv_type, record_id)
    if not payload:
        flash("Invoice not found.", "danger")
        return redirect(url_for('dashboard'))

    return render_template('invoice.html', inv=payload)


@app.route('/invoice/<inv_type>/<int:record_id>/pdf')
@dispatcher_or_admin_required
def download_invoice_pdf(inv_type, record_id):
    if inv_type not in ('transfer', 'batch'):
        return redirect(url_for('dashboard'))
    if inv_type == 'batch' and session.get('user_role') != 'admin':
        return redirect(url_for('dashboard'))

    db = get_db()
    payload = _get_invoice_payload(db, inv_type, record_id)
    if not payload:
        flash("Invoice not found.", "danger")
        return redirect(url_for('dashboard'))

    pdf_bytes = pdf_utils.build_invoice_pdf(
        payload['title'],
        payload['invoice_number'],
        payload['meta'],
        payload['items'],
        payload['total_purchase'],
        payload['total_sell'],
    )
    disp = 'attachment' if request.args.get('download', type=int) else 'inline'
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f"{disp}; filename={payload['invoice_number']}.pdf"}
    )


@app.route('/admin/invoice/<inv_type>/<int:record_id>/email', methods=['POST'])
@admin_required
def email_invoice_pdf(inv_type, record_id):
    to_email = request.form.get('to_email', '').strip()
    if not to_email or '@' not in to_email:
        msg = "Please enter a valid recipient email."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('view_invoice', inv_type=inv_type, record_id=record_id))

    db = get_db()
    payload = _get_invoice_payload(db, inv_type, record_id)
    if not payload:
        msg = "Invoice not found."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 404
        flash(msg, "danger")
        return redirect(url_for('admin_dashboard'))

    pdf_bytes = pdf_utils.build_invoice_pdf(
        payload['title'], payload['invoice_number'], payload['meta'],
        payload['items'], payload['total_purchase'], payload['total_sell']
    )
    smtp_cfg = get_smtp_config(db)
    try:
        pdf_utils.send_pdf_email(
            to_email,
            f"Seoul Station Invoice {payload['invoice_number']}",
            f"Please find attached {payload['title']} ({payload['invoice_number']}).",
            pdf_bytes,
            f"{payload['invoice_number']}.pdf",
            smtp_cfg
        )
        msg = f"Invoice {payload['invoice_number']} emailed to {to_email}."
        if is_ajax():
            return jsonify({'ok': True, 'message': msg})
        flash(msg, "success")
    except Exception as e:
        msg = f"Failed to email invoice: {str(e)}"
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")

    return redirect(url_for('view_invoice', inv_type=inv_type, record_id=record_id))


# --- Notifications (Admin Only) ---
@app.route('/admin/notifications')
@admin_required
def admin_notifications():
    db = get_db()
    notifications = db.execute("""
        SELECT n.*, u.name as sender_name, u.role as sender_role,
               st.product_id as transfer_product_id, st.quantity,
               COALESCE(p.name, p2.name) as product_name
        FROM notifications n
        LEFT JOIN users u ON n.from_user = u.id
        LEFT JOIN stock_transfers st ON n.transfer_id = st.id
        LEFT JOIN products p ON st.product_id = p.id
        LEFT JOIN products p2 ON n.product_id = p2.id
        WHERE n.to_role = 'admin'
        ORDER BY n.created_at DESC, n.id DESC
        LIMIT 150
    """).fetchall()

    expiring_batches = get_expiring_batches(db, days=14, only_undismissed=False)
    unread_notifs = sum(1 for n in notifications if n['is_read'] == 0)
    undismissed_expiry = sum(1 for b in expiring_batches if b['is_alert_dismissed'] == 0)
    unread_count = unread_notifs + undismissed_expiry

    return render_template(
        'admin/notifications.html',
        notifications=notifications,
        expiring_batches=expiring_batches,
        unread_count=unread_count
    )


@app.route('/admin/notifications/batch/<int:batch_id>/dismiss', methods=['POST'])
@admin_required
def admin_dismiss_expiry_alert(batch_id):
    db = get_db()
    db.execute("UPDATE stock_batches SET is_alert_dismissed = 1 WHERE id = ?", (batch_id,))
    db.commit()
    if is_ajax():
        return jsonify({'ok': True})
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/<int:notif_id>/read', methods=['POST'])
@admin_required
def admin_notification_read(notif_id):
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (notif_id,))
    db.commit()
    if is_ajax():
        return jsonify({'ok': True})
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/read-all', methods=['POST'])
@admin_required
def admin_notifications_read_all():
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE to_role = 'admin'")
    db.execute("UPDATE stock_batches SET is_alert_dismissed = 1 WHERE is_alert_dismissed = 0")
    db.commit()
    if is_ajax():
        return jsonify({'ok': True, 'message': 'All alerts marked as read.'})
    flash("All notifications and expiry alerts marked as read.", "info")
    return redirect(url_for('admin_notifications'))


# ==========================================
# WAREHOUSE MANAGER / DISPATCHER ROUTES
# ==========================================

@app.route('/dispatcher/dashboard')
@dispatcher_or_admin_required
def dispatcher_dashboard():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_dashboard'))

    db = get_db()
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    total_main = sum(p['main_stock'] for p in products)
    total_branch = sum(p['branch_stock'] for p in products)
    low_branch = [p for p in products if p['branch_stock'] <= p['low_stock_threshold']]

    recent_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name, u1.name as creator_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u1 ON st.created_by = u1.id
        ORDER BY st.created_at DESC
        LIMIT 25
    """).fetchall()

    return render_template(
        'dispatcher/dashboard.html',
        products=products,
        categories=categories,
        total_main=total_main,
        total_branch=total_branch,
        low_branch=low_branch,
        recent_transfers=recent_transfers
    )


@app.route('/dispatcher/transfer', methods=['GET', 'POST'])
@dispatcher_or_admin_required
def dispatcher_transfer():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_transfer'))

    db = get_db()
    if request.method == 'POST':
        product_id = request.form.get('product_id', type=int)
        quantity = request.form.get('quantity', type=int)
        notes = request.form.get('notes', '').strip()

        if not product_id or not quantity or quantity <= 0:
            msg = "Please select a product and enter a valid positive quantity."
            if is_ajax():
                return jsonify({'ok': False, 'error': msg}), 400
            flash(msg, "danger")
            return redirect(url_for('dispatcher_transfer'))

        ok, msg, info = _execute_main_to_branch_dispatch(db, product_id, quantity, notes)
        if is_ajax():
            return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'data': info}), (200 if ok else 400)
        flash(msg, "success" if ok else "danger")
        return redirect(url_for('dispatcher_transfer'))

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name,
               u1.name as creator_name, u2.name as receiver_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u1 ON st.created_by = u1.id
        LEFT JOIN users u2 ON st.received_by = u2.id
        ORDER BY st.created_at DESC
        LIMIT 50
    """).fetchall()

    return render_template(
        'dispatcher/transfer.html',
        categories=categories,
        products=products,
        transfers=transfers
    )


# ==========================================
# REGULAR USER / BRANCH STAFF ROUTES
# ==========================================

@app.route('/user/dashboard')
@login_required
def user_dashboard():
    role = session.get('user_role')
    if role == 'admin':
        return redirect(url_for('admin_dashboard'))
    if role == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))

    db = get_db()
    today_str = datetime.date.today().isoformat()

    all_products = db.execute("""
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    today_inv_rows = db.execute(
        "SELECT * FROM daily_inventory WHERE date = ?", (today_str,)
    ).fetchall()
    today_inv_map = {r['product_id']: r for r in today_inv_rows}

    # Build simplified Branch Stock & Night Sold view
    stock_rows = []
    total_sold_today = 0
    for p in all_products:
        inv = today_inv_map.get(p['id'])
        if inv:
            opening = inv['opening_stock']
            received_today = inv['day_received'] + inv['night_received']
            sold_today = inv['sold']
            remaining = inv['closing_stock']
        else:
            opening = get_opening_stock_for_date(db, p['id'], today_str)
            received_today = 0
            sold_today = 0
            remaining = p['branch_stock']
        total_sold_today += sold_today
        stock_rows.append({
            'id': p['id'],
            'name': p['name'],
            'category_id': p['category_id'],
            'category_name': p['category_name'],
            'low_stock_threshold': p['low_stock_threshold'],
            'opening': opening,
            'received_today': received_today,
            'sold_today': sold_today,
            'remaining': remaining,
            'branch_stock': p['branch_stock']
        })

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]
    total_branch_stock = sum(p['branch_stock'] for p in all_products)

    pending_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        WHERE st.to_location = 'branch_warehouse' AND st.status = 'pending'
        ORDER BY st.created_at DESC
    """).fetchall()

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    category_stats = []
    for cat in categories:
        cat_prods = [p for p in all_products if p['category_id'] == cat['id']]
        b = sum(p['branch_stock'] for p in cat_prods)
        category_stats.append({
            'id': cat['id'],
            'name': cat['name'],
            'product_count': len(cat_prods),
            'branch_stock': b
        })

    return render_template(
        'user/dashboard.html',
        stock_rows=stock_rows,
        categories=categories,
        low_stock_items=low_stock_items,
        total_branch_stock=total_branch_stock,
        total_sold_today=total_sold_today,
        pending_transfers=pending_transfers,
        category_stats=category_stats,
        today_str=today_str
    )


@app.route('/user/sold/save', methods=['POST'])
@login_required
def user_save_sold():
    """Staff saves ONLY Sold units for today; Opening, Received, and Remaining auto-calculate & save to Admin History."""
    if session.get('user_role') != 'user':
        return jsonify({'ok': False, 'error': 'Staff only'}), 403

    today_str = datetime.date.today().isoformat()
    payload = request.get_json(silent=True)
    if payload and 'items' in payload:
        items = payload['items']
    else:
        raw = request.form.get('sold_json', '[]')
        try:
            items = json.loads(raw)
        except Exception:
            items = []

    if not items:
        msg = "No sold entries submitted."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "warning")
        return redirect(url_for('user_dashboard'))

    db = get_db()
    updated_summary = []
    total_delta_sold = 0

    for item in items:
        prod_id = int(item['product_id'])
        sold = max(0, int(item.get('sold', 0)))

        existing = db.execute(
            "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
            (today_str, prod_id)
        ).fetchone()

        if existing:
            opening = existing['opening_stock']
            day_rcv = existing['day_received']
            night_rcv = existing['night_received']
            prev_sold = existing['sold']
        else:
            opening = get_opening_stock_for_date(db, prod_id, today_str)
            day_rcv = 0
            night_rcv = 0
            prev_sold = 0

        closing = opening + day_rcv - sold + night_rcv
        delta_sold = max(0, sold - prev_sold)
        total_delta_sold += delta_sold

        db.execute("""
            INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Staff night closing sold', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(date, product_id) DO UPDATE SET
                opening_stock = excluded.opening_stock,
                day_received = excluded.day_received,
                sold = excluded.sold,
                night_received = excluded.night_received,
                closing_stock = excluded.closing_stock,
                updated_at = CURRENT_TIMESTAMP
        """, (today_str, prod_id, opening, day_rcv, sold, night_rcv, closing, session['user_id']))

        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (prod_id, closing))

        if delta_sold > 0:
            consume_product_batches(db, prod_id, delta_sold)

        updated_summary.append({'product_id': prod_id, 'sold': sold, 'remaining': closing})

    staff_name = session.get('user_name', 'Staff')
    create_admin_alert(
        db, session['user_id'],
        f"Staff {staff_name} saved daily sold counts for {today_str} ({len(updated_summary)} product(s) updated).",
        notif_type='sales'
    )
    db.execute(
        "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'STAFF_SOLD', ?)",
        (session['user_id'], f"Updated daily sold counts for {today_str} ({len(updated_summary)} items)")
    )
    db.commit()

    msg = f"Saved sold counts for {len(updated_summary)} item(s) into Admin History."
    if is_ajax():
        return jsonify({'ok': True, 'message': msg, 'updated': updated_summary})
    flash(msg, "success")
    return redirect(url_for('user_dashboard'))


@app.route('/user/short-alert/<int:product_id>', methods=['POST'])
@login_required
def user_short_alert(product_id):
    """Staff sends a Short Stock alert to Admin; alert includes exact current Branch stock on hand."""
    note = ''
    if request.is_json:
        note = (request.get_json(silent=True) or {}).get('note', '').strip()
    else:
        note = request.form.get('note', '').strip()

    db = get_db()
    prod = db.execute("SELECT id, name FROM products WHERE id = ? AND is_active = 1", (product_id,)).fetchone()
    if not prod:
        if is_ajax():
            return jsonify({'ok': False, 'error': 'Product not found'}), 404
        flash("Product not found.", "danger")
        return redirect(url_for('user_dashboard'))

    b_row = db.execute(
        "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
        (product_id,)
    ).fetchone()
    branch_qty = b_row['quantity'] if b_row else 0
    staff_name = session.get('user_name', 'Staff')

    alert_msg = (
        f"SHORTAGE ALERT: Staff {staff_name} flagged {prod['name']} as short — "
        f"Current Branch Stock on hand: {branch_qty} units."
    )
    if note:
        alert_msg += f" Note: {note}"

    create_admin_alert(
        db, session['user_id'], alert_msg,
        notif_type='shortage', product_id=product_id
    )
    db.execute(
        "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'SHORT_ALERT', ?)",
        (session['user_id'], alert_msg)
    )
    db.commit()

    reply_msg = f"Shortage alert sent to Admin for {prod['name']} (Branch stock: {branch_qty} units)."
    if is_ajax():
        return jsonify({'ok': True, 'message': reply_msg, 'branch_stock': branch_qty})
    flash(reply_msg, "success")
    return redirect(url_for('user_dashboard'))


# --- Receive Stock & Acknowledge / Report Not Received ---
@app.route('/user/receive')
@login_required
def receive_stock():
    if session.get('user_role') == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))

    db = get_db()
    pending_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON st.created_by = u.id
        WHERE st.to_location = 'branch_warehouse' AND st.status = 'pending'
        ORDER BY st.created_at DESC
    """).fetchall()

    past_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        WHERE st.to_location = 'branch_warehouse' AND st.status IN ('received', 'not_received')
        ORDER BY COALESCE(st.received_at, st.created_at) DESC
        LIMIT 50
    """).fetchall()

    return render_template(
        'user/receive.html',
        pending_transfers=pending_transfers,
        past_transfers=past_transfers
    )


@app.route('/user/receive/<int:transfer_id>', methods=['POST'])
@login_required
def receive_action(transfer_id):
    if request.is_json:
        body = request.get_json(silent=True) or {}
        action = body.get('action')
        notes = (body.get('notes') or '').strip()
    else:
        action = request.form.get('action')
        notes = request.form.get('notes', '').strip()

    db = get_db()
    transfer = db.execute(
        "SELECT * FROM stock_transfers WHERE id = ?", (transfer_id,)
    ).fetchone()

    if not transfer:
        msg = (
            "Transfer dispatch record not found because Vercel temporary storage (/tmp) reset across containers. Connect DATABASE_URL (PostgreSQL) in Vercel Settings."
            if (database.IS_VERCEL and not database.USE_POSTGRES)
            else "Transfer dispatch record not found."
        )
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 404
        flash(msg, "danger")
        return redirect(url_for('receive_stock'))

    if transfer['status'] != 'pending':
        msg = f"Dispatch #{transfer_id} has already been marked as {transfer['status'].replace('_', ' ')}."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "info")
        return redirect(url_for('receive_stock'))

    prod = db.execute("SELECT name FROM products WHERE id = ?", (transfer['product_id'],)).fetchone()
    prod_name = prod['name'] if prod else "Item"
    staff_name = session.get('user_name', 'Staff')
    inv_num = transfer['invoice_number'] or f"TR-{transfer_id:04d}"

    if action == 'received':
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = stock_levels.quantity + excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (transfer['product_id'], transfer['quantity']))

        db.execute("""
            UPDATE stock_transfers
            SET status = 'received', received_by = ?, received_at = CURRENT_TIMESTAMP, notes = ?
            WHERE id = ?
        """, (session['user_id'], notes or 'Confirmed by staff', transfer_id))

        # Auto-add received units to today's daily system
        record_branch_receipt_in_daily_inventory(db, transfer['product_id'], transfer['quantity'], session['user_id'])

        create_admin_alert(
            db, session['user_id'],
            f"Staff {staff_name} confirmed receipt of {transfer['quantity']} units of {prod_name} ({inv_num}).",
            notif_type='delivery', transfer_id=transfer_id, product_id=transfer['product_id']
        )
        db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'RECEIVE_STOCK', ?)",
            (session['user_id'], f"Confirmed receipt of {transfer['quantity']} units of {prod_name} ({inv_num})")
        )
        db.commit()

        msg = f"Confirmed receipt of {transfer['quantity']} units of {prod_name}. Added to Branch Stock!"
        if is_ajax():
            today_str = datetime.date.today().isoformat()
            inv_row = db.execute(
                "SELECT opening_stock, day_received, sold, night_received, closing_stock FROM daily_inventory WHERE date = ? AND product_id = ?",
                (today_str, transfer['product_id'])
            ).fetchone()
            return jsonify({
                'ok': True,
                'message': msg,
                'status': 'received',
                'transfer_id': transfer_id,
                'product_id': transfer['product_id'],
                'quantity': transfer['quantity'],
                'day_received': (inv_row['day_received'] + inv_row['night_received']) if inv_row else transfer['quantity'],
            })
        flash(msg, "success")

    elif action == 'not_received':
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = stock_levels.quantity + excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (transfer['product_id'], transfer['from_location'], transfer['quantity']))

        db.execute("""
            UPDATE stock_transfers
            SET status = 'not_received', received_by = ?, received_at = CURRENT_TIMESTAMP, notes = ?
            WHERE id = ?
        """, (session['user_id'], notes or 'Reported NOT received by staff', transfer_id))

        create_admin_alert(
            db, session['user_id'],
            f"ALERT: Staff {staff_name} reported {transfer['quantity']} units of {prod_name} ({inv_num}) NOT received! Message: {notes}",
            notif_type='delivery', transfer_id=transfer_id, product_id=transfer['product_id']
        )
        db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'NOT_RECEIVED', ?)",
            (session['user_id'], f"Reported {transfer['quantity']} units of {prod_name} NOT received ({inv_num}): {notes}")
        )
        db.commit()

        msg = f"Report submitted to Admin: {transfer['quantity']} units of {prod_name} marked as Not Received."
        if is_ajax():
            return jsonify({'ok': True, 'message': msg, 'status': 'not_received', 'transfer_id': transfer_id})
        flash(msg, "warning")

    return redirect(url_for('receive_stock'))


# --- User History (Read-Only Deliveries & Sales History) ---
@app.route('/user/history')
@login_required
def user_history():
    db = get_db()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    inv_query = """
        SELECT di.*, p.name as product_name, c.name as category_name
        FROM daily_inventory di
        JOIN products p ON di.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        WHERE 1=1
    """
    inv_params = []
    if from_date:
        inv_query += " AND di.date >= ?"
        inv_params.append(from_date)
    if to_date:
        inv_query += " AND di.date <= ?"
        inv_params.append(to_date)
    if category_id:
        inv_query += " AND p.category_id = ?"
        inv_params.append(category_id)
    inv_query += " ORDER BY di.date DESC LIMIT 150"
    inventory_records = db.execute(inv_query, inv_params).fetchall()

    trans_query = """
        SELECT st.*, p.name as product_name, c.name as category_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        WHERE st.to_location = 'branch_warehouse'
    """
    trans_params = []
    if from_date:
        trans_query += " AND DATE(st.created_at) >= ?"
        trans_params.append(from_date)
    if to_date:
        trans_query += " AND DATE(st.created_at) <= ?"
        trans_params.append(to_date)
    if category_id:
        trans_query += " AND p.category_id = ?"
        trans_params.append(category_id)
    trans_query += " ORDER BY st.created_at DESC LIMIT 150"
    transfer_records = db.execute(trans_query, trans_params).fetchall()

    return render_template(
        'user/history.html',
        categories=categories,
        inventory_records=inventory_records,
        transfer_records=transfer_records,
        from_date=from_date,
        to_date=to_date,
        selected_category=category_id
    )


# --- REST API for real-time stock and alerts ---
@app.route('/api/stock-data')
@login_required
def api_stock_data():
    db = get_db()
    products = db.execute("""
        SELECT p.id, p.name, c.name as category_name, p.low_stock_threshold,
               p.purchase_price, p.sell_price,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    return jsonify([dict(p) for p in products])


@app.route('/api/live-status')
@login_required
def api_live_status():
    """Lightweight polling endpoint for real-time cross-browser updates."""
    db = get_db()
    role = session.get('user_role')

    if role == 'admin':
        unread_row = db.execute(
            "SELECT COUNT(*) FROM notifications WHERE to_role = 'admin' AND is_read = 0"
        ).fetchone()
        expiring_count = len(get_expiring_batches(db, days=14, only_undismissed=True))
        latest_notif = db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM notifications WHERE to_role = 'admin'"
        ).fetchone()
        latest_transfer = db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM stock_transfers"
        ).fetchone()
        return jsonify({
            'role': 'admin',
            'unread_count': (unread_row[0] if unread_row else 0) + expiring_count,
            'latest_notif_id': latest_notif[0] if latest_notif else 0,
            'latest_transfer_id': latest_transfer[0] if latest_transfer else 0
        })

    if role == 'dispatcher':
        latest_transfer = db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM stock_transfers"
        ).fetchone()
        return jsonify({
            'role': 'dispatcher',
            'latest_transfer_id': latest_transfer[0] if latest_transfer else 0
        })

    pending_row = db.execute(
        "SELECT COUNT(*) FROM stock_transfers WHERE to_location = 'branch_warehouse' AND status = 'pending'"
    ).fetchone()
    latest_transfer = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM stock_transfers"
    ).fetchone()
    return jsonify({
        'role': 'user',
        'pending_count': pending_row[0] if pending_row else 0,
        'latest_transfer_id': latest_transfer[0] if latest_transfer else 0
    })


@app.errorhandler(500)
def handle_server_error(err):
    db = g.get('db')
    if db is not None:
        try:
            db.rollback()
        except Exception:
            pass
    if is_ajax() or request.path.startswith('/api/'):
        return jsonify({'ok': False, 'error': 'Server error processing request. Please refresh and try again.'}), 500
    return "Internal Server Error", 500


# ==========================================
# MAIN INITIALIZATION & STARTUP
# ==========================================

if __name__ == '__main__':
    print("=" * 60)
    print("SEOUL STATION STOCK MANAGEMENT SYSTEM")
    print("=" * 60)
    database.init_db()
    database.seed_data()
    print("Server running on http://127.0.0.1:5000")
    print("Default Admin Login: admin@seoulstation.com | Password: admin123")
    print("=" * 60)
    app.run(host='0.0.0.0', port=5000, debug=True)
