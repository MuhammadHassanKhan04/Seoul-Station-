"""
Seoul Station Stock Management System - Main Flask Application
Complete inventory and warehouse control system for Seoul Station brand.
"""

import os
import json
import sqlite3
import datetime
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, jsonify, g
)
from werkzeug.security import generate_password_hash, check_password_hash
import database

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'seoul-station-super-secret-key-2026')

DB_PATH = database.DB_PATH

# Ensure database schema and seed data exist on WSGI / serverless startup (e.g. Vercel)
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
            # On Vercel without external PostgreSQL, /tmp is per-container.
            # Rehydrate the signed session user into the container's /tmp DB instead of logging them out.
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
                if request.path.startswith('/api/'):
                    return jsonify({'error': 'Session expired'}), 401
                return redirect(url_for('login'))

        if not user_exists or user_exists['is_active'] != 1:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Account inactive'}), 401
            return redirect(url_for('login'))

        if user_exists['role'] == 'admin':
            row = db.execute(
                "SELECT COUNT(*) FROM notifications WHERE to_role = 'admin' AND is_read = 0"
            ).fetchone()
            notif_count = row[0] if row else 0
            expiring = get_expiring_batches(db, days=14, only_undismissed=True)
            session['unread_count'] = notif_count + len(expiring)
        else:
            row = db.execute(
                "SELECT COUNT(*) FROM stock_transfers WHERE to_location = 'branch_warehouse' AND status = 'pending'"
            ).fetchone()
            session['pending_receive_count'] = row[0] if row else 0


def get_expiring_batches(db, days=14, only_undismissed=False):
    """Returns batches expiring within `days` (or already expired) that still have active stock."""
    today = datetime.date.today()
    cutoff = (today + datetime.timedelta(days=days)).isoformat()
    rows = db.execute("""
        SELECT sb.id, sb.product_id, sb.quantity_added, sb.remaining_quantity,
               sb.expiry_date, sb.notes, sb.is_alert_dismissed, sb.created_at,
               p.name as product_name, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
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
        total_stock = r['main_stock'] + r['branch_stock'] + r['floor_stock']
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
            'floor_stock': r['floor_stock'],
            'total_stock': total_stock,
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
    """Caps active batch remaining_quantity to the product's actual total stock across all locations."""
    row = db.execute(
        "SELECT COALESCE(SUM(quantity), 0) as total_qty FROM stock_levels WHERE product_id = ?",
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
            flash("Please sign in to access this page.", "warning")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash("Please sign in with administrator credentials.", "warning")
            return redirect(url_for('login'))
        if session.get('user_role') != 'admin':
            flash("Unauthorized: Access to Admin Area is restricted.", "danger")
            return redirect(url_for('user_dashboard'))
        return f(*args, **kwargs)
    return decorated_function


# ==========================================
# AUTHENTICATION ROUTES
# ==========================================

@app.route('/')
def index():
    if 'user_id' in session:
        if session.get('user_role') == 'admin':
            return redirect(url_for('admin_dashboard'))
        return redirect(url_for('user_dashboard'))
    return redirect(url_for('login'))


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

            # Log login activity
            db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, ?, ?)",
                (user['id'], 'LOGIN', f"User {user['name']} logged in")
            )
            db.commit()

            flash(f"Welcome back, {user['name']}!", "success")
            if user['role'] == 'admin':
                return redirect(url_for('admin_dashboard'))
            return redirect(url_for('user_dashboard'))

        flash("Invalid email or password. Only authorized personnel can sign in.", "danger")

    return render_template('login.html')


@app.route('/logout')
def logout():
    user_id = session.get('user_id')
    user_name = session.get('user_name')
    if user_id:
        db = get_db()
        db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, ?, ?)",
            (user_id, 'LOGOUT', f"User {user_name} logged out")
        )
        db.commit()

    session.clear()
    flash("You have been signed out safely.", "info")
    return redirect(url_for('login'))


@app.route('/dashboard')
@login_required
def dashboard():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_dashboard'))
    return redirect(url_for('user_dashboard'))


# ==========================================
# ADMIN ROUTES (Secret & Protected)
# ==========================================

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    db = get_db()

    # Product counts and low stock
    products_query = """
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """
    all_products = db.execute(products_query).fetchall()

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]

    total_products = len(all_products)
    total_units = sum(p['main_stock'] + p['branch_stock'] + p['floor_stock'] for p in all_products)

    # Pending transfers
    pending_row = db.execute(
        "SELECT COUNT(*) FROM stock_transfers WHERE status = 'pending'"
    ).fetchone()
    pending_transfers_count = pending_row[0] if pending_row else 0

    # Expiring batches (within 14 days)
    expiring_batches = get_expiring_batches(db, days=14, only_undismissed=False)

    # Category stats
    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    category_stats = []

    for cat in categories:
        cat_prods = [p for p in all_products if p['category_id'] == cat['id']]
        m = sum(p['main_stock'] for p in cat_prods)
        b = sum(p['branch_stock'] for p in cat_prods)
        f = sum(p['floor_stock'] for p in cat_prods)
        tot = m + b + f
        category_stats.append({
            'id': cat['id'],
            'name': cat['name'],
            'product_count': len(cat_prods),
            'main_stock': m,
            'branch_stock': b,
            'floor_stock': f,
            'total_stock': tot
        })

    # Recent Transfers (compact)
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


# --- User Management (Admin Only) ---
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
    if new_password:
        pwd_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
        db = get_db()
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pwd_hash, user_id))
        db.commit()
        flash("Password updated successfully.", "success")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/delete/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_delete(user_id):
    if user_id == session.get('user_id'):
        flash("You cannot delete your own admin session.", "warning")
        return redirect(url_for('admin_users'))

    db = get_db()
    db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    db.commit()
    flash("User account removed.", "info")
    return redirect(url_for('admin_users'))


# --- Product Management (Admin Only) ---
@app.route('/admin/products')
@admin_required
def admin_products():
    db = get_db()
    category_id = request.args.get('category', type=int)
    low_stock_only = request.args.get('low_stock', type=int)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    query = """
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold, p.is_active,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock,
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

    return render_template(
        'admin/products.html',
        products=products,
        categories=categories,
        selected_category=category_id,
        low_stock_only=bool(low_stock_only),
        total_count=total_count,
        expiring_cutoff=expiring_cutoff
    )


@app.route('/admin/products/add', methods=['POST'])
@admin_required
def admin_product_add():
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int)
    initial_main_stock = request.form.get('initial_main_stock', 0, type=int) or 0
    expiry_date = request.form.get('expiry_date', '').strip()

    if not name or not category_id:
        flash("Product name and category are required.", "danger")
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
        "INSERT INTO products (name, category_id, low_stock_threshold, is_active) VALUES (?, ?, ?, 1)",
        (name, category_id, threshold)
    )
    product_id = cursor.lastrowid

    # Initialize stock levels
    for loc in ['main_warehouse', 'branch_warehouse', 'floor']:
        qty = initial_main_stock if loc == 'main_warehouse' else 0
        cursor.execute(
            "INSERT INTO stock_levels (product_id, location, quantity) VALUES (?, ?, ?)",
            (product_id, loc, qty)
        )

    if initial_main_stock > 0:
        db.execute(
            """INSERT INTO stock_batches (product_id, quantity_added, remaining_quantity, expiry_date, notes, created_by)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (product_id, initial_main_stock, initial_main_stock, expiry_date, 'Initial Main Warehouse stock', session['user_id'])
        )

    db.commit()
    flash(f"Product '{name}' added successfully to inventory.", "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/add-stock', methods=['POST'])
@admin_required
def admin_product_add_stock():
    """Add stock units to Main Warehouse with mandatory expiry date."""
    product_id = request.form.get('product_id', type=int)
    quantity = request.form.get('quantity', type=int)
    expiry_date = request.form.get('expiry_date', '').strip()
    notes = request.form.get('notes', '').strip()

    if not product_id or not quantity or quantity <= 0:
        flash("Please select a product and enter a valid positive quantity.", "danger")
        return redirect(url_for('admin_products'))

    if not expiry_date:
        flash("Expiry date is mandatory when adding stock to Main Warehouse.", "danger")
        return redirect(url_for('admin_products'))

    try:
        datetime.date.fromisoformat(expiry_date)
    except ValueError:
        flash("Invalid expiry date format.", "danger")
        return redirect(url_for('admin_products'))

    db = get_db()
    prod = db.execute("SELECT name FROM products WHERE id = ? AND is_active = 1", (product_id,)).fetchone()
    if not prod:
        flash("Product not found.", "danger")
        return redirect(url_for('admin_products'))

    db.execute("""
        INSERT INTO stock_levels (product_id, location, quantity, updated_at)
        VALUES (?, 'main_warehouse', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(product_id, location) DO UPDATE SET
            quantity = stock_levels.quantity + excluded.quantity,
            updated_at = CURRENT_TIMESTAMP
    """, (product_id, quantity))

    db.execute("""
        INSERT INTO stock_batches (product_id, quantity_added, remaining_quantity, expiry_date, notes, created_by)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (product_id, quantity, quantity, expiry_date, notes or 'Main Warehouse stock-in', session['user_id']))

    db.execute("""
        INSERT INTO activity_log (user_id, action, details)
        VALUES (?, 'STOCK_IN', ?)
    """, (session['user_id'], f"Added {quantity} units of {prod['name']} to Main Warehouse (Exp: {expiry_date})"))

    db.commit()
    flash(f"Added {quantity} units of {prod['name']} to Main Warehouse (Expiry: {expiry_date}).", "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/stock/reset', methods=['POST'])
@admin_required
def admin_stock_reset():
    """Resets all stock quantities to 0 and clears transactional logs."""
    confirm_text = request.form.get('confirm_text', '').strip().upper()
    if confirm_text != 'RESET':
        flash("Confirmation failed. Type RESET to zero out all stock.", "warning")
        return redirect(url_for('admin_products'))

    db = get_db()
    database.reset_all_stock(db)
    flash("All stock quantities have been reset to 0 and test history cleared.", "info")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/edit/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_edit(product_id):
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int)

    if not name or not category_id:
        flash("Product name and category are required.", "danger")
        return redirect(url_for('admin_products'))

    db = get_db()
    db.execute(
        "UPDATE products SET name = ?, category_id = ?, low_stock_threshold = ? WHERE id = ?",
        (name, category_id, threshold, product_id)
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
    flash("Product archived from active catalog.", "info")
    return redirect(url_for('admin_products'))


# --- Stock Transfers (Admin & Staff) ---
@app.route('/admin/transfer', methods=['GET', 'POST'])
@admin_required
def admin_transfer():
    db = get_db()

    if request.method == 'POST':
        product_id = request.form.get('product_id', type=int)
        from_location = request.form.get('from_location')
        to_location = request.form.get('to_location')
        quantity = request.form.get('quantity', type=int)
        notes = request.form.get('notes', '').strip()

        if not product_id or not from_location or not to_location or not quantity or quantity <= 0:
            flash("All fields and a valid quantity are required.", "danger")
            return redirect(url_for('admin_transfer'))

        # Check source stock at both Main Warehouse and Branch Warehouse
        src_row = db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = ?",
            (product_id, from_location)
        ).fetchone()

        avail_stock = src_row['quantity'] if src_row else 0
        if avail_stock < quantity:
            flash(f"Insufficient stock! Available at {from_location.replace('_', ' ').title()}: {avail_stock} units. You requested {quantity}.", "danger")
            return redirect(url_for('admin_transfer'))

        # Deduct from source
        db.execute(
            "UPDATE stock_levels SET quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP WHERE product_id = ? AND location = ?",
            (quantity, product_id, from_location)
        )

        # Check if direct branch -> floor or main -> branch
        if from_location == 'branch_warehouse' and to_location == 'floor':
            # Floor addition can be immediate or marked
            db.execute(
                """INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(product_id, location) DO UPDATE SET quantity = stock_levels.quantity + excluded.quantity, updated_at = CURRENT_TIMESTAMP""",
                (product_id, to_location, quantity)
            )
            transfer_status = 'received'
            transfer_note = notes or 'Transferred directly to shop floor'
        else:
            # Main warehouse -> branch warehouse requires staff physical acknowledgement
            transfer_status = 'pending'
            transfer_note = notes

        # Record transfer
        cursor = db.cursor()
        cursor.execute(
            """INSERT INTO stock_transfers (product_id, from_location, to_location, quantity, status, notes, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (product_id, from_location, to_location, quantity, transfer_status, transfer_note, session['user_id'])
        )
        transfer_id = cursor.lastrowid

        # Get product name for notification
        prod = db.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()
        prod_name = prod['name'] if prod else 'Item'

        # Notify staff users if pending
        if transfer_status == 'pending':
            db.execute(
                """INSERT INTO notifications (transfer_id, from_user, to_role, message)
                   VALUES (?, ?, 'user', ?)""",
                (transfer_id, session['user_id'], f"Main Warehouse dispatched {quantity} units of {prod_name}. Please confirm receipt.")
            )

        db.commit()
        flash(f"Dispatched {quantity} units of {prod_name} to {to_location.replace('_', ' ').title()}.", "success")
        return redirect(url_for('admin_transfer'))

    # Fetch products with stock
    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    products_query = """
        SELECT p.id, p.name, p.category_id, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """
    products = db.execute(products_query).fetchall()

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


# --- Daily & Night Floor Inventory (Admin & User) ---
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

    # Active products
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold, c.name as category_name
        FROM products p
        JOIN categories c ON p.category_id = c.id
        WHERE p.is_active = 1
        ORDER BY c.display_order, p.name
    """).fetchall()

    inventory_data = []

    for p in products:
        # Check if record exists for this date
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
            # Automatic roll-over: Find previous day's closing stock
            prev_row = db.execute("""
                SELECT closing_stock FROM daily_inventory
                WHERE product_id = ? AND date < ?
                ORDER BY date DESC LIMIT 1
            """, (p['id'], date_str)).fetchone()

            if prev_row:
                opening_stock = prev_row['closing_stock']
            else:
                # If first day ever, pull current branch warehouse stock
                stock_row = db.execute(
                    "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
                    (p['id'],)
                ).fetchone()
                opening_stock = stock_row['quantity'] if stock_row else 0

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
        flash("Invalid inventory payload.", "danger")
        return redirect(url_for(redirect_url, date=date_str))

    try:
        items = json.loads(json_data)
    except Exception as e:
        flash(f"Error parsing inventory data: {str(e)}", "danger")
        return redirect(url_for(redirect_url, date=date_str))

    db = get_db()
    for item in items:
        prod_id = item['product_id']
        opening = int(item.get('opening_stock', 0))
        day_rcv = int(item.get('day_received', 0))
        sold = int(item.get('sold', 0))
        night_rcv = int(item.get('night_received', 0))
        notes = item.get('notes', '')

        # Formula: Closing = Opening + Day Received - Sold + Night Received
        closing = opening + day_rcv - sold + night_rcv

        existing_inv = db.execute(
            "SELECT sold FROM daily_inventory WHERE date = ? AND product_id = ?",
            (date_str, prod_id)
        ).fetchone()
        prev_sold = existing_inv['sold'] if existing_inv else 0
        delta_sold = max(0, sold - prev_sold)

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

        # Update branch_warehouse stock level with latest closing stock
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (prod_id, closing))

        if delta_sold > 0:
            consume_product_batches(db, prod_id, delta_sold)

    db.commit()
    flash(f"Inventory for {date_str} successfully recorded and saved in history!", "success")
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

        if not product_id or not location or new_quantity is None or not reason:
            flash("All fields including a detailed reason are required for corrections.", "danger")
            return redirect(url_for('admin_corrections'))

        # Fetch old quantity
        row = db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = ?",
            (product_id, location)
        ).fetchone()
        old_quantity = row['quantity'] if row else 0

        # Update stock level
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, location, new_quantity))

        # Record correction
        db.execute("""
            INSERT INTO stock_corrections (product_id, location, old_quantity, new_quantity, reason, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (product_id, location, old_quantity, new_quantity, reason, session['user_id']))

        # Activity log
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
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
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


# --- System History (Admin Only) ---
@app.route('/admin/history')
@admin_required
def admin_history():
    db = get_db()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    # Inventory Query
    inv_query = """
        SELECT di.*, p.name as product_name, c.name as category_name, u.name as creator_name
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
    inv_query += " ORDER BY di.date DESC, c.display_order, p.name LIMIT 200"

    inventory_records = db.execute(inv_query, inv_params).fetchall()

    # Transfers Query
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
    trans_query += " ORDER BY st.created_at DESC LIMIT 200"

    transfer_records = db.execute(trans_query, trans_params).fetchall()

    # Corrections Query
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
    corr_query += " ORDER BY sc.created_at DESC LIMIT 200"

    correction_records = db.execute(corr_query, corr_params).fetchall()

    return render_template(
        'admin/history.html',
        categories=categories,
        inventory_records=inventory_records,
        transfer_records=transfer_records,
        correction_records=correction_records,
        from_date=from_date,
        to_date=to_date,
        selected_category=category_id
    )


# --- Notifications (Admin Only) ---
@app.route('/admin/notifications')
@admin_required
def admin_notifications():
    db = get_db()
    notifications = db.execute("""
        SELECT n.*, u.name as sender_name,
               st.product_id, st.quantity, p.name as product_name
        FROM notifications n
        LEFT JOIN users u ON n.from_user = u.id
        LEFT JOIN stock_transfers st ON n.transfer_id = st.id
        LEFT JOIN products p ON st.product_id = p.id
        WHERE n.to_role = 'admin'
        ORDER BY n.created_at DESC
        LIMIT 100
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
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/<int:notif_id>/read', methods=['POST'])
@admin_required
def admin_notification_read(notif_id):
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (notif_id,))
    db.commit()
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/read-all', methods=['POST'])
@admin_required
def admin_notifications_read_all():
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE to_role = 'admin'")
    db.execute("UPDATE stock_batches SET is_alert_dismissed = 1 WHERE is_alert_dismissed = 0")
    db.commit()
    flash("All notifications and expiry alerts marked as read.", "info")
    return redirect(url_for('admin_notifications'))


# ==========================================
# REGULAR USER / STAFF ROUTES (Secret from Admin)
# ==========================================

@app.route('/user/dashboard')
@login_required
def user_dashboard():
    # If admin accidentally lands here, redirect to admin dashboard
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_dashboard'))

    db = get_db()

    # Products in branch warehouse
    products_query = """
        SELECT p.id, p.name, p.category_id, p.low_stock_threshold,
               c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """
    all_products = db.execute(products_query).fetchall()

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]

    total_branch_stock = sum(p['branch_stock'] for p in all_products)
    total_floor_stock = sum(p['floor_stock'] for p in all_products)

    # Pending transfers awaiting user receipt
    pending_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        WHERE st.to_location = 'branch_warehouse' AND st.status = 'pending'
        ORDER BY st.created_at DESC
    """).fetchall()

    # Recent transfers (all branch/floor dispatches)
    recent_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        ORDER BY st.created_at DESC
        LIMIT 6
    """).fetchall()

    # Category breakdown
    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    category_stats = []

    for cat in categories:
        cat_prods = [p for p in all_products if p['category_id'] == cat['id']]
        b = sum(p['branch_stock'] for p in cat_prods)
        f = sum(p['floor_stock'] for p in cat_prods)
        category_stats.append({
            'name': cat['name'],
            'product_count': len(cat_prods),
            'branch_stock': b,
            'floor_stock': f
        })

    return render_template(
        'user/dashboard.html',
        low_stock_items=low_stock_items,
        total_branch_stock=total_branch_stock,
        total_floor_stock=total_floor_stock,
        pending_transfers=pending_transfers,
        recent_transfers=recent_transfers,
        category_stats=category_stats
    )


# --- Receive Stock & Acknowledge / Report Not Received ---
@app.route('/user/receive')
@login_required
def receive_stock():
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
    action = request.form.get('action')  # 'received' or 'not_received'
    notes = request.form.get('notes', '').strip()

    db = get_db()
    transfer = db.execute(
        "SELECT * FROM stock_transfers WHERE id = ?", (transfer_id,)
    ).fetchone()

    if not transfer:
        if database.IS_VERCEL and not database.USE_POSTGRES:
            flash("Transfer dispatch record not found because Vercel temporary storage (/tmp) reset across containers. Connect DATABASE_URL (PostgreSQL) in Vercel Settings to share data across browsers.", "danger")
        else:
            flash("Transfer dispatch record not found.", "danger")
        return redirect(url_for('receive_stock'))

    if transfer['status'] != 'pending':
        flash(f"Dispatch #{transfer_id} has already been marked as {transfer['status'].replace('_', ' ')}.", "info")
        return redirect(url_for('receive_stock'))

    prod = db.execute("SELECT name FROM products WHERE id = ?", (transfer['product_id'],)).fetchone()
    prod_name = prod['name'] if prod else "Item"
    staff_name = session.get('user_name', 'Staff')

    if action == 'received':
        # Add stock into branch warehouse
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = stock_levels.quantity + excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (transfer['product_id'], transfer['quantity']))

        # Update transfer record
        db.execute("""
            UPDATE stock_transfers
            SET status = 'received', received_by = ?, received_at = CURRENT_TIMESTAMP, notes = ?
            WHERE id = ?
        """, (session['user_id'], notes or 'Confirmed by staff', transfer_id))

        # Notify admin of successful receipt
        db.execute("""
            INSERT INTO notifications (transfer_id, from_user, to_role, message)
            VALUES (?, ?, 'admin', ?)
        """, (transfer_id, session['user_id'], f"Staff {staff_name} confirmed receipt of {transfer['quantity']} units of {prod_name}."))

        db.commit()
        flash(f"Confirmed receipt of {transfer['quantity']} units of {prod_name}. Added to Branch Warehouse stock!", "success")

    elif action == 'not_received':
        # Revert source stock back to source location (Main Warehouse or Branch Warehouse)
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = stock_levels.quantity + excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (transfer['product_id'], transfer['from_location'], transfer['quantity']))

        # Update transfer status
        db.execute("""
            UPDATE stock_transfers
            SET status = 'not_received', received_by = ?, received_at = CURRENT_TIMESTAMP, notes = ?
            WHERE id = ?
        """, (session['user_id'], notes or 'Reported NOT received by staff', transfer_id))

        # Urgent notification to Admin
        db.execute("""
            INSERT INTO notifications (transfer_id, from_user, to_role, message)
            VALUES (?, ?, 'admin', ?)
        """, (transfer_id, session['user_id'], f"ALERT: Staff {staff_name} reported {transfer['quantity']} units of {prod_name} NOT received! Message: {notes}"))

        db.commit()
        flash(f"Report submitted to Admin: {transfer['quantity']} units of {prod_name} marked as Not Received.", "warning")

    return redirect(url_for('receive_stock'))


# --- Staff Branch Warehouse -> Floor Transfer ---
@app.route('/user/transfer', methods=['GET', 'POST'])
@login_required
def user_transfer():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_transfer'))

    db = get_db()

    if request.method == 'POST':
        product_id = request.form.get('product_id', type=int)
        quantity = request.form.get('quantity', type=int)
        notes = request.form.get('notes', '').strip()

        if not product_id or not quantity or quantity <= 0:
            flash("Please select a product and enter a valid quantity.", "danger")
            return redirect(url_for('user_transfer'))

        src_row = db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
            (product_id,)
        ).fetchone()
        avail_branch = src_row['quantity'] if src_row else 0

        if avail_branch < quantity:
            flash(f"Insufficient Branch Warehouse stock! Available: {avail_branch} units. Requested: {quantity}.", "danger")
            return redirect(url_for('user_transfer'))

        # Deduct from branch_warehouse and add to floor
        db.execute(
            "UPDATE stock_levels SET quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP WHERE product_id = ? AND location = 'branch_warehouse'",
            (quantity, product_id)
        )
        db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'floor', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = stock_levels.quantity + excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, quantity))

        db.execute("""
            INSERT INTO stock_transfers (product_id, from_location, to_location, quantity, status, notes, created_by, received_by, received_at)
            VALUES (?, 'branch_warehouse', 'floor', ?, 'received', ?, ?, ?, CURRENT_TIMESTAMP)
        """, (product_id, quantity, notes or 'Moved to shop floor by staff', session['user_id'], session['user_id']))

        prod = db.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()
        prod_name = prod['name'] if prod else 'Item'

        db.execute("""
            INSERT INTO activity_log (user_id, action, details)
            VALUES (?, 'FLOOR_TRANSFER', ?)
        """, (session['user_id'], f"Staff {session.get('user_name')} moved {quantity} units of {prod_name} from Branch Warehouse to Floor"))

        db.commit()
        flash(f"Moved {quantity} units of {prod_name} from Branch Warehouse to Shop Floor.", "success")
        return redirect(url_for('user_transfer'))

    categories = db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()
    products = db.execute("""
        SELECT p.id, p.name, p.category_id, c.name as category_name,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
        FROM products p
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN stock_levels sl ON p.id = sl.product_id
        WHERE p.is_active = 1
        GROUP BY p.id, c.id, c.name, c.display_order
        ORDER BY c.display_order, p.name
    """).fetchall()

    floor_transfers = db.execute("""
        SELECT st.*, p.name as product_name, c.name as category_name, u.name as creator_name
        FROM stock_transfers st
        JOIN products p ON st.product_id = p.id
        JOIN categories c ON p.category_id = c.id
        LEFT JOIN users u ON st.created_by = u.id
        WHERE st.from_location = 'branch_warehouse' AND st.to_location = 'floor'
        ORDER BY st.created_at DESC
        LIMIT 30
    """).fetchall()

    return render_template(
        'user/transfer.html',
        categories=categories,
        products=products,
        floor_transfers=floor_transfers
    )


# --- User Inventory ---
@app.route('/user/inventory')
@login_required
def user_inventory():
    date_str = request.args.get('date', datetime.date.today().isoformat())
    return render_inventory_view('user/inventory.html', date_str)


@app.route('/user/inventory/save', methods=['POST'])
@login_required
def user_inventory_save():
    date_str = request.form.get('date')
    json_data = request.form.get('inventory_json')
    return save_inventory_data(date_str, json_data, redirect_url='user_inventory')


# --- User History ---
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
               COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
               COALESCE(MAX(CASE WHEN sl.location = 'floor' THEN sl.quantity END), 0) as floor_stock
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


# ==========================================
# MAIN INITIALIZATION & STARTUP
# ==========================================

if __name__ == '__main__':
    print("=" * 60)
    print("🍜 SEOUL STATION STOCK MANAGEMENT SYSTEM")
    print("=" * 60)
    database.init_db()
    database.seed_data()
    print("Server running on http://127.0.0.1:5000")
    print("Default Admin Login: admin@seoulstation.com | Password: admin123")
    print("=" * 60)
    app.run(host='0.0.0.0', port=5000, debug=True)
