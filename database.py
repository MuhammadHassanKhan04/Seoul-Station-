"""
Seoul Station Stock Management System - Database Module
Handles database initialization, seeding, and connection management.
"""

import sqlite3
import os
import tempfile
from werkzeug.security import generate_password_hash

IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))

if IS_VERCEL:
    DB_PATH = os.path.join(tempfile.gettempdir(), 'seoul_station.db')
else:
    DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seoul_station.db')


def get_db():
    """Returns a sqlite3 connection with Row factory."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_db_ready():
    """Initializes schema and seeds data if database or users table is missing."""
    needs_init = not os.path.exists(DB_PATH)
    if not needs_init:
        try:
            conn = get_db()
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            conn.close()
            if row is None:
                needs_init = True
        except sqlite3.Error:
            needs_init = True

    if needs_init:
        init_db()
        seed_data()


def init_db():
    """Creates all tables if they don't exist."""
    conn = get_db()
    cursor = conn.cursor()

    cursor.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            display_order INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category_id INTEGER NOT NULL,
            low_stock_threshold INTEGER NOT NULL DEFAULT 20,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (category_id) REFERENCES categories(id)
        );

        CREATE TABLE IF NOT EXISTS stock_levels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            location TEXT NOT NULL CHECK(location IN ('main_warehouse', 'branch_warehouse', 'floor')),
            quantity INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(product_id, location),
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS stock_transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            from_location TEXT NOT NULL,
            to_location TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'received', 'not_received')),
            notes TEXT,
            created_by INTEGER NOT NULL,
            received_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            received_at TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id),
            FOREIGN KEY (received_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS stock_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            location TEXT NOT NULL,
            old_quantity INTEGER NOT NULL,
            new_quantity INTEGER NOT NULL,
            reason TEXT,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS daily_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            product_id INTEGER NOT NULL,
            opening_stock INTEGER NOT NULL DEFAULT 0,
            day_received INTEGER NOT NULL DEFAULT 0,
            sold INTEGER NOT NULL DEFAULT 0,
            night_received INTEGER NOT NULL DEFAULT 0,
            closing_stock INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_by INTEGER NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(date, product_id),
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id INTEGER NOT NULL,
            from_user INTEGER NOT NULL,
            to_role TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transfer_id) REFERENCES stock_transfers(id),
            FOREIGN KEY (from_user) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
    """)

    conn.commit()
    conn.close()


def seed_data():
    """Inserts default admin, categories, products, and initial stock levels."""
    conn = get_db()
    cursor = conn.cursor()

    # --- Default Admin ---
    cursor.execute("SELECT id FROM users WHERE email = ?", ('admin@seoulstation.com',))
    if cursor.fetchone() is None:
        cursor.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, ?)",
            (
                'Admin',
                'admin@seoulstation.com',
                generate_password_hash('admin123', method='pbkdf2:sha256'),
                'admin',
                1,
            ),
        )

    # --- Categories ---
    categories = [
        ('Ramen', 1),
        ('Drinks', 2),
        ('Condiments', 3),
        ('Snacks', 4),
    ]
    for name, order in categories:
        cursor.execute(
            "INSERT OR IGNORE INTO categories (name, display_order) VALUES (?, ?)",
            (name, order),
        )

    # Fetch category IDs
    cursor.execute("SELECT id, name FROM categories")
    cat_map = {row[1]: row[0] for row in cursor.fetchall()}

    # --- Products ---
    products = {
        'Ramen': [
            'ROSE CARBONARA', 'CARBONARA', 'CHEESE', 'CREAMY CARBONARA',
            'HABANERO LIME', 'HOT CHICKEN', '2X', '3X', 'JJAJANG',
            'KIMCHI RAMEN', 'QUATTRO CHEESE', 'SAMYANG SPICY',
            'SAMYANG EXTRA SPICY', 'SHIN RAMEN', 'STEW TYPE',
            'HOT POT BROTH', 'HOT POT NOODLE', 'INSTANT NOODLE',
            'HWA RAMEN', 'VOLCANO CHICKEN', 'OTOKI STIRFRY',
            'OTOKI CHEDAR CHEESE', 'OTOKI CHEESE', 'OTOKI JIN SPICY',
            'OTOKI JIN MILD', 'COCONUT BROTH',
        ],
        'Drinks': [
            'BOBA DRINK', 'OKF COFFEE CAN', 'OKF REGULAR COFFEE',
            'OKF LARGE COFFEE', 'OKF SPARKLING DRINK', 'WATER', 'ICE CUPS',
        ],
        'Condiments': [
            'BOLOGNA SLICE', 'BROCCOLI', 'CHILLI OIL', 'CORN DOG ALL CHEESE',
            'CORNDOG CHEESE SAUSAGE', 'CORNS', 'DUMPLINGS', 'EGGS', 'KIMBAP',
            'KIMCHI', 'KOREAN CHICKEN CHILLI', 'MOZZARELLA CRUSH CHEESE',
            'RICE CAKE', 'SAUSAGE', 'SHITAKI MUSHROOMS', 'SLICED CORN',
            'SPRING ONION', 'WHITE CHEESE SLICE', 'YELLOW CHEESE SLICE',
            'SESAME SEEDS', 'OLIVES', 'BEEF SAUSAGE', 'BEEF MORTADELLA',
            'PEPPERONI', 'WHITE MUSHROOMS',
        ],
        'Snacks': [
            'CHOCO LAKE KUNAFA', 'DIAMOND TWIST BISCO',
            'DIAMOND TWIST BONELLO', 'DIAMOND TWIST PISTACIO',
        ],
    }

    locations = ['main_warehouse', 'branch_warehouse', 'floor']

    for category_name, product_list in products.items():
        cat_id = cat_map[category_name]
        for product_name in product_list:
            # Insert product (skip if already exists)
            cursor.execute(
                "SELECT id FROM products WHERE name = ? AND category_id = ?",
                (product_name, cat_id),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "INSERT INTO products (name, category_id, low_stock_threshold, is_active) "
                    "VALUES (?, ?, 20, 1)",
                    (product_name, cat_id),
                )
                product_id = cursor.lastrowid
            else:
                product_id = row[0]

            # Initialize stock_levels at all 3 locations with quantity 0
            for loc in locations:
                cursor.execute(
                    "INSERT OR IGNORE INTO stock_levels (product_id, location, quantity) "
                    "VALUES (?, ?, 0)",
                    (product_id, loc),
                )

    conn.commit()
    conn.close()


if __name__ == '__main__':
    print("Initializing database...")
    init_db()
    print("Seeding data...")
    seed_data()
    print(f"Database ready at: {DB_PATH}")
