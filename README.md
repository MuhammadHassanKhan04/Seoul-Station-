# 🍜 Seoul Station - Stock Management System

An inventory & stock management system built specifically for **Seoul Station** (Korean Food Brand).

---

## 🚀 Quick Start

### Method 1: Easy Batch Runner (Double-Click)
Simply double-click `run.bat` in this folder. It will:
1. Verify Python & create virtual environment
2. Install dependencies (`Flask`, `Werkzeug`)
3. Launch the server on `http://127.0.0.1:5000`

### Method 2: Manual Terminal Run
```powershell
python -m pip install -r requirements.txt
python app.py
```
Open your browser and navigate to: **[http://127.0.0.1:5000](http://127.0.0.1:5000)**

---

## 🔐 Default Admin Login Credentials
- **Email:** `admin@seoulstation.com`
- **Password:** `admin123`

*(You can change your password anytime or create new staff users inside the Admin Portal)*

---

## 🛡️ Secret Admin vs Staff Access Control
1. **Admin Control:** Only the Admin can create new staff accounts (Name, Email, Password).
2. **Hidden & Secret Admin Portal:** Regular staff accounts ONLY see the Staff/Floor interface (`/user/dashboard`, `/user/receive`, `/user/inventory`, `/user/history`). All Admin links and URLs (`/admin/*`) are completely secret, hidden, and protected. If any unauthorized user attempts to open an admin link, they are automatically blocked and redirected.

---

## 📦 Stock Flow & Hierarchy
Stock is managed **in individual units / pieces (NOT cartons)** across 3 stages:
1. **Main Warehouse** (Central storage)
2. **Branch Warehouse** (Store branch stock)
3. **Floor** (Shop floor active display/serving stock)

### 🚚 Dispatches & Receipt Acknowledgements:
- When Admin transfers stock from **Main Warehouse &rarr; Branch Warehouse**, a prominent notification/popup banner appears on the Staff dashboard.
- Staff can click:
  - **✅ Received:** Stock is verified and immediately added into the Branch Warehouse inventory.
  - **❌ Not Received:** Staff can write a reason/message (e.g. *"Damaged box"*, *"Driver did not deliver"*). An instant alert notification is sent to the Admin, and stock is protected.

---

## 📋 Daily & Night Floor Inventory
- **Formula:** 
  $$\text{Closing Stock} = \text{Opening Stock} + \text{Day Received} - \text{Sold} + \text{Night Received}$$
- **Automatic Rollover:** Today's Closing Stock automatically rolls over as tomorrow's Opening Stock!
- **Real-Time Auto-Calculation:** Numbers update dynamically as you type on the screen.
- **Low Stock Warning:** Any item with $\le 20$ units is immediately highlighted with red alert badges on both Admin and User dashboards.

---

## 🛠️ Stock Corrections (Mistake Fixing)
If a counting mistake or breakage happens at any location (**Main Warehouse**, **Branch Warehouse**, or **Floor**):
- Admin can open **Corrections**, pick the product and location, view the recorded stock, and enter the corrected number.
- A mandatory **Reason** field ensures full audit accountability.

---

## 🍲 Categorized Product Catalog
All 62 Seoul Station products are pre-seeded into their respective categories:
1. **🍜 Ramen (26 Products):** ROSE CARBONARA, CARBONARA, CHEESE, CREAMY CARBONARA, HABANERO LIME, HOT CHICKEN, 2X, 3X, JJAJANG, KIMCHI RAMEN, QUATTRO CHEESE, SAMYANG SPICY, SAMYANG EXTRA SPICY, SHIN RAMEN, STEW TYPE, HOT POT BROTH, HOT POT NOODLE, INSTANT NOODLE, HWA RAMEN, VOLCANO CHICKEN, OTOKI STIRFRY, OTOKI CHEDAR CHEESE, OTOKI CHEESE, OTOKI JIN SPICY, OTOKI JIN MILD, COCONUT BROTH.
2. **🧋 Drinks (7 Products):** BOBA DRINK, OKF COFFEE CAN, OKF REGULAR COFFEE, OKF LARGE COFFEE, OKF SPARKLING DRINK, WATER, ICE CUPS.
3. **🥚 Condiments & Toppings (25 Products):** BOLOGNA SLICE, BROCCOLI, CHILLI OIL, CORN DOG ALL CHEESE, CORNDOG CHEESE SAUSAGE, CORNS, DUMPLINGS, EGGS, KIMBAP, KIMCHI, KOREAN CHICKEN CHILLI, MOZZARELLA CRUSH CHEESE, RICE CAKE, SAUSAGE, SHITAKI MUSHROOMS, SLICED CORN, SPRING ONION, WHITE CHEESE SLICE, YELLOW CHEESE SLICE, SESAME SEEDS, OLIVES, BEEF SAUSAGE, BEEF MORTADELLA, PEPPERONI, WHITE MUSHROOMS.
4. **🍪 Snacks & Desserts (4 Products):** CHOCO LAKE KUNAFA, DIAMOND TWIST BISCO, DIAMOND TWIST BONELLO, DIAMOND TWIST PISTACIO.

*(Admin can add new products anytime with custom categories and low-stock limits).*

---

## 📊 Permanent History & Auditing
All past inventories, delivery dispatches, and corrections are permanently stored in SQLite database (`seoul_station.db`) with date-range and category filters.
