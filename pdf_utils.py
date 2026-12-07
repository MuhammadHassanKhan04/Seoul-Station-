"""
Seoul Station Stock Management - PDF Reports, Invoices & Email Utilities
"""

import io
import smtplib
from email.message import EmailMessage
from fpdf import FPDF


def _rget(row, key, default=None):
    """Safely reads a column from sqlite3.Row, FlexRow, or dict."""
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        val = row[key]
        return default if val is None else val
    except (KeyError, IndexError):
        return default


def _clean(val):
    """Sanitizes text to latin-1 safe characters for built-in PDF Helvetica font."""
    s = str(val if val is not None else '-')
    replacements = {
        '\u2192': '->',
        '\u2014': '-',
        '\u2013': '-',
        '\u00d7': 'x',
        '\u2264': '<=',
        '\u2265': '>=',
        '\u2022': '*',
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return s.encode('latin-1', 'replace').decode('latin-1')


class StationPDF(FPDF):
    def __init__(self, doc_title, subtitle='', show_brand=True):
        super().__init__()
        self.doc_title = _clean(doc_title)
        self.subtitle = _clean(subtitle)
        self.show_brand = show_brand
        self.set_auto_page_break(auto=True, margin=15)

    def header(self):
        if self.show_brand:
            self.set_fill_color(15, 23, 42)  # #0F172A
            self.set_text_color(255, 255, 255)
            self.set_font('Helvetica', 'B', 11)
            self.cell(10, 8, 'SS', border=0, align='C', fill=True)
            self.set_text_color(15, 23, 42)
            self.set_font('Helvetica', 'B', 14)
            self.cell(0, 8, f'  SEOUL STATION - {self.doc_title}', ln=True)
        else:
            self.set_text_color(15, 23, 42)
            self.set_font('Helvetica', 'B', 14)
            self.cell(0, 8, self.doc_title, ln=True)
        if self.subtitle:
            self.set_font('Helvetica', '', 9)
            self.set_text_color(100, 116, 139)
            self.cell(0, 5, self.subtitle, ln=True)
        self.set_draw_color(37, 99, 235)  # #2563EB blue rule
        self.set_line_width(0.5)
        self.line(10, self.get_y() + 2, 200, self.get_y() + 2)
        self.ln(6)

    def footer(self):
        self.set_y(-12)
        self.set_font('Helvetica', '', 8)
        self.set_text_color(100, 116, 139)
        label = 'Seoul Station Inventory System' if self.show_brand else 'Stock Delivery & Sales Document'
        self.cell(0, 6, f'{label}  |  Page {self.page_no()}', align='C')


def build_invoice_pdf(title, invoice_number, meta_pairs, items, total_purchase=0, total_sell=0):
    """Generates a clean PDF invoice (sell price only, no brand name) and returns bytes."""
    pdf = StationPDF(title, f'Invoice #: {invoice_number}', show_brand=False)
    pdf.add_page()

    # Meta info grid
    pdf.set_font('Helvetica', '', 9.5)
    pdf.set_text_color(15, 23, 42)
    for label, val in meta_pairs:
        pdf.set_font('Helvetica', 'B', 9.5)
        pdf.cell(42, 6, _clean(label) + ':', border=0)
        pdf.set_font('Helvetica', '', 9.5)
        pdf.cell(0, 6, _clean(val), ln=True)
    pdf.ln(4)

    # Table Header (Sell Price only, with Expiry Batch if present)
    pdf.set_fill_color(241, 245, 249)
    pdf.set_text_color(15, 23, 42)
    pdf.set_font('Helvetica', 'B', 8.5)
    has_exp = any(_rget(it, 'expiry_summary', '-') not in ('-', '', None) for it in items)
    if has_exp:
        widths = [54, 28, 36, 16, 26, 30]
        headers = ['Product', 'Category', 'Expiry Batch', 'Qty', 'Sell/pc', 'Total Sell']
        num_start_idx = 3
    else:
        widths = [72, 34, 20, 30, 34]
        headers = ['Product', 'Category', 'Qty', 'Sell/pc', 'Total Sell']
        num_start_idx = 2
    for i, (w, h) in enumerate(zip(widths, headers)):
        align = 'R' if i >= num_start_idx else 'L'
        pdf.cell(w, 7, h, border=1, align=align, fill=True)
    pdf.ln()

    # Line items
    pdf.set_font('Helvetica', '', 8.5)
    for it in items:
        if has_exp:
            row_vals = [
                _clean(it['name'])[:30],
                _clean(it['category'])[:16],
                _clean(_rget(it, 'expiry_summary', '-'))[:22],
                str(it['quantity']),
                f"{it['sell_price']:.2f}",
                f"{it['line_sell']:.2f}",
            ]
        else:
            row_vals = [
                _clean(it['name'])[:38],
                _clean(it['category']),
                str(it['quantity']),
                f"{it['sell_price']:.2f}",
                f"{it['line_sell']:.2f}",
            ]
        for i, (w, val) in enumerate(zip(widths, row_vals)):
            align = 'R' if i >= num_start_idx else 'L'
            pdf.cell(w, 7, val, border=1, align=align)
        pdf.ln()

    # Totals box (Sell Value only)
    pdf.ln(4)
    pdf.set_font('Helvetica', 'B', 10)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(134, 7, 'Total Sell Value:', align='R')
    pdf.cell(56, 7, f'{total_sell:.2f}', align='R', ln=True)

    return bytes(pdf.output())


def _draw_table_header(pdf, headers, widths, aligns, fill_rgb=(241, 245, 249)):
    pdf.set_fill_color(*fill_rgb)
    pdf.set_text_color(15, 23, 42)
    pdf.set_font('Helvetica', 'B', 8)
    for w, h, a in zip(widths, headers, aligns):
        pdf.cell(w, 6.5, _clean(h), border=1, align=a, fill=True)
    pdf.ln()


def _draw_pdf_table(pdf, headers, widths, aligns, rows, fill_rgb=(241, 245, 249), empty_msg='No records found.', summary_row=None):
    """Renders a bordered PDF table with repeating page headers, dark text reset, and optional summary row."""
    if not rows:
        pdf.set_text_color(100, 116, 139)
        pdf.set_font('Helvetica', '', 9)
        pdf.cell(0, 6, _clean(empty_msg), ln=True)
        pdf.set_text_color(15, 23, 42)
        return

    _draw_table_header(pdf, headers, widths, aligns, fill_rgb)
    for vals in rows:
        if pdf.will_page_break(6.5):
            pdf.add_page()
            _draw_table_header(pdf, headers, widths, aligns, fill_rgb)
        pdf.set_text_color(15, 23, 42)
        pdf.set_font('Helvetica', '', 8)
        for w, v, a in zip(widths, vals, aligns):
            pdf.cell(w, 6, _clean(v), border=1, align=a)
        pdf.ln()

    if summary_row:
        if pdf.will_page_break(7):
            pdf.add_page()
            _draw_table_header(pdf, headers, widths, aligns, fill_rgb)
        pdf.set_fill_color(241, 245, 249)
        pdf.set_text_color(15, 23, 42)
        pdf.set_font('Helvetica', 'B', 8.5)
        for w, v, a in zip(widths, summary_row, aligns):
            pdf.cell(w, 6.5, _clean(v), border=1, align=a, fill=True)
        pdf.ln()


def build_table_pdf(title, subtitle, headers, widths, aligns, rows, empty_msg='No records found.', summary_lines=None, summary_row=None):
    """Generates a standalone PDF report for a single dataset."""
    pdf = StationPDF(title, subtitle)
    pdf.add_page()
    pdf.set_text_color(15, 23, 42)
    if summary_lines:
        pdf.set_fill_color(248, 250, 252)
        pdf.set_font('Helvetica', 'B', 9)
        for line in summary_lines:
            pdf.cell(0, 6.5, _clean(line), border=1, fill=True, ln=True)
        pdf.ln(4)
    _draw_pdf_table(pdf, headers, widths, aligns, rows, empty_msg=empty_msg, summary_row=summary_row)
    return bytes(pdf.output())


def build_history_pdf(from_date, to_date, category_label, short_items, inventory_records, transfer_records, correction_records, activity_records=None):
    """Generates a complete Admin History + Shortage + Activity PDF report and returns bytes."""
    range_str = f"{from_date or 'All'} to {to_date or 'All'} | Category: {category_label or 'All'}"
    pdf = StationPDF('Inventory & Shortage Report', range_str)
    pdf.add_page()

    # Section 1: Short / Low Stock Report
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(220, 38, 38)
    pdf.cell(0, 7, f'1. Short / Low Stock Items ({len(short_items)} items)', ln=True)
    pdf.set_text_color(15, 23, 42)
    short_rows = [
        [
            str(idx + 1),
            _clean(s['name'])[:34],
            _clean(s['category_name']),
            str(s['main_stock']),
            str(s['branch_stock']),
            str(s['low_stock_threshold']),
            str(max(0, s['low_stock_threshold'] - s['branch_stock'])),
        ]
        for idx, s in enumerate(short_items)
    ]
    _draw_pdf_table(
        pdf,
        ['#', 'Product', 'Category', 'Main', 'Branch', 'Limit', 'Short By'],
        [10, 64, 28, 20, 22, 22, 24],
        ['R', 'L', 'L', 'R', 'R', 'R', 'R'],
        short_rows,
        fill_rgb=(254, 242, 242),
        empty_msg='No products are currently below threshold.',
    )
    pdf.ln(5)

    # Section 2: Daily Sales & Stock History
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, f'2. Daily Branch Stock & Sales History ({len(inventory_records)} records)', ln=True)
    inv_rows = [
        [
            _clean(inv['date']),
            _clean(inv['product_name'])[:28],
            str(inv['opening_stock']),
            str(inv['day_received'] + inv['night_received']),
            str(inv['sold']),
            str(inv['closing_stock']),
            f"{(float(inv['sold']) * float(_rget(inv, 'sell_price', 0) or 0)):.2f}",
        ]
        for inv in inventory_records
    ]
    inv_tot_open = sum(int(inv['opening_stock']) for inv in inventory_records)
    inv_tot_recv = sum(int(inv['day_received']) + int(inv['night_received']) for inv in inventory_records)
    inv_tot_sold = sum(int(inv['sold']) for inv in inventory_records)
    inv_tot_val = sum(float(inv['sold']) * float(_rget(inv, 'sell_price', 0) or 0) for inv in inventory_records)
    _draw_pdf_table(
        pdf,
        ['Date', 'Product', 'Open', 'Recv', 'Sold', 'Left', 'Sell Val'],
        [24, 62, 18, 18, 18, 20, 30],
        ['L', 'L', 'R', 'R', 'R', 'R', 'R'],
        inv_rows,
        empty_msg='No daily records for the selected filters.',
        summary_row=['', 'TOTAL', str(inv_tot_open), str(inv_tot_recv), str(inv_tot_sold), '-', f'{inv_tot_val:.2f}'] if inv_rows else None,
    )
    pdf.ln(5)

    # Section 3: Transfers Log
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, f'3. Stock Transfers ({len(transfer_records)} records)', ln=True)
    tr_rows = [
        [
            _clean(_rget(t, 'created_at', '')[:16]),
            _clean(t['product_name'])[:28],
            _clean(_rget(t, 'invoice_number') or f"INV-{t['id']}"),
            str(t['quantity']),
            _clean(t['status']).upper(),
            _clean(_rget(t, 'creator_name') or '-')[:16],
        ]
        for t in transfer_records
    ]
    _draw_pdf_table(
        pdf,
        ['Date', 'Product', 'Invoice #', 'Qty', 'Status', 'By'],
        [30, 56, 26, 20, 26, 32],
        ['L', 'L', 'L', 'R', 'L', 'L'],
        tr_rows,
        empty_msg='No transfers found.',
    )
    pdf.ln(5)

    # Section 4: Corrections Log
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, f'4. Stock Corrections ({len(correction_records)} records)', ln=True)
    cr_rows = [
        [
            _clean(_rget(c, 'created_at', '')[:16]),
            _clean(c['product_name'])[:28],
            _clean(c['location'].replace('_', ' ').title()),
            f"{c['old_quantity']} -> {c['new_quantity']}",
            _clean(c['reason'])[:26],
        ]
        for c in correction_records
    ]
    _draw_pdf_table(
        pdf,
        ['Date', 'Product', 'Location', 'Old -> New', 'Reason'],
        [30, 54, 34, 24, 48],
        ['L', 'L', 'L', 'L', 'L'],
        cr_rows,
        empty_msg='No corrections recorded.',
    )

    if activity_records is not None:
        pdf.ln(5)
        pdf.set_font('Helvetica', 'B', 11)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 7, f'5. User Activity Log ({len(activity_records)} records)', ln=True)
        act_rows = [
            [
                _clean(_rget(a, 'created_at', '')[:16]),
                _clean(_rget(a, 'user_name') or 'System')[:18],
                _clean(_rget(a, 'user_role') or '-')[:11],
                _clean(_rget(a, 'action') or '-')[:14],
                _clean(_rget(a, 'details') or '-')[:52],
            ]
            for a in activity_records
        ]
        _draw_pdf_table(
            pdf,
            ['Date', 'User', 'Role', 'Action', 'Details'],
            [28, 30, 20, 26, 86],
            ['L', 'L', 'L', 'L', 'L'],
            act_rows,
            empty_msg='No user activities logged.',
        )

    return bytes(pdf.output())


def build_dataset_pdf(dataset, from_date, to_date, category_label, short_items, inventory_records, transfer_records, correction_records, batch_records, products_list, activity_records=None, alerts_records=None):
    """Builds a clean formatted PDF for any exported dataset (zero CSV)."""
    range_str = f"Range: {from_date or 'All'} to {to_date or 'All'} | Category: {category_label or 'All'}"
    if dataset == 'shortage':
        rows = [
            [str(idx + 1), s['name'][:34], s['category_name'], str(s['main_stock']), str(s['branch_stock']), str(s['low_stock_threshold']), str(max(0, s['low_stock_threshold'] - s['branch_stock']))]
            for idx, s in enumerate(short_items)
        ]
        return build_table_pdf(
            'Shortage Report', range_str,
            ['#', 'Product', 'Category', 'Main', 'Branch', 'Limit', 'Short By'],
            [10, 60, 28, 22, 22, 22, 26],
            ['R', 'L', 'L', 'R', 'R', 'R', 'R'],
            rows,
            empty_msg='No short / low-stock products.',
        )
    if dataset == 'inventory':
        total_open = sum(int(r['opening_stock']) for r in inventory_records)
        total_recv = sum(int(r['day_received']) + int(r['night_received']) for r in inventory_records)
        total_sold = sum(int(r['sold']) for r in inventory_records)
        total_val = sum(float(r['sold']) * float(_rget(r, 'sell_price', 0) or 0) for r in inventory_records)
        rows = [
            [
                _clean(r['date']),
                _clean(r['product_name'])[:25],
                str(r['opening_stock']),
                str(r['day_received'] + r['night_received']),
                str(r['sold']),
                str(r['closing_stock']),
                f"{float(_rget(r, 'sell_price', 0) or 0):.2f}",
                f"{(float(r['sold']) * float(_rget(r, 'sell_price', 0) or 0)):.2f}",
                _clean(_rget(r, 'creator_name') or '-')[:14],
            ]
            for r in inventory_records
        ]
        return build_table_pdf(
            'Daily Branch Stock & Sales', range_str,
            ['Date', 'Product', 'Open', 'Recv', 'Sold', 'Total', 'Sell/pc', 'Sell Val', 'Staff'],
            [21, 44, 14, 14, 14, 16, 18, 23, 26],
            ['L', 'L', 'R', 'R', 'R', 'R', 'R', 'R', 'L'],
            rows,
            summary_lines=[f"Records: {len(rows)} | Opening: {total_open} | Day Recv: {total_recv} | Sold: {total_sold} | Total Sell Value: {total_val:.2f}"],
            summary_row=['', 'GRAND TOTAL', str(total_open), str(total_recv), str(total_sold), '-', '-', f'{total_val:.2f}', '-'] if rows else None,
        )
    if dataset == 'transfers':
        total_qty = sum(int(r['quantity']) for r in transfer_records)
        total_sell_val = sum(int(r['quantity']) * float(_rget(r, 'unit_sell_price', 0) or 0) for r in transfer_records)
        rows = [
            [
                _clean(_rget(r, 'created_at', '')[:16]),
                _clean(_rget(r, 'invoice_number') or f"TR-{r['id']}"),
                _clean(r['product_name'])[:26],
                str(r['quantity']),
                f"{(int(r['quantity']) * float(_rget(r, 'unit_sell_price', 0) or 0)):.2f}",
                _clean(r['status']).upper(),
                _clean(_rget(r, 'receiver_name') or _rget(r, 'creator_name') or '-')[:14],
            ]
            for r in transfer_records
        ]
        return build_table_pdf(
            'Transfers & Invoices Report', range_str,
            ['Date', 'Invoice #', 'Product', 'Qty', 'Sell Val', 'Status', 'By'],
            [28, 28, 46, 16, 24, 22, 26],
            ['L', 'L', 'L', 'R', 'R', 'L', 'L'],
            rows,
            summary_lines=[f"Total Transfers: {len(rows)} | Dispatched Units: {total_qty} | Total Sell Value: {total_sell_val:.2f}"],
            summary_row=['', 'TOTAL', f'{len(rows)} items', str(total_qty), f'{total_sell_val:.2f}', '-', '-'] if rows else None,
        )
    if dataset == 'batches':
        total_added = sum(int(b['quantity_added']) for b in batch_records)
        total_left = sum(int(b['remaining_quantity']) for b in batch_records)
        rows = [
            [
                _clean(_rget(b, 'created_at', '')[:16]),
                _clean(_rget(b, 'invoice_number') or f"PO-{b['id']}"),
                _clean(b['product_name'])[:28],
                str(b['quantity_added']),
                str(b['remaining_quantity']),
                _clean(b['expiry_date']),
                f"{float(_rget(b, 'sell_price', 0) or 0):.2f}",
            ]
            for b in batch_records
        ]
        return build_table_pdf(
            'Stock-In Batches Report', range_str,
            ['Date', 'Invoice #', 'Product', 'Added', 'Left', 'Expiry', 'Sell/pc'],
            [28, 28, 52, 18, 18, 24, 22],
            ['L', 'L', 'L', 'R', 'R', 'L', 'R'],
            rows,
            summary_lines=[f"Batches: {len(rows)} | Total Added: {total_added} units | Total Remaining: {total_left} units"],
            summary_row=['', 'TOTAL', f'{len(rows)} batches', str(total_added), str(total_left), '-', '-'] if rows else None,
        )
    if dataset == 'corrections':
        rows = [
            [
                _clean(_rget(c, 'created_at', '')[:16]),
                _clean(c['product_name'])[:26],
                _clean(c['location'].replace('_', ' ').title()),
                str(c['old_quantity']),
                str(c['new_quantity']),
                _clean(c['reason'])[:28],
                _clean(_rget(c, 'creator_name') or '-')[:14],
            ]
            for c in correction_records
        ]
        return build_table_pdf(
            'Stock Corrections Report', range_str,
            ['Date', 'Product', 'Location', 'Old', 'New', 'Reason', 'By'],
            [28, 44, 28, 14, 14, 42, 20],
            ['L', 'L', 'L', 'R', 'R', 'L', 'L'],
            rows,
        )
    if dataset == 'products':
        total_main = sum(int(p['main_stock']) for p in products_list)
        total_branch = sum(int(p['branch_stock']) for p in products_list)
        total_all = total_main + total_branch
        total_sell_val = sum((int(p['main_stock']) + int(p['branch_stock'])) * float(p['sell_price'] or 0) for p in products_list)
        rows = [
            [
                str(idx + 1),
                _clean(p['name'])[:25],
                _clean(p['category_name']),
                str(p['main_stock']),
                str(p['branch_stock']),
                str(int(p['main_stock']) + int(p['branch_stock'])),
                f"{float(p['sell_price'] or 0):.2f}",
                f"{((int(p['main_stock']) + int(p['branch_stock'])) * float(p['sell_price'] or 0)):.2f}",
                _clean(p.get('next_expiry') or '-'),
            ]
            for idx, p in enumerate(products_list)
        ]
        return build_table_pdf(
            'Products & Current Stock Report',
            range_str,
            ['#', 'Product', 'Category', 'Main', 'Branch', 'Total', 'Sell/pc', 'Sell Val', 'Expiry'],
            [10, 48, 22, 16, 18, 16, 18, 22, 20],
            ['R', 'L', 'L', 'R', 'R', 'R', 'R', 'R', 'L'],
            rows,
            summary_lines=[
                f"Active Products: {len(products_list)} | Main Warehouse: {total_main} units | Branch Warehouse: {total_branch} units | Total Stock: {total_all} units | Total Sell Value: {total_sell_val:.2f}"
            ],
            summary_row=['', 'GRAND TOTAL', f'{len(products_list)} items', str(total_main), str(total_branch), str(total_all), '-', f'{total_sell_val:.2f}', '-'],
        )
    if dataset == 'alerts':
        alerts_list = alerts_records or []
        rows = [
            [
                _clean(_rget(n, 'created_at', '')[:16]),
                _clean(_rget(n, 'sender_name') or 'System')[:16],
                'READ' if n.get('is_read') else 'UNREAD',
                _clean(_rget(n, 'notif_type') or 'activity')[:10],
                _clean(_rget(n, 'message') or '-')[:58],
            ]
            for n in alerts_list
        ]
        return build_table_pdf(
            'Saved Alerts History', range_str,
            ['Date', 'From', 'State', 'Type', 'Alert Message'],
            [28, 28, 16, 20, 98],
            ['L', 'L', 'L', 'L', 'L'],
            rows,
            empty_msg='No alerts saved yet.',
        )
    if dataset == 'activity':
        act_list = activity_records or []
        rows = [
            [
                _clean(_rget(a, 'created_at', '')[:16]),
                _clean(_rget(a, 'user_name') or 'System')[:18],
                _clean(_rget(a, 'user_role') or '-')[:11],
                _clean(_rget(a, 'action') or '-')[:14],
                _clean(_rget(a, 'details') or '-')[:52],
            ]
            for a in act_list
        ]
        return build_table_pdf(
            'Complete User Activity Report', range_str,
            ['Date', 'User', 'Role', 'Action', 'Details'],
            [28, 30, 20, 26, 86],
            ['L', 'L', 'L', 'L', 'L'],
            rows,
        )
    return build_history_pdf(
        from_date, to_date, category_label, short_items, inventory_records, transfer_records, correction_records, activity_records
    )


def build_daily_sheet_pdf(sheet_date, staff_name, items, sheet_id=None):
    """Builds formatted PDF for either a closed Day Sheet snapshot or the active Branch Sheet (no purchase prices)."""
    tot_open = sum(int(_rget(i, 'opening_stock', _rget(i, 'opening', 0)) or 0) for i in items)
    tot_recv = sum(int(_rget(i, 'day_received', _rget(i, 'received_today', 0)) or 0) for i in items)
    tot_sold = sum(int(_rget(i, 'sold', _rget(i, 'sold_today', 0)) or 0) for i in items)
    tot_close = sum(int(_rget(i, 'closing_stock', _rget(i, 'remaining', 0)) or 0) for i in items)
    tot_val = sum(
        int(_rget(i, 'sold', _rget(i, 'sold_today', 0)) or 0) * float(_rget(i, 'sell_price', 0) or 0)
        for i in items
    )

    rows = []
    for idx, i in enumerate(items):
        op = int(_rget(i, 'opening_stock', _rget(i, 'opening', 0)) or 0)
        dr = int(_rget(i, 'day_received', _rget(i, 'received_today', 0)) or 0)
        sd = int(_rget(i, 'sold', _rget(i, 'sold_today', 0)) or 0)
        cl = int(_rget(i, 'closing_stock', _rget(i, 'remaining', 0)) or 0)
        sp = float(_rget(i, 'sell_price', 0) or 0)
        sv = sd * sp
        rows.append([
            str(idx + 1),
            _clean(_rget(i, 'name', ''))[:25],
            _clean(_rget(i, 'category_name', '')),
            str(op),
            str(dr),
            str(sd),
            str(cl),
            f"{sp:.2f}",
            f"{sv:.2f}",
        ])

    title = f"Daily Branch Stock Sheet #{sheet_id}" if sheet_id else "Current Branch Stock & Sales Sheet"
    subtitle = f"Date: {sheet_date} | Submitted By: {_clean(staff_name or 'Staff')}"
    return build_table_pdf(
        title,
        subtitle,
        ['#', 'Product Name', 'Category', 'Opening', 'Day Recv', 'Sold', 'Total', 'Sell/pc', 'Sell Val'],
        [10, 48, 22, 18, 20, 16, 16, 18, 22],
        ['R', 'L', 'L', 'R', 'R', 'R', 'R', 'R', 'R'],
        rows,
        summary_lines=[
            f"Items: {len(rows)} | Opening: {tot_open} | Day Recv: {tot_recv} | Sold: {tot_sold} | Closing Total: {tot_close} | Total Sell Value: {tot_val:.2f}"
        ],
        summary_row=['', 'GRAND TOTAL', f'{len(rows)} items', str(tot_open), str(tot_recv), str(tot_sold), str(tot_close), '-', f'{tot_val:.2f}'] if rows else None,
    )


def send_pdf_email(to_email, subject, body_text, pdf_bytes, filename, smtp_cfg):
    """Sends a PDF attachment via SMTP using provided configuration."""
    host = (smtp_cfg.get('smtp_host') or '').strip()
    port = int(smtp_cfg.get('smtp_port') or 587)
    user = (smtp_cfg.get('smtp_user') or '').strip()
    password = smtp_cfg.get('smtp_pass') or ''
    sender = (smtp_cfg.get('smtp_from') or user).strip()

    if not host or not user or not password:
        raise ValueError("SMTP email settings are not configured yet. Please configure Email Settings first.")

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = sender
    msg['To'] = to_email
    msg.set_content(body_text)
    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=filename)

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
