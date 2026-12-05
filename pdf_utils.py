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
    def __init__(self, doc_title, subtitle=''):
        super().__init__()
        self.doc_title = _clean(doc_title)
        self.subtitle = _clean(subtitle)
        self.set_auto_page_break(auto=True, margin=15)

    def header(self):
        self.set_fill_color(15, 23, 42)  # #0F172A
        self.set_text_color(255, 255, 255)
        self.set_font('Helvetica', 'B', 11)
        self.cell(10, 8, 'SS', border=0, align='C', fill=True)
        self.set_text_color(15, 23, 42)
        self.set_font('Helvetica', 'B', 14)
        self.cell(0, 8, f'  SEOUL STATION - {self.doc_title}', ln=True)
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
        self.cell(0, 6, f'Seoul Station Inventory System  |  Page {self.page_no()}', align='C')


def build_invoice_pdf(title, invoice_number, meta_pairs, items, total_purchase, total_sell):
    """Generates a clean PDF invoice and returns bytes."""
    pdf = StationPDF(title, f'Invoice #: {invoice_number}')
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

    # Table Header
    pdf.set_fill_color(241, 245, 249)
    pdf.set_text_color(15, 23, 42)
    pdf.set_font('Helvetica', 'B', 8.5)
    widths = [64, 26, 18, 26, 26, 30]
    headers = ['Product', 'Category', 'Qty', 'Purchase/pc', 'Sell/pc', 'Total Cost']
    for w, h in zip(widths, headers):
        align = 'R' if h in ('Qty', 'Purchase/pc', 'Sell/pc', 'Total Cost') else 'L'
        pdf.cell(w, 7, h, border=1, align=align, fill=True)
    pdf.ln()

    # Line items
    pdf.set_font('Helvetica', '', 8.5)
    for it in items:
        row_vals = [
            _clean(it['name'])[:34],
            _clean(it['category']),
            str(it['quantity']),
            f"{it['purchase_price']:.2f}",
            f"{it['sell_price']:.2f}",
            f"{it['line_purchase']:.2f}",
        ]
        for i, (w, val) in enumerate(zip(widths, row_vals)):
            align = 'R' if i >= 2 else 'L'
            pdf.cell(w, 7, val, border=1, align=align)
        pdf.ln()

    # Totals box
    pdf.ln(4)
    pdf.set_font('Helvetica', 'B', 10)
    pdf.cell(134, 7, 'Total Purchase Cost:', align='R')
    pdf.cell(56, 7, f'{total_purchase:.2f}', align='R', ln=True)
    pdf.cell(134, 7, 'Total Retail / Sell Value:', align='R')
    pdf.cell(56, 7, f'{total_sell:.2f}', align='R', ln=True)

    return bytes(pdf.output())


def build_history_pdf(from_date, to_date, category_label, short_items, inventory_records, transfer_records, correction_records):
    """Generates a complete Admin History + Shortage PDF report and returns bytes."""
    range_str = f"{from_date or 'All'} to {to_date or 'All'} | Category: {category_label or 'All'}"
    pdf = StationPDF('Inventory & Shortage Report', range_str)
    pdf.add_page()

    # Section 1: Short / Low Stock Report
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(220, 38, 38)
    pdf.cell(0, 7, f'1. Short / Low Stock Items ({len(short_items)} items)', ln=True)
    pdf.set_text_color(15, 23, 42)

    if short_items:
        pdf.set_fill_color(254, 242, 242)
        pdf.set_font('Helvetica', 'B', 8.5)
        w_short = [70, 32, 28, 28, 32]
        h_short = ['Product', 'Category', 'Branch Qty', 'Limit', 'Short By']
        for i, (w, h) in enumerate(zip(w_short, h_short)):
            pdf.cell(w, 6.5, h, border=1, align='R' if i >= 2 else 'L', fill=True)
        pdf.ln()
        pdf.set_font('Helvetica', '', 8.5)
        for s in short_items:
            short_by = max(0, s['low_stock_threshold'] - s['branch_stock'])
            vals = [
                _clean(s['name'])[:36],
                _clean(s['category_name']),
                str(s['branch_stock']),
                str(s['low_stock_threshold']),
                str(short_by)
            ]
            for i, (w, v) in enumerate(zip(w_short, vals)):
                pdf.cell(w, 6, v, border=1, align='R' if i >= 2 else 'L')
            pdf.ln()
    else:
        pdf.set_font('Helvetica', '', 9)
        pdf.cell(0, 6, 'No products are currently below threshold.', ln=True)
    pdf.ln(5)

    # Section 2: Daily Sales & Stock History
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, f'2. Daily Branch Stock & Sales History ({len(inventory_records)} records)', ln=True)
    if inventory_records:
        pdf.set_fill_color(241, 245, 249)
        pdf.set_font('Helvetica', 'B', 8)
        w_inv = [24, 58, 28, 18, 18, 18, 26]
        h_inv = ['Date', 'Product', 'Category', 'Recv', 'Sold', 'Left', 'Sell Val']
        for i, (w, h) in enumerate(zip(w_inv, h_inv)):
            pdf.cell(w, 6.5, h, border=1, align='R' if i >= 3 else 'L', fill=True)
        pdf.ln()
        pdf.set_font('Helvetica', '', 8)
        for inv in inventory_records[:120]:
            sell_val = float(inv['sold']) * float(_rget(inv, 'sell_price', 0) or 0)
            vals = [
                _clean(inv['date']),
                _clean(inv['product_name'])[:30],
                _clean(inv['category_name']),
                str(inv['day_received'] + inv['night_received']),
                str(inv['sold']),
                str(inv['closing_stock']),
                f"{sell_val:.2f}"
            ]
            for i, (w, v) in enumerate(zip(w_inv, vals)):
                pdf.cell(w, 6, v, border=1, align='R' if i >= 3 else 'L')
            pdf.ln()
    else:
        pdf.set_font('Helvetica', '', 9)
        pdf.cell(0, 6, 'No daily records for the selected filters.', ln=True)
    pdf.ln(5)

    # Section 3: Transfers Log
    pdf.set_font('Helvetica', 'B', 11)
    pdf.cell(0, 7, f'3. Stock Transfers ({len(transfer_records)} records)', ln=True)
    if transfer_records:
        pdf.set_fill_color(241, 245, 249)
        pdf.set_font('Helvetica', 'B', 8)
        w_tr = [30, 56, 26, 20, 26, 32]
        h_tr = ['Date', 'Product', 'Invoice #', 'Qty', 'Status', 'By']
        for i, (w, h) in enumerate(zip(w_tr, h_tr)):
            pdf.cell(w, 6.5, h, border=1, align='R' if i == 3 else 'L', fill=True)
        pdf.ln()
        pdf.set_font('Helvetica', '', 8)
        for t in transfer_records[:100]:
            vals = [
                _clean(t['created_at'][:16]),
                _clean(t['product_name'])[:28],
                _clean(_rget(t, 'invoice_number') or f"INV-{t['id']}"),
                str(t['quantity']),
                _clean(t['status']).upper(),
                _clean(_rget(t, 'creator_name') or '-')[:16]
            ]
            for i, (w, v) in enumerate(zip(w_tr, vals)):
                pdf.cell(w, 6, v, border=1, align='R' if i == 3 else 'L')
            pdf.ln()
    else:
        pdf.set_font('Helvetica', '', 9)
        pdf.cell(0, 6, 'No transfers found.', ln=True)
    pdf.ln(5)

    # Section 4: Corrections Log
    pdf.set_font('Helvetica', 'B', 11)
    pdf.cell(0, 7, f'4. Stock Corrections ({len(correction_records)} records)', ln=True)
    if correction_records:
        pdf.set_fill_color(241, 245, 249)
        pdf.set_font('Helvetica', 'B', 8)
        w_cr = [30, 54, 34, 24, 48]
        h_cr = ['Date', 'Product', 'Location', 'Old -> New', 'Reason']
        for w, h in zip(w_cr, h_cr):
            pdf.cell(w, 6.5, h, border=1, fill=True)
        pdf.ln()
        pdf.set_font('Helvetica', '', 8)
        for c in correction_records[:80]:
            vals = [
                _clean(c['created_at'][:16]),
                _clean(c['product_name'])[:28],
                _clean(c['location'].replace('_', ' ').title()),
                f"{c['old_quantity']} -> {c['new_quantity']}",
                _clean(c['reason'])[:26]
            ]
            for w, v in zip(w_cr, vals):
                pdf.cell(w, 6, v, border=1)
            pdf.ln()
    else:
        pdf.set_font('Helvetica', '', 9)
        pdf.cell(0, 6, 'No corrections recorded.', ln=True)

    return bytes(pdf.output())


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
