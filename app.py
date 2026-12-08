"""
Seoul Station Stock Management System - Main Flask Application
Inventory, dispatch, pricing, expiry tracking, invoices, PDF/email reports, and role-based workflows.
Supports Cloud PostgreSQL (DATABASE_URL) and local SQLite via unified Store abstraction.
"""

import os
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
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(days=30)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = database.IS_VERCEL

DB_PATH = database.DB_PATH


# --- Store & Connection Helpers ---
def get_db():
    if 'db' not in g:
        database.ensure_db_ready()
        g.db = database.get_db()
    return g.db


def get_store():
    if 'store' not in g:
        database.ensure_db_ready()
        g.store = database.get_store(get_db())
    return g.store


@app.teardown_appcontext
def close_db(e=None):
    g.pop('store', None)
    db = g.pop('db', None)
    if db is not None:
        db.close()


def is_ajax():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


@app.after_request
def add_no_cache_headers(response):
    if request.endpoint != 'static':
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# --- Context Processor & Before Request ---
@app.before_request
def load_global_state():
    if request.endpoint in (None, 'static', 'login', 'logout'):
        return

    if 'user_id' in session:
        session.permanent = True
        store = get_store()
        session_email = (session.get('user_email') or '').strip().lower()
        user_exists = store.get_user_by_id(session['user_id'])
        if user_exists and session_email and (user_exists['email'] or '').lower() != session_email:
            user_exists = store.get_user_by_email(session_email)
        if not user_exists and session_email:
            user_exists = store.get_user_by_email(session_email)

        if not user_exists:
            if database.IS_VERCEL and not database.USE_EXTERNAL_DB and session_email:
                user_exists = store.ensure_ephemeral_user(
                    session['user_id'],
                    session.get('user_name', 'Staff'),
                    session_email,
                    session.get('user_role', 'user'),
                )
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

        session['user_id'] = user_exists['id']
        session['user_role'] = user_exists['role']

        if user_exists['role'] == 'admin':
            session['unread_count'] = store.count_unread_admin_alerts()
        elif user_exists['role'] == 'user':
            session['pending_receive_count'] = store.get_pending_transfer_count()


@app.context_processor
def inject_globals():
    if database.USE_POSTGRES:
        active_db_label = 'Cloud PostgreSQL (Synced)'
    elif database.IS_VERCEL:
        active_db_label = 'Vercel /tmp (Temporary)'
    else:
        active_db_label = 'Local SQLite'
    return {
        'now': datetime.datetime.now,
        'today_date': datetime.date.today().isoformat(),
        'is_ephemeral_vercel': database.IS_VERCEL and not database.USE_EXTERNAL_DB,
        'active_db_label': active_db_label,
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
    if 'user_id' in session:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        store = get_store()
        user = store.get_user_by_email(email)

        if user and check_password_hash(user['password_hash'], password):
            if user['is_active'] != 1:
                flash("Your account has been deactivated. Contact Admin.", "danger")
                return render_template('login.html')

            session.permanent = True
            session['user_id'] = user['id']
            session['user_name'] = user['name']
            session['user_email'] = user['email']
            session['user_role'] = user['role']

            store.log_activity(user['id'], 'LOGIN', f"User {user['name']} ({user['role']}) logged in")
            if user['role'] != 'admin':
                role_label = "Warehouse Manager" if user['role'] == 'dispatcher' else "Staff"
                store.create_admin_alert(
                    user['id'],
                    f"{role_label} {user['name']} signed in.",
                    notif_type='activity',
                    commit=True,
                )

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
        store = get_store()
        store.log_activity(user_id, 'LOGOUT', f"User {user_name} logged out")
        if user_role != 'admin':
            store.create_admin_alert(user_id, f"{user_name} signed out.", notif_type='activity', commit=True)

    session.clear()
    flash("You have been signed out safely.", "info")
    return redirect(url_for('login'))


# ==========================================
# ADMIN ROUTES
# ==========================================

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    store = get_store()
    all_products = store.list_products_with_stock()

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]
    total_products = len(all_products)
    total_main_units = sum(p['main_stock'] for p in all_products)
    total_branch_units = sum(p['branch_stock'] for p in all_products)
    total_units = total_main_units + total_branch_units
    pending_transfers_count = store.get_pending_transfer_count()
    expiring_batches = store.get_expiring_batches(days=14, only_undismissed=False)

    categories = store.list_categories()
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
            'total_stock': m + b,
        })

    recent_transfers = store.list_transfers(limit=6)

    return render_template(
        'admin/dashboard.html',
        total_products=total_products,
        total_main_units=total_main_units,
        total_branch_units=total_branch_units,
        total_units=total_units,
        low_stock_items=low_stock_items,
        expiring_batches=expiring_batches,
        pending_transfers_count=pending_transfers_count,
        category_stats=category_stats,
        recent_transfers=recent_transfers,
    )


@app.route('/admin/data/reset', methods=['POST'])
@admin_required
def admin_reset_all_data():
    """Admin-only full operational data wipe (resets stock, batches, transfers, sheets, alerts, logs & prices)."""
    if request.is_json:
        confirm_text = ((request.get_json(silent=True) or {}).get('confirm_text') or '').strip().upper()
    else:
        confirm_text = (request.form.get('confirm_text') or '').strip().upper()

    if confirm_text != 'DELETE':
        msg = "Type DELETE in uppercase to confirm resetting all operational data."
        if is_ajax() or request.is_json:
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_dashboard'))

    get_store().reset_all_operational_data()
    session['unread_count'] = 0
    msg = "All operational stock, expiry batches, transfers, sheets, alerts, and history have been deleted cleanly."
    if is_ajax() or request.is_json:
        return jsonify({'ok': True, 'message': msg}), 200
    flash(msg, "success")
    return redirect(url_for('admin_dashboard'))


# --- User Management (Admin Only - No Hard Deletion) ---
@app.route('/admin/users')
@admin_required
def admin_users():
    store = get_store()
    users = store.list_users()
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

    store = get_store()
    pwd_hash = generate_password_hash(password, method='pbkdf2:sha256')
    ok, msg = store.create_user(name, email, pwd_hash, role, session['user_id'])
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/toggle/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_toggle(user_id):
    if user_id == session.get('user_id'):
        flash("You cannot deactivate your own admin session.", "warning")
        return redirect(url_for('admin_users'))

    store = get_store()
    res = store.toggle_user_active(user_id, actor_id=session['user_id'])
    if res:
        state_str = "activated" if res['is_active'] == 1 else "deactivated"
        flash(f"User '{res['name']}' has been {state_str}.", "info")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/edit/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_edit(user_id):
    new_password = request.form.get('new_password', '')
    new_role = request.form.get('role', '').strip()
    pwd_hash = generate_password_hash(new_password, method='pbkdf2:sha256') if new_password else None
    safe_role = new_role if (new_role in ('admin', 'dispatcher', 'user') and user_id != session.get('user_id')) else None

    get_store().update_user(user_id, new_password_hash=pwd_hash, new_role=safe_role, actor_id=session['user_id'])
    flash("User account updated.", "success")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/delete/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_delete(user_id):
    """Soft-deactivates user so historical records & foreign keys are never deleted."""
    if user_id == session.get('user_id'):
        flash("You cannot deactivate your own admin session.", "warning")
        return redirect(url_for('admin_users'))

    get_store().deactivate_user(user_id, actor_id=session['user_id'])
    flash("User account deactivated (audit history preserved).", "info")
    return redirect(url_for('admin_users'))


@app.route('/admin/users/remove/<int:user_id>', methods=['POST'])
@admin_required
def admin_user_remove(user_id):
    """Deletes unused users directly or removes users with history from active access while keeping records."""
    if user_id == session.get('user_id'):
        flash("You cannot delete your own active admin account.", "warning")
        return redirect(url_for('admin_users'))

    ok, msg = get_store().delete_user_account(user_id, actor_id=session['user_id'])
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_users'))


# --- Product & Main Warehouse Stock Management ---
@app.route('/admin/products')
@admin_required
def admin_products():
    store = get_store()
    category_id = request.args.get('category', type=int)
    low_stock_only = request.args.get('low_stock', type=int)

    categories = store.list_categories()
    products = store.list_products_with_stock(category_id=category_id, low_stock_only=bool(low_stock_only))
    total_count = store.count_active_products()
    expiring_cutoff = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()
    recent_batches = store.list_recent_batches(limit=15)

    return render_template(
        'admin/products.html',
        products=products,
        categories=categories,
        selected_category=category_id,
        low_stock_only=bool(low_stock_only),
        total_count=total_count,
        expiring_cutoff=expiring_cutoff,
        recent_batches=recent_batches,
    )


@app.route('/admin/products/add', methods=['POST'])
@admin_required
def admin_product_add():
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int) or 20
    purchase_price = request.form.get('purchase_price', 0, type=float) or 0.0
    sell_price = request.form.get('sell_price', 0, type=float) or 0.0
    initial_main_stock = max(0, request.form.get('initial_main_stock', 0, type=int) or 0)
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

    store = get_store()
    ok, msg, _ = store.create_product(
        name, category_id, threshold, purchase_price, sell_price,
        initial_main_stock, expiry_date, session['user_id']
    )
    flash(msg, "success" if ok else "warning")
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

    store = get_store()
    ok, msg, info, status = store.add_main_stock_batch(
        product_id, quantity, expiry_date, purchase_price, sell_price, notes, session['user_id']
    )
    if is_ajax():
        if ok:
            return jsonify({'ok': True, 'message': msg, **info}), status
        return jsonify({'ok': False, 'error': msg}), status
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/edit/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_edit(product_id):
    name = request.form.get('name', '').strip().upper()
    category_id = request.form.get('category_id', type=int)
    threshold = request.form.get('low_stock_threshold', 20, type=int) or 20
    purchase_price = max(0.0, request.form.get('purchase_price', 0, type=float) or 0.0)
    sell_price = max(0.0, request.form.get('sell_price', 0, type=float) or 0.0)

    if not name or not category_id:
        flash("Product name and category are required.", "danger")
        return redirect(url_for('admin_products'))

    get_store().update_product(product_id, name, category_id, threshold, purchase_price, sell_price, actor_id=session['user_id'])
    flash(f"Product '{name}' updated.", "success")
    return redirect(url_for('admin_products'))


@app.route('/admin/products/delete/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_delete(product_id):
    get_store().archive_product(product_id, actor_id=session['user_id'])
    flash("Product archived from active catalog (history preserved).", "info")
    return redirect(url_for('admin_products'))


# --- Expiry & Multi-Batch Tracker (Admin Only) ---
@app.route('/admin/expiry')
@admin_required
def admin_expiry():
    store = get_store()
    category_id = request.args.get('category', type=int)
    search = request.args.get('search', '').strip()
    status_filter = request.args.get('status', 'active')
    if status_filter not in ('active', 'main', 'soon', 'all'):
        status_filter = 'active'

    categories = store.list_categories()
    products = store.list_products_with_stock()
    expiry_groups = store.list_expiry_tracker_data(category_id=category_id, search=search, status_filter=status_filter)
    main_batches_map = store.get_main_batches_by_product()
    today_str = datetime.date.today().isoformat()
    soon_cutoff = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()

    return render_template(
        'admin/expiry.html',
        categories=categories,
        products=products,
        expiry_groups=expiry_groups,
        main_batches_map=main_batches_map,
        selected_category=category_id,
        search=search,
        status_filter=status_filter,
        today_str=today_str,
        soon_cutoff=soon_cutoff,
    )


@app.route('/admin/expiry/add', methods=['POST'])
@admin_required
def admin_expiry_add():
    store = get_store()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        product_id = body.get('product_id')
        entries = body.get('entries') or []
        purchase_price = body.get('purchase_price')
        sell_price = body.get('sell_price')
        notes = (body.get('notes') or '').strip()
        assign_existing_only = bool(body.get('assign_existing_only'))
    else:
        product_id = request.form.get('product_id', type=int)
        purchase_price = request.form.get('purchase_price', type=float)
        sell_price = request.form.get('sell_price', type=float)
        notes = request.form.get('notes', '').strip()
        assign_existing_only = request.form.get('assign_existing_only') == '1'
        items_json = request.form.get('entries_json')
        if items_json:
            try:
                entries = json.loads(items_json)
            except Exception:
                entries = []
        else:
            dates = request.form.getlist('expiry_date[]') or request.form.getlist('expiry_date')
            qtys = request.form.getlist('quantity[]') or request.form.getlist('quantity')
            entries = [{'expiry_date': d, 'quantity': q} for d, q in zip(dates, qtys)]

    try:
        product_id = int(product_id or 0)
    except (TypeError, ValueError):
        product_id = 0

    if not product_id:
        msg = "Please select a product."
        if is_ajax() or request.is_json:
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('admin_expiry'))

    ok, msg, info, status = store.add_multiple_expiry_batches(
        product_id, entries, purchase_price, sell_price, notes, session['user_id'],
        assign_existing_only=assign_existing_only,
    )
    if is_ajax() or request.is_json:
        return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'data': info}), status
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_expiry'))


@app.route('/admin/expiry/edit/<int:batch_id>', methods=['POST'])
@admin_required
def admin_expiry_edit(batch_id):
    expiry_date = request.form.get('expiry_date', '').strip()
    main_remaining = request.form.get('main_remaining', type=int)
    notes = request.form.get('notes', '').strip()
    if main_remaining is None:
        flash("Valid Main Warehouse quantity is required.", "danger")
        return redirect(url_for('admin_expiry'))

    ok, msg, _ = get_store().update_expiry_batch(batch_id, expiry_date, main_remaining, notes, session['user_id'])
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_expiry'))


def _handle_transfer_post(store, redirect_endpoint):
    """Shared single-item & unlimited multi-item dispatch handler for Admin & Dispatcher."""
    actor_id = session['user_id']
    actor_name = session.get('user_name', 'Admin')
    actor_role = session.get('user_role', 'admin')

    payload = request.get_json(silent=True) if request.is_json else None
    items = None
    notes = ''
    if payload is not None:
        items = payload.get('items')
        notes = (payload.get('notes') or '').strip()
    elif request.form.get('items_json'):
        try:
            items = json.loads(request.form.get('items_json', '[]'))
        except Exception:
            items = []
        notes = request.form.get('notes', '').strip()

    if items is not None:
        ok, msg, info = store.execute_multi_dispatch(items, notes, actor_id, actor_name, actor_role)
        if is_ajax() or request.is_json:
            return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'data': info}), (200 if ok else 400)
        flash(msg, "success" if ok else "danger")
        return redirect(url_for(redirect_endpoint))

    product_id = request.form.get('product_id', type=int)
    quantity = request.form.get('quantity', type=int)
    batch_id = request.form.get('batch_id', type=int)
    notes = request.form.get('notes', '').strip()

    if not product_id or not quantity or quantity <= 0:
        msg = "Please select a product and enter a valid positive quantity."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for(redirect_endpoint))

    ok, msg, info = store.execute_main_to_branch_dispatch(
        product_id, quantity, notes, actor_id, actor_name, actor_role, batch_id=batch_id
    )
    if is_ajax():
        return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'data': info}), (200 if ok else 400)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for(redirect_endpoint))


# --- Dispatch (Admin & Dispatcher: Main Warehouse -> Branch Warehouse ONLY) ---
@app.route('/admin/transfer', methods=['GET', 'POST'])
@admin_required
def admin_transfer():
    store = get_store()

    if request.method == 'POST':
        return _handle_transfer_post(store, 'admin_transfer')

    categories = store.list_categories()
    products = store.list_products_with_stock()
    transfers = store.list_transfers(limit=60)
    main_batches_map = store.get_main_batches_by_product()

    return render_template(
        'admin/transfer.html',
        categories=categories,
        products=products,
        transfers=transfers,
        main_batches_map=main_batches_map,
        main_batches_json=json.dumps(main_batches_map),
    )


# --- Admin Daily Inventory ---
@app.route('/admin/inventory')
@admin_required
def admin_inventory():
    date_str = request.args.get('date', datetime.date.today().isoformat())
    store = get_store()
    categories = store.list_categories()
    products, inventory_data = store.get_inventory_view_rows(date_str)
    return render_template(
        'admin/inventory.html',
        categories=categories,
        products=products,
        inventory_data=inventory_data,
        selected_date=date_str,
    )


@app.route('/admin/inventory/save', methods=['POST'])
@admin_required
def admin_inventory_save():
    date_str = request.form.get('date')
    json_data = request.form.get('inventory_json')

    if not date_str or not json_data:
        if is_ajax():
            return jsonify({'ok': False, 'error': 'Invalid inventory payload.'}), 400
        flash("Invalid inventory payload.", "danger")
        return redirect(url_for('admin_inventory', date=date_str))

    try:
        items = json.loads(json_data)
    except Exception as e:
        if is_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        flash(f"Error parsing inventory data: {str(e)}", "danger")
        return redirect(url_for('admin_inventory', date=date_str))

    ok, msg = get_store().save_admin_daily_inventory(
        date_str, items, session.get('user_id', 1), session.get('user_role', 'admin'), session.get('user_name', 'Admin')
    )
    if is_ajax():
        return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg}), (200 if ok else 400)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('admin_inventory', date=date_str))


# --- Stock Corrections (Admin Only) ---
@app.route('/admin/corrections', methods=['GET', 'POST'])
@admin_required
def admin_corrections():
    store = get_store()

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

        prod_name, old_qty = store.apply_stock_correction(product_id, location, new_quantity, reason, session['user_id'])
        flash(f"Correction applied for {prod_name}: adjusted from {old_qty} to {new_quantity}.", "success")
        return redirect(url_for('admin_corrections'))

    categories = store.list_categories()
    products = store.list_products_with_stock()
    corrections = store.list_corrections(limit=50)

    return render_template(
        'admin/corrections.html',
        categories=categories,
        products=products,
        corrections=corrections,
    )


# --- System History + PDF + Email Reports (Admin Only, All PDF) ---
@app.route('/admin/history')
@admin_required
def admin_history():
    store = get_store()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    categories = store.list_categories()
    inventory_records, transfer_records, correction_records, batch_records, short_items = store.query_history_data(
        from_date, to_date, category_id
    )
    activity_records = store.list_activity_log(limit=1000)
    closed_sheets = store.list_closed_sheets(limit=200)
    smtp_cfg = store.get_smtp_config()

    return render_template(
        'admin/history.html',
        categories=categories,
        inventory_records=inventory_records,
        transfer_records=transfer_records,
        correction_records=correction_records,
        batch_records=batch_records,
        short_items=short_items,
        activity_records=activity_records,
        closed_sheets=closed_sheets,
        from_date=from_date,
        to_date=to_date,
        selected_category=category_id,
        smtp_cfg=smtp_cfg,
    )


@app.route('/admin/history/pdf')
@admin_required
def admin_history_pdf():
    store = get_store()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)
    download = request.args.get('download', type=int)

    cat_label = store.get_category_name(category_id) if category_id else 'All'
    inventory_records, transfer_records, correction_records, _, short_items = store.query_history_data(
        from_date, to_date, category_id
    )
    activity_records = store.list_activity_log(limit=1000)
    pdf_bytes = pdf_utils.build_history_pdf(
        from_date, to_date, cat_label, short_items, inventory_records, transfer_records, correction_records, activity_records
    )

    disp = 'attachment' if download else 'inline'
    filename = f"seoul_station_history_{datetime.date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'{disp}; filename={filename}'},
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

    store = get_store()
    cat_label = store.get_category_name(category_id) if category_id else 'All'
    inventory_records, transfer_records, correction_records, _, short_items = store.query_history_data(
        from_date, to_date, category_id
    )
    activity_records = store.list_activity_log(limit=1000)
    pdf_bytes = pdf_utils.build_history_pdf(
        from_date, to_date, cat_label, short_items, inventory_records, transfer_records, correction_records, activity_records
    )
    filename = f"seoul_station_report_{datetime.date.today().isoformat()}.pdf"
    smtp_cfg = store.get_smtp_config()

    try:
        pdf_utils.send_pdf_email(to_email, subject, message_body, pdf_bytes, filename, smtp_cfg)
        store.log_activity(session['user_id'], 'EMAIL_REPORT', f"Emailed history PDF report to {to_email}")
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
    fields = {k: request.form.get(k, '').strip() for k in ('smtp_host', 'smtp_port', 'smtp_user', 'smtp_pass', 'smtp_from')}
    get_store().save_smtp_config(fields)
    if is_ajax():
        return jsonify({'ok': True, 'message': 'Email SMTP settings saved.'})
    flash("Email SMTP settings saved.", "success")
    return redirect(url_for('admin_history'))


@app.route('/admin/export/<dataset>')
@app.route('/admin/export/pdf/<dataset>')
@admin_required
def admin_export_pdf(dataset):
    """Exports any dataset exclusively as a formatted PDF (no CSV)."""
    store = get_store()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)
    view_inline = request.args.get('view', type=int)

    cat_label = store.get_category_name(category_id) if category_id else 'All'
    inventory_records, transfer_records, correction_records, batch_records, short_items = store.query_history_data(
        from_date, to_date, category_id
    )
    products_list = store.list_products_with_stock(category_id=category_id) if dataset == 'products' else []
    activity_records = store.list_activity_log(limit=1000) if dataset in ('all', 'activity') else None
    alerts_records = store.list_admin_notifications(limit=1000) if dataset == 'alerts' else None

    pdf_bytes = pdf_utils.build_dataset_pdf(
        dataset, from_date, to_date, cat_label,
        short_items, inventory_records, transfer_records, correction_records,
        batch_records, products_list, activity_records, alerts_records,
    )
    disp = 'inline' if view_inline else 'attachment'
    filename = f"seoul_station_{dataset}_{datetime.date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'{disp}; filename={filename}'},
    )


@app.route('/stock/pdf')
@login_required
def export_stock_pdf():
    """Allows any signed-in staff, warehouse manager, or admin to download live Stock PDF."""
    store = get_store()
    category_id = request.args.get('category', type=int)
    view_inline = request.args.get('view', type=int)
    cat_label = store.get_category_name(category_id) if category_id else 'All'
    products_list = store.list_products_with_stock(category_id=category_id)
    pdf_bytes = pdf_utils.build_dataset_pdf(
        'products', '', '', cat_label,
        [], [], [], [], [], products_list,
    )
    disp = 'inline' if view_inline else 'attachment'
    filename = f"seoul_station_stock_{datetime.date.today().isoformat()}.pdf"
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'{disp}; filename={filename}'},
    )


# --- Invoices (Transfer, Stock-In Batch, & Combined Multi-Dispatch Group) ---
def _resolve_invoice_payload(store, inv_type, record_id):
    if inv_type not in ('transfer', 'batch', 'group'):
        return None, "Invalid invoice type."
    if inv_type == 'batch' and session.get('user_role') != 'admin':
        return None, "Unauthorized."
    if inv_type == 'group':
        payload = store.get_invoice_payload('group', str(record_id))
    else:
        try:
            rec_int = int(record_id)
        except (TypeError, ValueError):
            return None, "Invoice not found."
        payload = store.get_invoice_payload(inv_type, rec_int)
    if not payload:
        return None, "Invoice not found."
    return payload, None


@app.route('/invoice/<inv_type>/<record_id>')
@dispatcher_or_admin_required
def view_invoice(inv_type, record_id):
    payload, err = _resolve_invoice_payload(get_store(), inv_type, record_id)
    if err:
        flash(err, "danger")
        return redirect(url_for('dashboard'))
    return render_template('invoice.html', inv=payload)


@app.route('/invoice/<inv_type>/<record_id>/pdf')
@dispatcher_or_admin_required
def download_invoice_pdf(inv_type, record_id):
    payload, err = _resolve_invoice_payload(get_store(), inv_type, record_id)
    if err:
        flash(err, "danger")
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
        headers={'Content-Disposition': f"{disp}; filename={payload['invoice_number']}.pdf"},
    )


@app.route('/admin/invoice/<inv_type>/<record_id>/email', methods=['POST'])
@admin_required
def email_invoice_pdf(inv_type, record_id):
    to_email = request.form.get('to_email', '').strip()
    if not to_email or '@' not in to_email:
        msg = "Please enter a valid recipient email."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "danger")
        return redirect(url_for('view_invoice', inv_type=inv_type, record_id=record_id))

    store = get_store()
    payload, err = _resolve_invoice_payload(store, inv_type, record_id)
    if err or not payload:
        msg = err or "Invoice not found."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 404
        flash(msg, "danger")
        return redirect(url_for('admin_dashboard'))

    pdf_bytes = pdf_utils.build_invoice_pdf(
        payload['title'], payload['invoice_number'], payload['meta'],
        payload['items'], payload['total_purchase'], payload['total_sell'],
    )
    smtp_cfg = store.get_smtp_config()
    try:
        pdf_utils.send_pdf_email(
            to_email,
            f"Invoice {payload['invoice_number']} - {payload['title']}",
            f"Please find attached {payload['title']} ({payload['invoice_number']}).",
            pdf_bytes,
            f"{payload['invoice_number']}.pdf",
            smtp_cfg,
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
    store = get_store()
    notifications = store.list_admin_notifications(limit=1000)
    expiring_batches = store.get_expiring_batches(days=14, only_undismissed=False)
    activity_logs = store.list_activity_log(limit=1000)
    unread_notifications = [n for n in notifications if n['is_read'] == 0]
    saved_notifications = notifications
    unread_expiring_batches = [b for b in expiring_batches if b['is_alert_dismissed'] == 0]
    dismissed_expiring_batches = [b for b in expiring_batches if b['is_alert_dismissed'] == 1]
    unread_count = len(unread_notifications) + len(unread_expiring_batches)

    closed_sheets = store.list_closed_sheets(limit=200)

    return render_template(
        'admin/notifications.html',
        notifications=notifications,
        unread_notifications=unread_notifications,
        saved_notifications=saved_notifications,
        expiring_batches=expiring_batches,
        unread_expiring_batches=unread_expiring_batches,
        dismissed_expiring_batches=dismissed_expiring_batches,
        activity_logs=activity_logs,
        closed_sheets=closed_sheets,
        unread_count=unread_count,
    )


@app.route('/admin/notifications/batch/<int:batch_id>/dismiss', methods=['POST'])
@admin_required
def admin_dismiss_expiry_alert(batch_id):
    store = get_store()
    store.dismiss_batch_expiry_alert(batch_id)
    unread_count = store.count_unread_admin_alerts()
    if is_ajax():
        return jsonify({'ok': True, 'unread_count': unread_count})
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/<int:notif_id>/read', methods=['POST'])
@admin_required
def admin_notification_read(notif_id):
    store = get_store()
    store.mark_notification_read(notif_id)
    unread_count = store.count_unread_admin_alerts()
    if is_ajax():
        return jsonify({'ok': True, 'unread_count': unread_count})
    return redirect(url_for('admin_notifications'))


@app.route('/admin/notifications/read-all', methods=['POST'])
@admin_required
def admin_notifications_read_all():
    get_store().mark_all_admin_notifications_read()
    if is_ajax():
        return jsonify({'ok': True, 'unread_count': 0, 'message': 'All unread alerts marked as read and archived in Saved Alerts.'})
    flash("All unread alerts marked as read and saved permanently in Saved Alerts Archive.", "info")
    return redirect(url_for('admin_notifications'))


# ==========================================
# WAREHOUSE MANAGER / DISPATCHER ROUTES
# ==========================================

@app.route('/dispatcher/dashboard')
@dispatcher_or_admin_required
def dispatcher_dashboard():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_dashboard'))

    store = get_store()
    products = store.list_products_with_stock()
    categories = store.list_categories()
    total_main = sum(p['main_stock'] for p in products)
    total_branch = sum(p['branch_stock'] for p in products)
    low_branch = [p for p in products if p['branch_stock'] <= p['low_stock_threshold']]
    recent_transfers = store.list_transfers(limit=25)

    return render_template(
        'dispatcher/dashboard.html',
        products=products,
        categories=categories,
        total_main=total_main,
        total_branch=total_branch,
        low_branch=low_branch,
        recent_transfers=recent_transfers,
    )


@app.route('/dispatcher/transfer', methods=['GET', 'POST'])
@dispatcher_or_admin_required
def dispatcher_transfer():
    if session.get('user_role') == 'admin':
        return redirect(url_for('admin_transfer'))

    store = get_store()
    if request.method == 'POST':
        return _handle_transfer_post(store, 'dispatcher_transfer')

    categories = store.list_categories()
    products = store.list_products_with_stock()
    transfers = store.list_transfers(limit=60)
    main_batches_map = store.get_main_batches_by_product()

    return render_template(
        'dispatcher/transfer.html',
        categories=categories,
        products=products,
        transfers=transfers,
        main_batches_map=main_batches_map,
        main_batches_json=json.dumps(main_batches_map),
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

    today_str = datetime.date.today().isoformat()
    store = get_store()
    all_products, stock_rows, pending_transfers, categories, total_sold_today = store.get_user_dashboard_data(today_str)
    latest_closed_sheet = store.get_latest_closed_sheet()

    low_stock_items = [p for p in all_products if p['branch_stock'] <= p['low_stock_threshold']]
    total_branch_stock = sum(p['branch_stock'] for p in all_products)

    category_stats = []
    for cat in categories:
        cat_prods = [p for p in all_products if p['category_id'] == cat['id']]
        b = sum(p['branch_stock'] for p in cat_prods)
        category_stats.append({
            'id': cat['id'],
            'name': cat['name'],
            'product_count': len(cat_prods),
            'branch_stock': b,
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
        latest_closed_sheet=latest_closed_sheet,
        today_str=today_str,
    )


@app.route('/user/stock-in-hand')
@login_required
def user_stock_in_hand():
    role = session.get('user_role')
    if role == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))

    today_str = datetime.date.today().isoformat()
    category_id = request.args.get('category', type=int)
    search = request.args.get('search', '').strip()
    filter_mode = request.args.get('filter', 'in_hand')
    if filter_mode not in ('in_hand', 'soon', 'low_stock', 'all'):
        filter_mode = 'in_hand'

    data = get_store().get_user_stock_in_hand_data(
        today_str, category_id=category_id, search=search, filter_mode=filter_mode
    )
    return render_template(
        'user/stock_in_hand.html',
        items=data['items'],
        categories=data['categories'],
        summary=data['summary'],
        selected_category=category_id,
        search=search,
        filter_mode=filter_mode,
        today_str=today_str,
    )


@app.route('/user/sold/save', methods=['POST'])
@login_required
def user_save_sold():
    """Staff saves Sold units or closes full Day Sheet (auto carry-over to next day Opening + Admin alert)."""
    if session.get('user_role') != 'user':
        return jsonify({'ok': False, 'error': 'Staff only'}), 403

    today_str = datetime.date.today().isoformat()
    payload = request.get_json(silent=True)
    if payload and 'items' in payload:
        items = payload['items']
        close_day = bool(payload.get('close_day'))
    else:
        raw = request.form.get('sold_json', '[]')
        close_day = request.form.get('close_day') == '1'
        try:
            items = json.loads(raw)
        except Exception:
            items = []

    if not items and not close_day:
        msg = "No sold entries submitted."
        if is_ajax():
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, "warning")
        return redirect(url_for('user_dashboard'))

    ok, msg, extra, status = get_store().save_staff_sold(
        today_str, items, session['user_id'], session.get('user_name', 'Staff'), close_day=close_day
    )
    if is_ajax():
        if ok:
            if isinstance(extra, dict) and extra.get('closed'):
                sid = extra['sheet_id']
                return jsonify({
                    'ok': True,
                    'message': msg,
                    'closed': True,
                    'sheet_id': sid,
                    'sheet_pdf_url': url_for('download_closed_sheet_pdf', sheet_id=sid, download=1),
                    'view_sheet_url': url_for('view_closed_sheet', sheet_id=sid),
                    'updated': extra.get('updated', []),
                }), status
            return jsonify({'ok': True, 'message': msg, 'updated': extra}), status
        return jsonify({'ok': False, 'error': msg}), status
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('user_dashboard'))


@app.route('/user/sheet/close', methods=['POST'])
@login_required
def user_close_day_sheet():
    """Explicit Day Close endpoint: snapshots closed sheet, shares with Admin alerts, rolls Closing into Opening."""
    if session.get('user_role') != 'user':
        return jsonify({'ok': False, 'error': 'Staff only'}), 403
    today_str = datetime.date.today().isoformat()
    payload = request.get_json(silent=True) or {}
    items = payload.get('items', [])
    ok, msg, extra, status = get_store().save_staff_sold(
        today_str, items, session['user_id'], session.get('user_name', 'Staff'), close_day=True
    )
    if is_ajax():
        if ok:
            sid = extra['sheet_id']
            return jsonify({
                'ok': True,
                'message': msg,
                'closed': True,
                'sheet_id': sid,
                'sheet_pdf_url': url_for('download_closed_sheet_pdf', sheet_id=sid, download=1),
                'view_sheet_url': url_for('view_closed_sheet', sheet_id=sid),
                'updated': extra.get('updated', []),
            }), status
        return jsonify({'ok': False, 'error': msg}), status
    flash(msg, "success" if ok else "danger")
    return redirect(url_for('user_dashboard'))


@app.route('/user/sheet/pdf')
@login_required
def download_current_sheet_pdf():
    """Downloads the active Branch Daily Stock & Sales Sheet PDF with all numbers."""
    today_str = datetime.date.today().isoformat()
    _, stock_rows, _, _, _ = get_store().get_user_dashboard_data(today_str)
    pdf_bytes = pdf_utils.build_daily_sheet_pdf(
        today_str, session.get('user_name', 'Branch Staff'), stock_rows, sheet_id=None
    )
    disp = 'inline' if request.args.get('view', type=int) else 'attachment'
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'{disp}; filename=branch_sheet_{today_str}.pdf'},
    )


@app.route('/sheet/<int:sheet_id>')
@login_required
def view_closed_sheet(sheet_id):
    sheet = get_store().get_closed_sheet(sheet_id)
    if not sheet:
        flash("Daily sheet not found.", "danger")
        return redirect(url_for('dashboard'))
    return render_template('sheet_view.html', sheet=sheet)


@app.route('/sheet/pdf/<int:sheet_id>')
@login_required
def download_closed_sheet_pdf(sheet_id):
    sheet = get_store().get_closed_sheet(sheet_id)
    if not sheet:
        flash("Daily sheet not found.", "danger")
        return redirect(url_for('dashboard'))
    pdf_bytes = pdf_utils.build_daily_sheet_pdf(
        sheet['sheet_date'], sheet['staff_name'], sheet['items'], sheet_id=sheet['id']
    )
    disp = 'attachment' if request.args.get('download', type=int) else 'inline'
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f"{disp}; filename=daily_sheet_{sheet['id']}_{sheet['sheet_date']}.pdf"},
    )


@app.route('/user/short-alert/<int:product_id>', methods=['POST'])
@login_required
def user_short_alert(product_id):
    """Staff sends a Short Stock alert to Admin; alert includes exact current Branch stock on hand."""
    if request.is_json:
        note = (request.get_json(silent=True) or {}).get('note', '').strip()
    else:
        note = request.form.get('note', '').strip()

    ok, reply_msg, branch_qty, status = get_store().send_staff_short_alert(
        product_id, note, session['user_id'], session.get('user_name', 'Staff')
    )
    if is_ajax():
        if ok:
            return jsonify({'ok': True, 'message': reply_msg, 'branch_stock': branch_qty}), status
        return jsonify({'ok': False, 'error': reply_msg}), status
    flash(reply_msg, "success" if ok else "danger")
    return redirect(url_for('user_dashboard'))


# --- Receive Stock & Acknowledge / Report Not Received ---
@app.route('/user/receive')
@login_required
def receive_stock():
    if session.get('user_role') == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))

    store = get_store()
    pending_transfers = store.list_transfers(limit=100, to_location='branch_warehouse', statuses=['pending'])
    past_transfers = store.list_transfers(limit=50, to_location='branch_warehouse', statuses=['received', 'not_received'])

    return render_template(
        'user/receive.html',
        pending_transfers=pending_transfers,
        past_transfers=past_transfers,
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

    is_ephemeral = database.IS_VERCEL and not database.USE_EXTERNAL_DB
    ok, msg, extra, status = get_store().confirm_transfer_receive(
        transfer_id, action, notes,
        session['user_id'], session.get('user_name', 'Staff'),
        is_ephemeral_vercel=is_ephemeral,
    )
    if is_ajax():
        if ok:
            return jsonify({'ok': True, 'message': msg, **(extra or {})}), status
        return jsonify({'ok': False, 'error': msg}), status

    flash(msg, "success" if (ok and action == 'received') else ("warning" if ok else "danger"))
    return redirect(url_for('receive_stock'))


@app.route('/user/receive/all', methods=['POST'])
@login_required
def receive_all_pending():
    if session.get('user_role') == 'dispatcher':
        return redirect(url_for('dispatcher_dashboard'))
    ok, msg, count = get_store().confirm_all_pending_transfers(
        session['user_id'], session.get('user_name', 'Staff')
    )
    if is_ajax():
        return jsonify({'ok': ok, 'message': msg, 'error': None if ok else msg, 'confirmed': count}), (200 if ok else 400)
    flash(msg, "success" if ok else "info")
    return redirect(url_for('receive_stock'))


# --- User History (Read-Only Deliveries & Sales History) ---
@app.route('/user/history')
@login_required
def user_history():
    store = get_store()
    from_date = request.args.get('from_date', '')
    to_date = request.args.get('to_date', '')
    category_id = request.args.get('category', type=int)

    categories = store.list_categories()
    inventory_records, transfer_records = store.query_user_history(from_date, to_date, category_id)
    closed_sheets = store.list_closed_sheets(limit=50)

    return render_template(
        'user/history.html',
        categories=categories,
        inventory_records=inventory_records,
        transfer_records=transfer_records,
        closed_sheets=closed_sheets,
        from_date=from_date,
        to_date=to_date,
        selected_category=category_id,
    )


# --- REST API for real-time stock, transfers, dashboard & alerts ---
@app.route('/api/stock-data')
@login_required
def api_stock_data():
    store = get_store()
    products = store.list_products_with_stock()
    batches_map = store.get_main_batches_by_product()
    payload = []
    for p in products:
        d = dict(p)
        d['main_batches'] = batches_map.get(p['id'], [])
        payload.append(d)
    return jsonify(payload)


@app.route('/api/pending-transfers')
@login_required
def api_pending_transfers():
    rows = get_store().list_transfers(limit=100, to_location='branch_warehouse', statuses=['pending'])
    return jsonify([dict(r) for r in rows])


@app.route('/api/transfers')
@dispatcher_or_admin_required
def api_transfers():
    rows = get_store().list_transfers(limit=50)
    return jsonify([dict(r) for r in rows])


@app.route('/api/dashboard-summary')
@admin_required
def api_dashboard_summary():
    store = get_store()
    all_products = store.list_products_with_stock()
    total_main = sum(p['main_stock'] for p in all_products)
    total_branch = sum(p['branch_stock'] for p in all_products)
    low_cnt = sum(1 for p in all_products if p['branch_stock'] <= p['low_stock_threshold'])
    exp_cnt = len(store.get_expiring_batches(days=14, only_undismissed=False))
    pend_cnt = store.get_pending_transfer_count()
    return jsonify({
        'total_products': len(all_products),
        'total_main_units': total_main,
        'total_branch_units': total_branch,
        'total_units': total_main + total_branch,
        'low_stock_count': low_cnt,
        'expiring_count': exp_cnt,
        'pending_transfers_count': pend_cnt,
    })


@app.route('/api/live-status')
@login_required
def api_live_status():
    """Lightweight polling endpoint for real-time cross-browser updates."""
    return jsonify(get_store().get_live_status(session.get('user_role')))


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
    print(f"Backend: {'Cloud PostgreSQL' if database.USE_POSTGRES else 'Local SQLite'}")
    print("Server running on http://127.0.0.1:5000")
    print("Default Admin Login: admin@seoulstation.com | Password: admin123")
    print("=" * 60)
    app.run(host='0.0.0.0', port=5000, debug=True)
