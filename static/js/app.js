/**
 * Seoul Station Stock Management - Frontend Script (Smooth AJAX + Live Sync)
 */

function showToast(message, type = 'success') {
    const container = document.getElementById('ss-toast-container');
    if (!container) return;

    const el = document.createElement('div');
    const bgClass = type === 'danger' ? 'text-bg-danger' : (type === 'warning' ? 'text-bg-warning' : 'text-bg-dark');
    el.className = `toast align-items-center ${bgClass} border-0`;
    el.setAttribute('role', 'alert');
    el.innerHTML = `
        <div class="d-flex">
            <div class="toast-body small fw-medium">${message}</div>
            <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
        </div>
    `;
    container.appendChild(el);
    const toast = new bootstrap.Toast(el, { delay: 3500 });
    toast.show();
    el.addEventListener('hidden.bs.toast', () => el.remove());
}

async function postJsonSafe(url, fetchOptions) {
    const res = await fetch(url, fetchOptions);
    if (res.status === 401 || (res.redirected && res.url.includes('/login'))) {
        return { ok: false, error: 'Session expired. Redirecting to login...', authExpired: true };
    }
    const raw = await res.text();
    try {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.ok) {
            window.__ssLastMutationAt = Date.now();
        }
        return parsed;
    } catch (e) {
        return { ok: false, error: `Server returned HTTP ${res.status}. Please refresh and try again.` };
    }
}

// --- Admin Daily Sheet auto-calculation ---
function calculateRowClosing(row) {
    const opening = parseInt(row.querySelector('.inv-opening').value) || 0;
    const dayReceived = parseInt(row.querySelector('.inv-day-received').value) || 0;
    const sold = parseInt(row.querySelector('.inv-sold').value) || 0;
    const nightReceived = parseInt(row.querySelector('.inv-night-received').value) || 0;

    const closing = opening + dayReceived - sold + nightReceived;
    const closingEl = row.querySelector('.inv-closing');
    if (closingEl) {
        closingEl.value = closing;
    }

    const threshold = parseInt(row.dataset.threshold) || 20;
    if (closing <= threshold) {
        row.classList.add('low-stock-row');
    } else {
        row.classList.remove('low-stock-row');
    }
}

function saveDailyInventory(formId) {
    const form = document.getElementById(formId);
    if (!form) return;

    const rows = form.querySelectorAll('.inventory-row');
    const items = [];

    rows.forEach(row => {
        items.push({
            product_id: parseInt(row.dataset.productId),
            opening_stock: parseInt(row.querySelector('.inv-opening').value) || 0,
            day_received: parseInt(row.querySelector('.inv-day-received').value) || 0,
            sold: parseInt(row.querySelector('.inv-sold').value) || 0,
            night_received: parseInt(row.querySelector('.inv-night-received').value) || 0,
            closing_stock: parseInt(row.querySelector('.inv-closing').value) || 0,
            notes: row.querySelector('.inv-notes') ? row.querySelector('.inv-notes').value : ''
        });
    });

    const hiddenJson = form.querySelector('input[name="inventory_json"]');
    if (hiddenJson) {
        hiddenJson.value = JSON.stringify(items);
    }
    form.submit();
}

// --- Staff Branch Stock & Sold auto-calculation + Smooth AJAX Save ---
function updateStaffRowRemaining(row) {
    const opening = parseInt(row.dataset.opening) || 0;
    const received = parseInt(row.dataset.received) || 0;
    const avail = Math.max(0, opening + received);
    const soldInput = row.querySelector('.staff-sold-input');
    let sold = parseInt(soldInput ? soldInput.value : 0) || 0;
    if (sold < 0) {
        sold = 0;
        if (soldInput) soldInput.value = 0;
    }
    const threshold = parseInt(row.dataset.threshold) || 20;
    const remaining = avail - sold;

    const cell = row.querySelector('.staff-remaining-cell');
    if (cell) {
        if (remaining < 0) {
            cell.innerHTML = `<span class="pill pill-danger">Over (${avail} max)</span>`;
            row.classList.add('low-stock-row');
            if (soldInput) soldInput.classList.add('is-invalid');
        } else if (remaining <= threshold) {
            cell.innerHTML = `<span class="pill pill-danger">${remaining}</span>`;
            row.classList.add('low-stock-row');
            if (soldInput) soldInput.classList.remove('is-invalid');
        } else {
            cell.textContent = remaining;
            row.classList.remove('low-stock-row');
            if (soldInput) soldInput.classList.remove('is-invalid');
        }
    }
    updateTotalSoldKPI();
    updateTotalBranchKPI();
    updateStaffSheetFooterTotals();
}

function updateStaffSheetFooterTotals() {
    const fOpen = document.getElementById('sheet-foot-opening');
    const fRecv = document.getElementById('sheet-foot-received');
    const fSold = document.getElementById('sheet-foot-sold');
    const fTotal = document.getElementById('sheet-foot-total');
    if (!fOpen && !fTotal) return;
    let sumOpen = 0, sumRecv = 0, sumSold = 0, sumTotal = 0;
    document.querySelectorAll('.staff-stock-row').forEach(row => {
        const op = parseInt(row.dataset.opening) || 0;
        const rc = parseInt(row.dataset.received) || 0;
        const sd = Math.max(0, parseInt((row.querySelector('.staff-sold-input') || {}).value) || 0);
        const rem = Math.max(0, op + rc - sd);
        sumOpen += op;
        sumRecv += rc;
        sumSold += sd;
        sumTotal += rem;
    });
    if (fOpen) fOpen.textContent = sumOpen;
    if (fRecv) fRecv.textContent = sumRecv;
    if (fSold) fSold.textContent = sumSold;
    if (fTotal) fTotal.textContent = sumTotal;
}

function updateTotalSoldKPI() {
    const kpi = document.getElementById('kpi-sold-today');
    if (!kpi) return;
    let total = 0;
    document.querySelectorAll('.staff-sold-input').forEach(inp => {
        total += Math.max(0, parseInt(inp.value) || 0);
    });
    kpi.textContent = total;
}

function updateTotalBranchKPI() {
    const kpi = document.getElementById('kpi-branch-stock');
    if (!kpi) return;
    let total = 0;
    document.querySelectorAll('.staff-stock-row').forEach(row => {
        const opening = parseInt(row.dataset.opening) || 0;
        const received = parseInt(row.dataset.received) || 0;
        const sold = Math.max(0, parseInt((row.querySelector('.staff-sold-input') || {}).value) || 0);
        total += Math.max(0, opening + received - sold);
    });
    kpi.textContent = total;
}

async function submitStaffSoldPayload(items, btn, closeDay = false) {
    if (btn) btn.disabled = true;
    try {
        const url = closeDay ? '/user/sheet/close' : '/user/sold/save';
        const data = await postJsonSafe(url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify({ items, close_day: closeDay })
        });
        if (data.authExpired) {
            showToast(data.error, 'danger');
            setTimeout(() => { window.location.href = '/login'; }, 800);
            return;
        }
        if (data.ok) {
            showToast(data.message, 'success');
            if (closeDay && data.closed) {
                // Roll closing total into next Opening Stock immediately (Day Recv=0, Sold=0)
                let newClosingSum = 0;
                document.querySelectorAll('.staff-stock-row').forEach(row => {
                    const op = parseInt(row.dataset.opening) || 0;
                    const rc = parseInt(row.dataset.received) || 0;
                    const soldInp = row.querySelector('.staff-sold-input');
                    const sd = Math.max(0, parseInt(soldInp ? soldInp.value : 0) || 0);
                    const nextOpening = Math.max(0, op + rc - sd);
                    newClosingSum += nextOpening;

                    row.dataset.opening = nextOpening;
                    row.dataset.received = 0;
                    const openCell = row.querySelector('.staff-opening-cell');
                    if (openCell) openCell.textContent = nextOpening;
                    const recvCell = row.querySelector('.staff-received-cell');
                    if (recvCell) recvCell.textContent = 0;
                    if (soldInp) soldInp.value = 0;
                    updateStaffRowRemaining(row);
                });
                const banner = document.getElementById('latest-closed-sheet-banner');
                if (banner) {
                    banner.classList.remove('d-none');
                    const txt = document.getElementById('latest-closed-sheet-text');
                    if (txt) {
                        txt.innerHTML = `<strong>Day Sheet #${data.sheet_id} Closed &amp; Shared with Admin!</strong> Next Opening Stock set to <strong>${newClosingSum}</strong>.`;
                    }
                    const viewBtn = document.getElementById('latest-closed-view-btn');
                    if (viewBtn && data.view_sheet_url) viewBtn.href = data.view_sheet_url;
                    const pdfBtn = document.getElementById('latest-closed-pdf-btn');
                    if (pdfBtn && data.sheet_pdf_url) pdfBtn.href = data.sheet_pdf_url;
                }
            } else if (Array.isArray(data.updated)) {
                data.updated.forEach(u => {
                    const row = document.querySelector(`.staff-stock-row[data-product-id="${u.product_id}"]`);
                    if (row) updateStaffRowRemaining(row);
                });
            }
            updateTotalBranchKPI();
            updateTotalSoldKPI();
            updateStaffSheetFooterTotals();
        } else {
            showToast(data.error || 'Failed to save sheet.', 'danger');
        }
    } catch (err) {
        showToast('Network error saving daily sheet.', 'danger');
    } finally {
        if (btn) btn.disabled = false;
    }
}

function saveSingleStaffSold(productId, btn) {
    const row = document.querySelector(`.staff-stock-row[data-product-id="${productId}"]`);
    if (!row) return;
    const opening = parseInt(row.dataset.opening) || 0;
    const received = parseInt(row.dataset.received) || 0;
    const avail = Math.max(0, opening + received);
    const sold = Math.max(0, parseInt(row.querySelector('.staff-sold-input').value) || 0);
    if (sold > avail) {
        const name = (row.querySelector('.product-name-cell') || {}).textContent || 'product';
        showToast(`Cannot sell ${sold} units of ${name} — only ${avail} unit(s) available at Branch!`, 'danger');
        return;
    }
    submitStaffSoldPayload([{ product_id: productId, sold }], btn);
}

function _collectStaffSheetItems() {
    const items = [];
    for (const row of document.querySelectorAll('.staff-stock-row')) {
        const productId = parseInt(row.dataset.productId);
        const opening = parseInt(row.dataset.opening) || 0;
        const received = parseInt(row.dataset.received) || 0;
        const avail = Math.max(0, opening + received);
        const sold = Math.max(0, parseInt(row.querySelector('.staff-sold-input').value) || 0);
        if (sold > avail) {
            const name = (row.querySelector('.product-name-cell') || {}).textContent || 'product';
            showToast(`Cannot sell ${sold} units of ${name} — only ${avail} unit(s) available at Branch!`, 'danger');
            return null;
        }
        items.push({ product_id: productId, sold });
    }
    return items;
}

function saveAllStaffSold() {
    const items = _collectStaffSheetItems();
    if (!items) return;
    submitStaffSoldPayload(items, null, false);
}

function saveAndCloseDaySheet(btn) {
    const items = _collectStaffSheetItems();
    if (!items) return;
    if (!confirm('Save & Close today\'s sheet? This shares the sheet with Admin Alerts, generates a downloadable Sheet PDF, and rolls remaining stock into tomorrow\'s Opening Stock.')) {
        return;
    }
    submitStaffSoldPayload(items, btn, true);
}

function openShortAlertModal(productId, productName, remainingQty) {
    const form = document.getElementById('short-alert-form');
    const nameEl = document.getElementById('short-alert-prod-name');
    const qtyEl = document.getElementById('short-alert-qty');
    const noteEl = document.getElementById('short-alert-note');
    if (form) form.setAttribute('action', `/user/short-alert/${productId}`);
    if (nameEl) nameEl.textContent = productName;
    if (qtyEl) qtyEl.textContent = remainingQty;
    if (noteEl) noteEl.value = '';
}

// --- Table Search & Category Filters (Non-conflicting) ---
function applyTableRowVisibility(table) {
    if (!table) return;
    const rows = table.querySelectorAll('tbody tr');
    rows.forEach(row => {
        const catHidden = row.dataset.catHidden === '1';
        const searchHidden = row.dataset.searchHidden === '1';
        row.style.display = (catHidden || searchHidden) ? 'none' : '';
    });
}

function setupTableSearch(searchInputId, tableId) {
    const searchInput = document.getElementById(searchInputId);
    const table = document.getElementById(tableId);
    if (!searchInput || !table) return;

    searchInput.addEventListener('input', function() {
        const term = this.value.trim().toLowerCase();
        const rows = table.querySelectorAll('tbody tr');
        rows.forEach(row => {
            const nameCell = row.querySelector('.product-name-cell');
            const text = (nameCell ? nameCell.textContent : row.textContent).toLowerCase();
            row.dataset.searchHidden = (!term || text.includes(term)) ? '0' : '1';
        });
        applyTableRowVisibility(table);
    });
}

function setupCategoryFilter(containerClass, itemClass) {
    const buttons = document.querySelectorAll(`.${containerClass} [data-filter]`);
    if (!buttons.length) return;

    buttons.forEach(btn => {
        btn.addEventListener('click', function(e) {
            e.preventDefault();
            buttons.forEach(b => b.classList.remove('active'));
            this.classList.add('active');

            const filter = this.dataset.filter;
            const items = document.querySelectorAll(`.${itemClass}`);
            items.forEach(item => {
                item.dataset.catHidden = (filter === 'all' || item.dataset.category === filter) ? '0' : '1';
            });
            const table = document.getElementById('searchable-table');
            if (table) {
                applyTableRowVisibility(table);
            } else {
                items.forEach(item => {
                    item.style.display = item.dataset.catHidden === '1' ? 'none' : '';
                });
            }
        });
    });
}

document.addEventListener('DOMContentLoaded', function() {
    // 1. Admin daily inventory sheet
    document.querySelectorAll('.inventory-row').forEach(row => {
        ['.inv-day-received', '.inv-sold', '.inv-night-received'].forEach(selector => {
            const el = row.querySelector(selector);
            if (el) el.addEventListener('input', () => calculateRowClosing(row));
        });
        calculateRowClosing(row);
    });

    // 2. Staff live remaining stock calculation
    document.querySelectorAll('.staff-stock-row').forEach(row => {
        const inp = row.querySelector('.staff-sold-input');
        if (inp) {
            inp.addEventListener('input', () => updateStaffRowRemaining(row));
        }
    });

    // 3. Short Alert smooth AJAX submit
    const shortAlertForm = document.getElementById('short-alert-form');
    if (shortAlertForm) {
        shortAlertForm.addEventListener('submit', async function(e) {
            e.preventDefault();
            const btn = this.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    body: new FormData(this)
                });
                const modalEl = document.getElementById('shortAlertModal');
                const modal = bootstrap.Modal.getInstance(modalEl);
                if (modal) modal.hide();
                if (data.authExpired) {
                    showToast(data.error, 'danger');
                    setTimeout(() => { window.location.href = '/login'; }, 800);
                    return;
                }
                if (data.ok) {
                    showToast(data.message, 'success');
                } else {
                    showToast(data.error || 'Error sending alert', 'danger');
                }
            } catch (err) {
                showToast('Network error sending alert.', 'danger');
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    }

    // 4. Smooth AJAX Receive / Not Received forms (delegated so dynamically synced transfers also work with 0 reload)
    document.addEventListener('submit', async function(e) {
        const form = e.target.closest('.ajax-receive-form');
        if (!form) return;
        e.preventDefault();
        const tid = form.dataset.transferId;
        const actionInput = form.querySelector('input[name="action"]');
        const actionVal = actionInput ? actionInput.value : '';
        if (actionVal === 'received' && !confirm('Confirm physical receipt of this shipment?')) {
            return;
        }
        const btn = form.querySelector('button[type="submit"]');
        if (btn) btn.disabled = true;
        try {
            const actionUrl = form.getAttribute('action');
            const data = await postJsonSafe(actionUrl, {
                method: 'POST',
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
                body: new FormData(form)
            });
            const modalEl = form.closest('.modal');
            if (modalEl) {
                const m = bootstrap.Modal.getInstance(modalEl);
                if (m) m.hide();
            }
            if (data.authExpired) {
                showToast(data.error, 'danger');
                setTimeout(() => { window.location.href = '/login'; }, 800);
                return;
            }
            if (data.ok) {
                showToast(data.message, 'success');
                const r1 = document.getElementById(`receive-row-${tid}`);
                const pastTbody = document.querySelector('#past-deliveries-table tbody');
                if (pastTbody && r1) {
                    const emptyPast = pastTbody.querySelector('td[colspan]');
                    if (emptyPast) emptyPast.closest('tr').remove();
                    const cells = r1.querySelectorAll('td');
                    const invTxt = cells[1] ? cells[1].textContent.trim() : `TR-${tid}`;
                    const prodTxt = cells[2] ? cells[2].textContent.trim() : '';
                    const catHtml = cells[3] ? cells[3].innerHTML : '';
                    const qtyTxt = cells[4] ? cells[4].textContent.trim() : (data.quantity || '');
                    const tr = document.createElement('tr');
                    const statusPill = data.status === 'received'
                        ? '<span class="pill pill-success">Received</span>'
                        : '<span class="pill pill-danger">Not Received</span>';
                    tr.innerHTML = `<td class="small text-muted tabular-nums">Just now</td>
                        <td class="small fw-semibold tabular-nums"></td>
                        <td class="fw-medium"></td>
                        <td>${catHtml}</td>
                        <td class="text-end fw-semibold tabular-nums"></td>
                        <td>${statusPill}</td>
                        <td class="small text-muted">-</td>`;
                    tr.children[1].textContent = invTxt;
                    tr.children[2].textContent = prodTxt;
                    tr.children[4].textContent = qtyTxt;
                    pastTbody.prepend(tr);
                    const pastCountEl = document.getElementById('past-deliveries-count');
                    if (pastCountEl) {
                        const curN = parseInt(pastCountEl.textContent) || 0;
                        pastCountEl.textContent = `${curN + 1} records`;
                    }
                }
                if (r1) r1.remove();
                const r2 = document.getElementById(`banner-transfer-${tid}`);
                if (r2) r2.remove();
                const navBadge = document.getElementById('nav-receive-badge');
                if (navBadge) {
                    const nxt = Math.max(0, (parseInt(navBadge.textContent) || 1) - 1);
                    navBadge.textContent = nxt;
                    navBadge.classList.toggle('d-none', nxt === 0);
                }
                const btnBadge = document.getElementById('btn-receive-badge');
                if (btnBadge) {
                    const nxtBtn = Math.max(0, (parseInt(btnBadge.textContent) || 1) - 1);
                    btnBadge.textContent = nxtBtn;
                    btnBadge.classList.toggle('d-none', nxtBtn === 0);
                }
                const kpiPending = document.getElementById('kpi-pending-count');
                if (kpiPending) {
                    kpiPending.textContent = Math.max(0, (parseInt(kpiPending.textContent) || 1) - 1);
                }
                const bannerCnt = document.getElementById('pending-banner-count');
                if (bannerCnt) {
                    const nxtB = Math.max(0, (parseInt(bannerCnt.textContent) || 1) - 1);
                    bannerCnt.textContent = nxtB;
                    if (nxtB === 0) {
                        const bnr = document.getElementById('pending-deliveries-banner');
                        if (bnr) bnr.remove();
                    }
                }
                const pendingPageBadge = document.getElementById('pending-page-badge');
                const pendingTbody = document.querySelector('#pending-receive-table tbody');
                if (pendingTbody) {
                    const rem = pendingTbody.querySelectorAll('tr[id^="receive-row-"]').length;
                    if (pendingPageBadge) {
                        pendingPageBadge.textContent = rem > 0 ? `${rem} awaiting confirmation` : '0 pending';
                        pendingPageBadge.className = rem > 0 ? 'pill pill-blue' : 'pill pill-neutral';
                    }
                    if (rem === 0) {
                        pendingTbody.innerHTML = '<tr><td colspan="7" class="text-center py-4 text-muted">No pending deliveries from Main Warehouse.</td></tr>';
                    }
                }
                if (data.status === 'received' && data.product_id) {
                    const staffRow = document.querySelector(`.staff-stock-row[data-product-id="${data.product_id}"]`);
                    if (staffRow) {
                        const newRcv = (data.day_received !== undefined)
                            ? data.day_received
                            : ((parseInt(staffRow.dataset.received) || 0) + (parseInt(data.quantity) || 0));
                        staffRow.dataset.received = newRcv;
                        const rcvCell = staffRow.querySelector('.staff-received-cell');
                        if (rcvCell) rcvCell.textContent = newRcv;
                        updateStaffRowRemaining(staffRow);
                    }
                }
            } else {
                showToast(data.error || 'Action failed.', 'danger');
            }
        } catch (err) {
            showToast('Connection error confirming receipt. Please check your connection and try again.', 'danger');
        } finally {
            if (btn) btn.disabled = false;
        }
    });

    // 4b. Smooth AJAX Add Stock to Main Warehouse (Products page)
    document.querySelectorAll('.ajax-stock-in-form').forEach(form => {
        form.addEventListener('submit', async function(e) {
            e.preventDefault();
            const btn = this.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    body: new FormData(this)
                });
                if (data.authExpired) {
                    showToast(data.error, 'danger');
                    setTimeout(() => { window.location.href = '/login'; }, 800);
                    return;
                }
                if (data.ok) {
                    showToast(data.message, 'success');
                    const modalEl = this.closest('.modal');
                    const m = modalEl ? bootstrap.Modal.getInstance(modalEl) : null;
                    if (m) m.hide();

                    const row = document.querySelector(`[data-product-row="${data.product_id}"]`);
                    if (row) {
                        const mainCell = row.querySelector('.main-stock-cell');
                        if (mainCell) mainCell.textContent = data.main_stock;
                        const pCell = row.querySelector('.purchase-price-cell');
                        if (pCell) pCell.textContent = Number(data.purchase_price || 0).toFixed(2);
                        const sCell = row.querySelector('.sell-price-cell');
                        if (sCell) sCell.textContent = Number(data.sell_price || 0).toFixed(2);
                        const expCell = row.querySelector('.next-expiry-cell');
                        if (expCell && data.next_expiry) {
                            expCell.innerHTML = `<span class="text-muted">${data.next_expiry}</span>`;
                        }
                        const stockBtn = row.querySelector('button[data-bs-target="#addStockModal"]');
                        if (stockBtn) {
                            stockBtn.setAttribute('onclick', `openAddStockFor(${data.product_id}, ${data.purchase_price || 0}, ${data.sell_price || 0})`);
                        }
                    }

                    const selOpt = document.querySelector(`#add-stock-product-select option[value="${data.product_id}"]`);
                    if (selOpt) {
                        selOpt.dataset.purchase = data.purchase_price || 0;
                        selOpt.dataset.sell = data.sell_price || 0;
                        const labelPrefix = selOpt.textContent.split('—')[0].trim();
                        selOpt.textContent = `${labelPrefix} — Main: ${data.main_stock}`;
                    }

                    const batchTbody = document.querySelector('#recent-batches-table tbody');
                    if (batchTbody && data.batch_id) {
                        const emptyRow = batchTbody.querySelector('td[colspan]');
                        if (emptyRow) emptyRow.closest('tr').remove();
                        const tr = document.createElement('tr');
                        tr.innerHTML = `<td class="small text-muted tabular-nums">Just now</td>
                            <td class="small fw-semibold tabular-nums">${data.invoice_number}</td>
                            <td class="fw-medium">${data.product_name}</td>
                            <td class="text-end tabular-nums">${data.quantity}</td>
                            <td class="text-end tabular-nums fw-semibold">${data.quantity}</td>
                            <td class="small tabular-nums">${data.expiry_date}</td>
                            <td class="text-end tabular-nums">${Number(data.purchase_price || 0).toFixed(2)}</td>
                            <td class="text-end"><a href="/invoice/batch/${data.batch_id}" class="btn btn-sm btn-outline-secondary py-0 px-2">Invoice</a></td>`;
                        batchTbody.prepend(tr);
                    }
                    this.reset();
                } else {
                    showToast(data.error || 'Failed to add stock.', 'danger');
                }
            } catch (err) {
                showToast('Connection error adding stock. Please try again.', 'danger');
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    });

    // 5. Smooth AJAX Alerts Dismiss / Mark Read (clears Unread list, preserves in Saved Archive)
    function updateAlertsUiState(unreadCount, kind, notifId) {
        const navBadge = document.getElementById('nav-alerts-badge');
        if (navBadge) {
            navBadge.textContent = unreadCount;
            navBadge.classList.toggle('d-none', unreadCount === 0);
        }
        const tabPill = document.getElementById('unread-alerts-count');
        if (tabPill) {
            tabPill.textContent = unreadCount;
            tabPill.classList.remove('pill-danger', 'pill-success');
            tabPill.classList.add(unreadCount > 0 ? 'pill-danger' : 'pill-success');
        }
        if (notifId) {
            const archiveRow = document.querySelector(`.saved-alert-row[data-notif-id="${notifId}"]`);
            if (archiveRow) {
                archiveRow.dataset.state = 'read';
                const statePill = archiveRow.querySelector('.archive-state-pill');
                if (statePill) {
                    statePill.textContent = 'Read';
                    statePill.classList.remove('pill-blue');
                    statePill.classList.add('pill-neutral');
                }
            }
        }
        const expList = document.getElementById('unread-expiry-list');
        if (expList) {
            const remExp = expList.querySelectorAll('.alert-item').length;
            const expPill = document.getElementById('unread-expiry-pill');
            if (expPill) {
                expPill.textContent = `${remExp} active`;
                expPill.classList.remove('pill-danger', 'pill-success');
                expPill.classList.add(remExp > 0 ? 'pill-danger' : 'pill-success');
            }
            if (remExp === 0 && !expList.querySelector('.unread-empty-msg')) {
                expList.innerHTML = '<div class="text-center py-4 text-muted unread-empty-msg">No unread expiry warnings right now.</div>';
            }
        }
        const notifList = document.getElementById('unread-notif-list');
        if (notifList) {
            const remNotif = notifList.querySelectorAll('.alert-item').length;
            const notifPill = document.getElementById('unread-notif-pill');
            if (notifPill) {
                notifPill.textContent = `${remNotif} unread`;
                notifPill.classList.remove('pill-blue', 'pill-success');
                notifPill.classList.add(remNotif > 0 ? 'pill-blue' : 'pill-success');
            }
            if (remNotif === 0 && !notifList.querySelector('.unread-empty-msg')) {
                notifList.innerHTML = '<div class="text-center py-4 text-muted unread-empty-msg">All caught up &mdash; read alerts stay permanently in the Saved Alerts Archive tab until new alerts arrive.</div>';
            }
        }
        if (unreadCount === 0) {
            document.querySelectorAll('.ajax-alert-all-form').forEach(f => f.remove());
        }
    }

    document.querySelectorAll('.ajax-dismiss-form').forEach(form => {
        form.addEventListener('submit', async function(e) {
            e.preventDefault();
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                });
                if (data.ok) {
                    const kind = this.dataset.alertKind || '';
                    const notifId = this.dataset.notifId || '';
                    const item = this.closest('.alert-item');
                    if (item) {
                        item.remove();
                    }
                    const navBadge = document.getElementById('nav-alerts-badge');
                    const fallback = Math.max(0, (parseInt(navBadge ? navBadge.textContent : '1') || 1) - 1);
                    const nextUnread = typeof data.unread_count === 'number' ? data.unread_count : fallback;
                    updateAlertsUiState(nextUnread, kind, notifId);
                    showToast('Alert marked read and saved in Archive.', 'success');
                }
            } catch (err) {}
        });
    });

    document.querySelectorAll('.ajax-alert-all-form').forEach(form => {
        form.addEventListener('submit', async function(e) {
            e.preventDefault();
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                });
                if (data.ok) {
                    showToast(data.message, 'success');
                    document.querySelectorAll('#unread-alerts-pane .alert-item').forEach(item => item.remove());
                    document.querySelectorAll('.saved-alert-row').forEach(row => {
                        row.dataset.state = 'read';
                        const statePill = row.querySelector('.archive-state-pill');
                        if (statePill) {
                            statePill.textContent = 'Read';
                            statePill.classList.remove('pill-blue');
                            statePill.classList.add('pill-neutral');
                        }
                    });
                    updateAlertsUiState(0, '', '');
                }
            } catch (err) {}
        });
    });

    // 5b. Saved Alerts Archive Search & Type/State Filter + Activity Table Search
    function filterSavedAlerts() {
        const q = (document.getElementById('saved-alerts-search')?.value || '').trim().toLowerCase();
        const t = document.getElementById('saved-alerts-type')?.value || '';
        const s = document.getElementById('saved-alerts-state')?.value || '';
        document.querySelectorAll('.saved-alert-row').forEach(row => {
            const hay = row.dataset.search || '';
            const rowType = row.dataset.type || '';
            const rowState = row.dataset.state || '';
            const matchQ = !q || hay.includes(q);
            const matchT = !t || rowType === t;
            const matchS = !s || rowState === s;
            row.style.display = (matchQ && matchT && matchS) ? '' : 'none';
        });
    }
    const savedSearchInput = document.getElementById('saved-alerts-search');
    const savedTypeSelect = document.getElementById('saved-alerts-type');
    const savedStateSelect = document.getElementById('saved-alerts-state');
    if (savedSearchInput) savedSearchInput.addEventListener('input', filterSavedAlerts);
    if (savedTypeSelect) savedTypeSelect.addEventListener('change', filterSavedAlerts);
    if (savedStateSelect) savedStateSelect.addEventListener('change', filterSavedAlerts);
    setupTableSearch('activity-search-input', 'activity-audit-table');

    // 6. Smooth AJAX Email PDF Modal Form
    document.querySelectorAll('.ajax-email-form').forEach(form => {
        form.addEventListener('submit', async function(e) {
            e.preventDefault();
            const btn = this.querySelector('button[type="submit"]');
            const origText = btn ? btn.textContent : '';
            if (btn) {
                btn.disabled = true;
                btn.textContent = 'Sending...';
            }
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    body: new FormData(this)
                });
                if (data.authExpired) {
                    showToast(data.error, 'danger');
                    setTimeout(() => { window.location.href = '/login'; }, 800);
                    return;
                }
                if (data.ok) {
                    const modalEl = this.closest('.modal');
                    const m = modalEl ? bootstrap.Modal.getInstance(modalEl) : null;
                    if (m) m.hide();
                    showToast(data.message, 'success');
                } else {
                    showToast(data.error || 'Failed to send email.', 'danger');
                }
            } catch (err) {
                showToast('Network error sending email.', 'danger');
            } finally {
                if (btn) {
                    btn.disabled = false;
                    btn.textContent = origText;
                }
            }
        });
    });

    // 7. Transfer Form Logic (Admin & Dispatcher: FEFO Expiry Preview & Unlimited Multi-Product Dispatch Queue)
    const transferCatFilter = document.getElementById('transfer-category-filter');
    const transferSearchInput = document.getElementById('transfer-product-search');
    const transferProductSelect = document.getElementById('transfer-product-select');
    const transferBatchSelect = document.getElementById('transfer-batch-select');
    const transferExpiryPreview = document.getElementById('transfer-expiry-preview');
    const availableStockBadge = document.getElementById('available-stock-badge');

    let mainBatchesMap = {};
    const batchesScriptEl = document.getElementById('main-batches-json');
    if (batchesScriptEl) {
        try {
            mainBatchesMap = JSON.parse(batchesScriptEl.textContent || '{}') || {};
        } catch (e) { mainBatchesMap = {}; }
    }

    const cachedTransferOptions = transferProductSelect
        ? Array.from(transferProductSelect.options).filter(o => o.value !== '').map(o => ({
            value: o.value,
            name: o.dataset.name || o.textContent.trim(),
            categoryName: o.dataset.categoryName || '',
            categoryId: o.dataset.categoryId || '',
            stockMain: parseInt(o.dataset.stockMain) || 0,
            stockBranch: parseInt(o.dataset.stockBranch) || 0,
            selected: o.selected
        }))
        : [];

    const dispatchCart = [];

    function renderBatchSelectorForProduct(prodId, preselectBatchId) {
        if (!transferBatchSelect) return;
        const batches = mainBatchesMap[String(prodId)] || [];
        const prevVal = preselectBatchId || transferBatchSelect.value || '';
        transferBatchSelect.innerHTML = '<option value="">Auto: Earliest Expiry First (FEFO)</option>';

        batches.forEach((b, idx) => {
            const opt = document.createElement('option');
            opt.value = String(b.id);
            const tag = idx === 0 ? '1st Earliest - FEFO' : `#${idx + 1}`;
            opt.textContent = `${tag}: Exp ${b.expiry_date} (${b.main_remaining} pcs left)`;
            opt.dataset.expiry = b.expiry_date;
            opt.dataset.remaining = b.main_remaining;
            if (prevVal && String(b.id) === String(prevVal)) {
                opt.selected = true;
            }
            transferBatchSelect.appendChild(opt);
        });

        if (transferExpiryPreview) {
            if (batches.length) {
                transferExpiryPreview.classList.remove('d-none');
                transferExpiryPreview.innerHTML = batches.map((b, idx) =>
                    `<span class="pill ${idx === 0 ? 'pill-blue' : 'pill-neutral'}">${idx === 0 ? 'FEFO 1st: ' : ''}${b.expiry_date} (${b.main_remaining} pcs)</span>`
                ).join(' ');
            } else {
                transferExpiryPreview.classList.add('d-none');
                transferExpiryPreview.innerHTML = '';
            }
        }
    }

    function updateStockBadge() {
        if (!transferProductSelect || !availableStockBadge) return;
        const opt = transferProductSelect.selectedOptions[0];
        const maxInput = document.getElementById('transfer-quantity');
        const formEl = transferProductSelect.closest('form');
        const preBatch = formEl ? (formEl.dataset.preselectBatch || '') : '';

        if (opt && opt.value) {
            const stock = parseInt(opt.dataset.stockMain) || 0;
            availableStockBadge.textContent = `Main Stock: ${stock} units`;
            availableStockBadge.className = stock > 0 ? 'pill pill-blue' : 'pill pill-danger';
            availableStockBadge.classList.remove('d-none');
            if (maxInput) maxInput.max = stock;
            renderBatchSelectorForProduct(opt.value, preBatch);
            if (formEl) formEl.dataset.preselectBatch = '';
        } else {
            availableStockBadge.classList.add('d-none');
            if (maxInput) maxInput.removeAttribute('max');
            if (transferBatchSelect) transferBatchSelect.innerHTML = '<option value="">Auto: Earliest Expiry First (FEFO)</option>';
            if (transferExpiryPreview) {
                transferExpiryPreview.classList.add('d-none');
                transferExpiryPreview.innerHTML = '';
            }
        }
    }

    function rebuildTransferOptions(preserveSelection) {
        if (!transferProductSelect) return;
        const catId = transferCatFilter ? transferCatFilter.value : '';
        const term = transferSearchInput ? transferSearchInput.value.trim().toLowerCase() : '';
        const currentVal = preserveSelection ? transferProductSelect.value : '';

        transferProductSelect.innerHTML = '';
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.disabled = true;
        placeholder.textContent = 'Select product';
        transferProductSelect.appendChild(placeholder);

        let matchedCount = 0;
        let selectedStillExists = false;

        cachedTransferOptions.forEach(item => {
            if (catId && item.categoryId !== catId) return;
            if (term && !item.name.toLowerCase().includes(term) && !item.categoryName.toLowerCase().includes(term)) return;

            const opt = document.createElement('option');
            opt.value = item.value;
            opt.dataset.name = item.name;
            opt.dataset.categoryName = item.categoryName;
            opt.dataset.categoryId = item.categoryId;
            opt.dataset.stockMain = item.stockMain;
            opt.dataset.stockBranch = item.stockBranch;
            opt.textContent = `${item.name} (${item.categoryName}) — ${item.stockMain} units`;

            if ((currentVal && currentVal === item.value) || (!preserveSelection && item.selected)) {
                opt.selected = true;
                selectedStillExists = true;
            }
            transferProductSelect.appendChild(opt);
            matchedCount++;
        });

        if (!selectedStillExists) placeholder.selected = true;
        if (matchedCount === 0) placeholder.textContent = 'No matching products';
        updateStockBadge();
    }

    async function refreshTransferStockFromServer() {
        if (!transferProductSelect || !cachedTransferOptions.length) return;
        try {
            const res = await fetch('/api/stock-data', { cache: 'no-store' });
            if (!res.ok) return;
            const list = await res.json();
            if (!Array.isArray(list)) return;
            const byId = new Map(list.map(p => [String(p.id), p]));
            let changed = false;
            cachedTransferOptions.forEach(item => {
                const fresh = byId.get(item.value);
                if (fresh) {
                    if (Array.isArray(fresh.main_batches)) {
                        mainBatchesMap[item.value] = fresh.main_batches;
                    }
                    if (fresh.main_stock !== item.stockMain || fresh.branch_stock !== item.stockBranch) {
                        item.stockMain = Math.max(0, parseInt(fresh.main_stock) || 0);
                        item.stockBranch = Math.max(0, parseInt(fresh.branch_stock) || 0);
                        changed = true;
                    }
                }
            });
            if (changed) rebuildTransferOptions(true);
            else if (transferProductSelect.value) renderBatchSelectorForProduct(transferProductSelect.value, '');
        } catch (e) {}
    }

    function renderDispatchCart() {
        const tbody = document.querySelector('#dispatch-cart-table tbody');
        const countPill = document.getElementById('dispatch-cart-count');
        const footer = document.getElementById('dispatch-cart-footer');
        const dispatchAllBtn = document.getElementById('dispatch-all-btn');
        if (!tbody) return;

        if (countPill) {
            const totalUnits = dispatchCart.reduce((acc, it) => acc + it.quantity, 0);
            countPill.textContent = `${dispatchCart.length} item(s) · ${totalUnits} pcs`;
            countPill.className = dispatchCart.length ? 'pill pill-blue' : 'pill pill-neutral';
        }
        if (footer) footer.classList.toggle('d-none', dispatchCart.length === 0);
        if (dispatchAllBtn) dispatchAllBtn.textContent = `Dispatch All (${dispatchCart.length} Products) to Branch`;

        if (!dispatchCart.length) {
            tbody.innerHTML = '<tr id="dispatch-cart-empty"><td colspan="4" class="text-center py-4 text-muted small">Add unlimited products above to dispatch them all together in one shipment.</td></tr>';
            return;
        }
        tbody.innerHTML = '';
        dispatchCart.forEach((item, idx) => {
            const tr = document.createElement('tr');
            tr.innerHTML = `<td>
                    <div class="fw-medium small">${item.productName}</div>
                    <div class="text-muted" style="font-size: 0.72rem;">${item.categoryName}</div>
                </td>
                <td class="small text-primary">${item.batchLabel}</td>
                <td class="text-end fw-semibold tabular-nums">${item.quantity}</td>
                <td class="text-end"><button type="button" class="btn btn-sm btn-outline-danger py-0 px-1 remove-cart-item" data-idx="${idx}">&times;</button></td>`;
            tbody.appendChild(tr);
        });
        tbody.querySelectorAll('.remove-cart-item').forEach(btn => {
            btn.addEventListener('click', function() {
                const idx = parseInt(this.dataset.idx);
                if (!isNaN(idx)) {
                    dispatchCart.splice(idx, 1);
                    renderDispatchCart();
                }
            });
        });
    }

    const addCartBtn = document.getElementById('add-to-dispatch-cart-btn');
    if (addCartBtn && transferProductSelect) {
        addCartBtn.addEventListener('click', () => {
            const opt = transferProductSelect.selectedOptions[0];
            const qtyInput = document.getElementById('transfer-quantity');
            const qty = parseInt(qtyInput ? qtyInput.value : '0') || 0;
            if (!opt || !opt.value) {
                showToast('Please select a product first.', 'warning');
                return;
            }
            if (qty <= 0) {
                showToast('Please enter a valid positive quantity.', 'warning');
                if (qtyInput) qtyInput.focus();
                return;
            }

            const prodId = opt.value;
            const cachedItem = cachedTransferOptions.find(i => i.value === prodId);
            const mainAvail = cachedItem ? cachedItem.stockMain : (parseInt(opt.dataset.stockMain) || 0);
            const batchId = transferBatchSelect ? (transferBatchSelect.value || null) : null;
            let batchLabel = 'Auto: Earliest Expiry (FEFO)';
            let maxBatchAvail = mainAvail;

            if (batchId && transferBatchSelect.selectedOptions[0]) {
                const bOpt = transferBatchSelect.selectedOptions[0];
                batchLabel = `Exp ${bOpt.dataset.expiry || ''}`;
                maxBatchAvail = parseInt(bOpt.dataset.remaining) || 0;
            } else {
                const bList = mainBatchesMap[prodId] || [];
                if (bList.length) {
                    batchLabel = `Auto FEFO (${bList[0].expiry_date} 1st)`;
                }
            }

            const alreadyProductQueued = dispatchCart.filter(x => x.productId === prodId).reduce((s, x) => s + x.quantity, 0);
            if (alreadyProductQueued + qty > mainAvail) {
                showToast(`Cannot exceed Main Stock for ${opt.dataset.name}: ${mainAvail} available (${alreadyProductQueued} already queued).`, 'danger');
                return;
            }
            if (batchId) {
                const alreadyBatchQueued = dispatchCart.filter(x => x.batchId === batchId).reduce((s, x) => s + x.quantity, 0);
                if (alreadyBatchQueued + qty > maxBatchAvail) {
                    showToast(`Selected batch only has ${maxBatchAvail} units left (${alreadyBatchQueued} already queued).`, 'danger');
                    return;
                }
            }

            const existing = dispatchCart.find(x => x.productId === prodId && x.batchId === batchId);
            if (existing) {
                existing.quantity += qty;
            } else {
                dispatchCart.push({
                    productId: prodId,
                    productName: opt.dataset.name || opt.textContent,
                    categoryName: opt.dataset.categoryName || '',
                    quantity: qty,
                    batchId: batchId,
                    batchLabel: batchLabel,
                });
            }
            if (qtyInput) qtyInput.value = '';
            renderDispatchCart();
            showToast(`Added ${qty} x ${opt.dataset.name} to Dispatch List.`, 'info');
        });
    }

    const clearCartBtn = document.getElementById('clear-dispatch-cart-btn');
    if (clearCartBtn) {
        clearCartBtn.addEventListener('click', () => {
            dispatchCart.length = 0;
            renderDispatchCart();
        });
    }

    function prependTransferRowToHistory(info) {
        const tbody = document.querySelector('#dispatch-history-table tbody');
        if (!tbody || !info || !info.transfer_id) return;
        const emptyRow = tbody.querySelector('td[colspan]');
        if (emptyRow) emptyRow.closest('tr').remove();
        const tr = document.createElement('tr');
        const hasFeedbackCol = document.querySelectorAll('#dispatch-history-table thead th').length === 7;
        const expHtml = info.expiry_summary ? `<div class="small text-primary tabular-nums">Exp: ${info.expiry_summary}</div>` : '';
        const grpHtml = info.dispatch_group ? `<a href="/invoice/group/${info.dispatch_group}" class="badge text-bg-light border text-decoration-none mt-1">Batch</a>` : '';
        tr.innerHTML = hasFeedbackCol
            ? `<td class="small text-muted tabular-nums"><div>Just now</div></td>
               <td class="small fw-semibold tabular-nums"><div>${info.invoice_number}</div>${grpHtml}</td>
               <td><div class="fw-medium">${info.product_name}</div>${expHtml}</td>
               <td class="text-end fw-semibold tabular-nums">${info.quantity}</td>
               <td><span class="pill pill-warning">Pending</span></td>
               <td class="small text-muted">-</td>
               <td class="text-end"><a href="/invoice/transfer/${info.transfer_id}" class="btn btn-sm btn-outline-secondary py-0 px-2">View</a></td>`
            : `<td class="small text-muted tabular-nums"><div>Just now</div></td>
               <td class="small fw-semibold tabular-nums"><div>${info.invoice_number}</div>${grpHtml}</td>
               <td><div class="fw-medium">${info.product_name}</div>${expHtml}</td>
               <td class="text-end fw-semibold tabular-nums">${info.quantity}</td>
               <td><span class="pill pill-warning">Pending</span></td>
               <td class="text-end"><a href="/invoice/transfer/${info.transfer_id}" class="btn btn-sm btn-outline-secondary py-0 px-2">View</a></td>`;
        tbody.prepend(tr);
    }

    const dispatchAllBtn = document.getElementById('dispatch-all-btn');
    if (dispatchAllBtn) {
        dispatchAllBtn.addEventListener('click', async function() {
            if (!dispatchCart.length) return;
            const actionUrl = this.dataset.action;
            const notesVal = (document.getElementById('dispatch-cart-notes')?.value || '').trim();
            const origText = this.textContent;
            this.disabled = true;
            this.textContent = 'Dispatching...';
            try {
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                    body: JSON.stringify({
                        items: dispatchCart.map(x => ({
                            product_id: parseInt(x.productId),
                            quantity: x.quantity,
                            batch_id: x.batchId ? parseInt(x.batchId) : null,
                        })),
                        notes: notesVal,
                    }),
                });
                if (data.authExpired) {
                    showToast(data.error, 'danger');
                    setTimeout(() => { window.location.href = '/login'; }, 800);
                    return;
                }
                if (data.ok) {
                    const d = data.data || {};
                    const dispatches = Array.isArray(d.dispatches) ? d.dispatches : [];
                    dispatches.forEach(info => {
                        const cItem = cachedTransferOptions.find(i => i.value === String(info.product_id));
                        if (cItem && info.remaining_main !== undefined) cItem.stockMain = info.remaining_main;
                        if (Array.isArray(info.main_batches)) mainBatchesMap[String(info.product_id)] = info.main_batches;
                        prependTransferRowToHistory(info);
                    });
                    dispatchCart.length = 0;
                    const notesEl = document.getElementById('dispatch-cart-notes');
                    if (notesEl) notesEl.value = '';
                    renderDispatchCart();
                    rebuildTransferOptions(true);
                    const resBox = document.getElementById('multi-dispatch-result');
                    if (resBox && d.dispatch_group) {
                        resBox.classList.remove('d-none');
                        resBox.innerHTML = `<div class="alert alert-success py-1 px-2 mb-0 small d-flex justify-content-between align-items-center">
                            <span>Dispatched ${d.count} products (${d.total_units} pcs)</span>
                            <a href="/invoice/group/${d.dispatch_group}" class="btn btn-sm btn-primary py-0 px-2">Combined Invoice</a>
                        </div>`;
                    }
                    showToast(data.message, 'success');
                } else {
                    showToast(data.error || 'Multi-dispatch failed.', 'danger');
                }
            } catch (err) {
                showToast('Network error during multi-dispatch.', 'danger');
            } finally {
                this.disabled = false;
                if (dispatchCart.length) this.textContent = `Dispatch All (${dispatchCart.length} Products) to Branch`;
                else this.textContent = origText;
            }
        });
    }

    if (transferProductSelect) {
        rebuildTransferOptions(false);
        window.addEventListener('focus', refreshTransferStockFromServer);
    }
    if (transferCatFilter) transferCatFilter.addEventListener('change', () => rebuildTransferOptions(true));
    if (transferSearchInput) transferSearchInput.addEventListener('input', () => rebuildTransferOptions(true));
    if (transferProductSelect) transferProductSelect.addEventListener('change', updateStockBadge);

    // 7b. Multi-Expiry Builder Logic (/admin/expiry)
    const multiExpiryForm = document.getElementById('multi-expiry-form');
    if (multiExpiryForm) {
        const expProdSelect = document.getElementById('expiry-product-select');
        const expHint = document.getElementById('expiry-stock-hint');
        const expPurchInp = document.getElementById('expiry-purchase-input');
        const expSellInp = document.getElementById('expiry-sell-input');
        const rowsContainer = document.getElementById('expiry-rows-container');
        const addRowBtn = document.getElementById('add-expiry-row-btn');
        const totalUnitsSpan = document.getElementById('expiry-total-units');

        function recalcExpiryTotals() {
            if (!totalUnitsSpan || !rowsContainer) return;
            let sum = 0;
            rowsContainer.querySelectorAll('.expiry-row-qty').forEach(inp => {
                sum += Math.max(0, parseInt(inp.value) || 0);
            });
            totalUnitsSpan.textContent = sum;
        }

        function bindExpiryRowEvents(row) {
            const qtyInp = row.querySelector('.expiry-row-qty');
            if (qtyInp) qtyInp.addEventListener('input', recalcExpiryTotals);
            const remBtn = row.querySelector('.remove-expiry-row-btn');
            if (remBtn) {
                remBtn.addEventListener('click', () => {
                    if (rowsContainer.querySelectorAll('.expiry-entry-row').length > 1) {
                        row.remove();
                        recalcExpiryTotals();
                    }
                });
            }
        }

        if (rowsContainer) {
            rowsContainer.querySelectorAll('.expiry-entry-row').forEach(bindExpiryRowEvents);
        }

        if (addRowBtn && rowsContainer) {
            addRowBtn.addEventListener('click', () => {
                const row = document.createElement('div');
                row.className = 'row g-2 align-items-center expiry-entry-row';
                row.innerHTML = `<div class="col-sm-4">
                        <input type="date" name="expiry_date[]" class="form-control form-control-sm">
                    </div>
                    <div class="col-sm-3">
                        <input type="number" name="quantity[]" class="form-control form-control-sm expiry-row-qty" placeholder="Qty (pcs)" min="1">
                    </div>
                    <div class="col-sm-4">
                        <input type="text" class="form-control form-control-sm expiry-row-note" placeholder="Batch note (optional)">
                    </div>
                    <div class="col-sm-1 text-end">
                        <button type="button" class="btn btn-sm btn-outline-danger py-0 px-2 remove-expiry-row-btn" title="Remove row">&times;</button>
                    </div>`;
                rowsContainer.appendChild(row);
                bindExpiryRowEvents(row);
            });
        }

        if (expProdSelect) {
            expProdSelect.addEventListener('change', function() {
                const opt = this.selectedOptions[0];
                if (!opt || !opt.value) return;
                const main = parseInt(opt.dataset.main) || 0;
                const batched = parseInt(opt.dataset.batched) || 0;
                const unbatched = Math.max(0, main - batched);
                if (expPurchInp) expPurchInp.value = Number(opt.dataset.purchase || 0).toFixed(2);
                if (expSellInp) expSellInp.value = Number(opt.dataset.sell || 0).toFixed(2);
                if (expHint) {
                    expHint.classList.remove('d-none');
                    expHint.textContent = `Main Stock: ${main} | Already Batched: ${batched} | Unbatched: ${unbatched}`;
                }
            });
        }

        window.selectExpiryProduct = function(pid) {
            if (!expProdSelect) return;
            expProdSelect.value = String(pid);
            expProdSelect.dispatchEvent(new Event('change'));
            const collapseEl = document.getElementById('multiExpiryBuilder');
            if (collapseEl && !collapseEl.classList.contains('show')) {
                bootstrap.Collapse.getOrCreateInstance(collapseEl).show();
            }
            multiExpiryForm.scrollIntoView({ behavior: 'smooth', block: 'center' });
        };

        multiExpiryForm.addEventListener('submit', async function(e) {
            e.preventDefault();
            const entries = [];
            rowsContainer.querySelectorAll('.expiry-entry-row').forEach(r => {
                const d = (r.querySelector('input[type="date"]')?.value || '').trim();
                const q = parseInt(r.querySelector('.expiry-row-qty')?.value || '0') || 0;
                const n = (r.querySelector('.expiry-row-note')?.value || '').trim();
                if (d || q > 0) entries.push({ expiry_date: d, quantity: q, notes: n });
            });
            if (!entries.length) {
                showToast('Please enter at least one expiry date and quantity.', 'warning');
                return;
            }
            const btn = this.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            try {
                const data = await postJsonSafe(this.getAttribute('action'), {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                    body: JSON.stringify({
                        product_id: parseInt(expProdSelect.value),
                        assign_existing_only: document.getElementById('expiry-assign-mode')?.value === '1',
                        purchase_price: parseFloat(expPurchInp?.value || '0') || 0,
                        sell_price: parseFloat(expSellInp?.value || '0') || 0,
                        notes: (this.querySelector('input[name="notes"]')?.value || '').trim(),
                        entries: entries,
                    }),
                });
                if (data.ok) {
                    showToast(data.message, 'success');
                    setTimeout(() => { window.location.reload(); }, 550);
                } else {
                    showToast(data.error || 'Failed to save expiry batches.', 'danger');
                }
            } catch (err) {
                showToast('Network error saving expiry batches.', 'danger');
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    }

    // Smooth AJAX Single Dispatch Form ("Quick Send 1")
    document.querySelectorAll('.ajax-dispatch-form').forEach(form => {
        form.addEventListener('submit', async function(e) {
            e.preventDefault();
            const btn = this.querySelector('button[type="submit"]');
            if (btn) btn.disabled = true;
            try {
                const actionUrl = this.getAttribute('action');
                const data = await postJsonSafe(actionUrl, {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    body: new FormData(this)
                });
                if (data.authExpired) {
                    showToast(data.error, 'danger');
                    setTimeout(() => { window.location.href = '/login'; }, 800);
                    return;
                }
                if (data.ok) {
                    showToast(data.message, 'success');
                    const info = data.data || {};
                    const prodId = String(this.querySelector('[name="product_id"]').value);
                    const cachedItem = cachedTransferOptions.find(i => i.value === prodId);
                    if (cachedItem && info.remaining_main !== undefined) {
                        cachedItem.stockMain = info.remaining_main;
                    }
                    if (Array.isArray(info.main_batches)) {
                        mainBatchesMap[prodId] = info.main_batches;
                    }
                    const qtyInp = this.querySelector('[name="quantity"]');
                    const notesInp = this.querySelector('[name="notes"]');
                    if (qtyInp) qtyInp.value = '';
                    if (notesInp) notesInp.value = '';
                    rebuildTransferOptions(true);
                    prependTransferRowToHistory(info);
                } else {
                    showToast(data.error || 'Dispatch failed.', 'danger');
                }
            } catch (err) {
                showToast('Network error during dispatch.', 'danger');
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    });

    // 8. Correction form product & location selection (Main & Branch)
    const corrCatFilter = document.getElementById('corr-category-filter');
    const corrProductSelect = document.getElementById('corr-product-select');
    const corrLocationSelect = document.getElementById('corr-location-select');
    const corrCurrentQty = document.getElementById('corr-current-qty');

    const cachedCorrOptions = corrProductSelect
        ? Array.from(corrProductSelect.options).filter(o => o.value !== '').map(o => ({
            value: o.value,
            name: o.dataset.name || o.textContent.trim(),
            categoryName: o.dataset.categoryName || '',
            categoryId: o.dataset.categoryId || '',
            stockMain: parseInt(o.dataset.stockMain) || 0,
            stockBranch: parseInt(o.dataset.stockBranch) || 0
        }))
        : [];

    function updateCorrectionCurrentQty() {
        if (!corrProductSelect || !corrLocationSelect || !corrCurrentQty) return;
        const opt = corrProductSelect.selectedOptions[0];
        const loc = corrLocationSelect.value;
        if (opt && opt.value && loc) {
            corrCurrentQty.value = (loc === 'main_warehouse' ? opt.dataset.stockMain : opt.dataset.stockBranch) || 0;
        } else {
            corrCurrentQty.value = 0;
        }
    }

    function rebuildCorrectionOptions() {
        if (!corrProductSelect) return;
        const catId = corrCatFilter ? corrCatFilter.value : '';
        const loc = corrLocationSelect ? corrLocationSelect.value : 'branch_warehouse';
        const currentVal = corrProductSelect.value;

        corrProductSelect.innerHTML = '';
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.disabled = true;
        placeholder.selected = true;
        placeholder.textContent = 'Select product';
        corrProductSelect.appendChild(placeholder);

        cachedCorrOptions.forEach(item => {
            if (catId && item.categoryId !== catId) return;
            const stock = loc === 'main_warehouse' ? item.stockMain : item.stockBranch;
            const opt = document.createElement('option');
            opt.value = item.value;
            opt.dataset.categoryId = item.categoryId;
            opt.dataset.stockMain = item.stockMain;
            opt.dataset.stockBranch = item.stockBranch;
            opt.textContent = `${item.name} (${item.categoryName}) — ${stock} units`;
            if (currentVal && currentVal === item.value) {
                opt.selected = true;
                placeholder.selected = false;
            }
            corrProductSelect.appendChild(opt);
        });
        updateCorrectionCurrentQty();
    }

    if (corrProductSelect && corrLocationSelect) {
        rebuildCorrectionOptions();
        corrProductSelect.addEventListener('change', updateCorrectionCurrentQty);
        corrLocationSelect.addEventListener('change', rebuildCorrectionOptions);
        if (corrCatFilter) corrCatFilter.addEventListener('change', rebuildCorrectionOptions);
    }

    // 9. Auto dismiss flash alerts after 5s
    document.querySelectorAll('.alert-dismissible').forEach(alert => {
        setTimeout(() => {
            const bsAlert = bootstrap.Alert.getInstance(alert) || new bootstrap.Alert(alert);
            bsAlert.close();
        }, 5000);
    });

    setupTableSearch('table-search-input', 'searchable-table');
    setupCategoryFilter('filter-pills', 'filterable-item');

    // 10. Zero-Reload Real-Time In-Place Sync Polling
    const userRole = document.body.dataset.userRole;
    if (userRole === 'admin' || userRole === 'user' || userRole === 'dispatcher') {
        let baselineTransferId = null;
        let baselineNotifId = null;
        let baselineActivityId = null;

        async function syncAdminDashboardInPlace() {
            const kpiMain = document.getElementById('kpi-main-stock');
            if (!kpiMain) return;
            try {
                const res = await fetch('/api/dashboard-summary', { cache: 'no-store' });
                if (!res.ok) return;
                const d = await res.json();
                kpiMain.textContent = d.total_main_units;
                const kpiBranch = document.getElementById('kpi-branch-stock');
                if (kpiBranch) kpiBranch.textContent = d.total_branch_units;
                const kpiTotal = document.getElementById('kpi-total-units');
                if (kpiTotal) kpiTotal.textContent = d.total_units;
                const kpiLow = document.getElementById('kpi-low-stock');
                if (kpiLow) kpiLow.textContent = d.low_stock_count;
                const kpiExp = document.getElementById('kpi-expiring-stock');
                if (kpiExp) kpiExp.textContent = d.expiring_count;
                const kpiPend = document.getElementById('kpi-pending-receipts');
                if (kpiPend) kpiPend.textContent = d.pending_transfers_count;
            } catch (e) {}
        }

        async function syncAdminProductsInPlace() {
            const rows = document.querySelectorAll('[data-product-row]');
            if (!rows.length) return;
            try {
                const res = await fetch('/api/stock-data', { cache: 'no-store' });
                if (!res.ok) return;
                const list = await res.json();
                if (!Array.isArray(list)) return;
                const byId = new Map(list.map(p => [String(p.id), p]));
                rows.forEach(row => {
                    const fresh = byId.get(row.dataset.productRow);
                    if (!fresh) return;
                    const mc = row.querySelector('.main-stock-cell');
                    if (mc) mc.textContent = fresh.main_stock;
                });
            } catch (e) {}
        }

        async function syncTransfersTableInPlace() {
            const tbody = document.querySelector('#dispatch-history-table tbody');
            if (!tbody) return;
            try {
                const res = await fetch('/api/transfers', { cache: 'no-store' });
                if (!res.ok) return;
                const list = await res.json();
                if (!Array.isArray(list)) return;
                const hasFeedbackCol = document.querySelectorAll('#dispatch-history-table thead th').length === 7;
                if (!list.length) return;
                tbody.innerHTML = '';
                list.forEach(t => {
                    const tr = document.createElement('tr');
                    const invNum = t.invoice_number || `TR-${t.id}`;
                    const ts = (t.created_at || '').slice(0, 16);
                    let statusHtml = '<span class="pill pill-warning">Pending</span>';
                    if (t.status === 'received') {
                        statusHtml = `<span class="pill pill-success">Received</span><div class="small text-muted mt-1">${t.receiver_name || ''}</div>`;
                    } else if (t.status === 'not_received') {
                        statusHtml = '<span class="pill pill-danger">Not Received</span>';
                    }
                    const expHtml = t.expiry_summary ? `<div class="small text-primary tabular-nums">Exp: ${t.expiry_summary}</div>` : '';
                    const grpHtml = t.dispatch_group ? `<a href="/invoice/group/${t.dispatch_group}" class="badge text-bg-light border text-decoration-none mt-1">Batch</a>` : '';
                    tr.innerHTML = hasFeedbackCol
                        ? `<td class="small text-muted tabular-nums"><div>${ts}</div><div>${t.creator_name || ''}</div></td>
                           <td class="small fw-semibold tabular-nums"><div>${invNum}</div>${grpHtml}</td>
                           <td><div class="fw-medium">${t.product_name || ''}</div><div class="small text-muted">${t.category_name || ''}</div>${expHtml}</td>
                           <td class="text-end fw-semibold tabular-nums">${t.quantity}</td>
                           <td>${statusHtml}</td>
                           <td class="small ${t.status === 'not_received' ? 'text-danger fw-medium' : 'text-muted'}">${t.notes || '-'}</td>
                           <td class="text-end"><a href="/invoice/transfer/${t.id}" class="btn btn-sm btn-outline-secondary py-0 px-2">View</a></td>`
                        : `<td class="small text-muted tabular-nums"><div>${ts}</div><div>${t.creator_name || ''}</div></td>
                           <td class="small fw-semibold tabular-nums"><div>${invNum}</div>${grpHtml}</td>
                           <td><div class="fw-medium">${t.product_name || ''}</div><div class="small text-muted">${t.category_name || ''}</div>${expHtml}</td>
                           <td class="text-end fw-semibold tabular-nums">${t.quantity}</td>
                           <td>${statusHtml}</td>
                           <td class="text-end"><a href="/invoice/transfer/${t.id}" class="btn btn-sm btn-outline-secondary py-0 px-2">View</a></td>`;
                    tbody.appendChild(tr);
                });
            } catch (e) {}
        }

        async function syncPendingDeliveriesInPlace() {
            const pendingTbody = document.querySelector('#pending-receive-table tbody');
            if (!pendingTbody) return;
            try {
                const res = await fetch('/api/pending-transfers', { cache: 'no-store' });
                if (!res.ok) return;
                const list = await res.json();
                if (!Array.isArray(list)) return;
                const badge = document.getElementById('pending-page-badge');
                if (badge) {
                    badge.textContent = list.length > 0 ? `${list.length} awaiting confirmation` : '0 pending';
                    badge.className = list.length > 0 ? 'pill pill-blue' : 'pill pill-neutral';
                }
                if (!list.length) {
                    pendingTbody.innerHTML = '<tr><td colspan="7" class="text-center py-4 text-muted">No pending deliveries from Main Warehouse.</td></tr>';
                    return;
                }
                // Only add missing rows cleanly so active modals aren't torn down mid-typing
                const emptyRow = pendingTbody.querySelector('td[colspan]');
                if (emptyRow) emptyRow.closest('tr').remove();
                list.forEach(t => {
                    if (document.getElementById(`receive-row-${t.id}`)) return;
                    const tr = document.createElement('tr');
                    tr.id = `receive-row-${t.id}`;
                    const invNum = t.invoice_number || `TR-${t.id}`;
                    const expHtml = t.expiry_summary ? `<div class="small text-primary tabular-nums">Exp: ${t.expiry_summary}</div>` : '';
                    tr.innerHTML = `<td class="small text-muted tabular-nums">${(t.created_at || '').slice(0, 16)}</td>
                        <td class="small fw-semibold tabular-nums">${invNum}</td>
                        <td class="fw-medium"><div>${t.product_name || ''}</div>${expHtml}</td>
                        <td><span class="pill pill-neutral">${t.category_name || ''}</span></td>
                        <td class="text-end fw-semibold tabular-nums">${t.quantity}</td>
                        <td class="small text-muted">${t.notes || '-'}</td>
                        <td class="text-end">
                            <form method="POST" action="/user/receive/${t.id}" class="ajax-receive-form d-inline" data-transfer-id="${t.id}">
                                <input type="hidden" name="action" value="received">
                                <button type="submit" class="btn btn-sm btn-primary py-1 px-2">Received</button>
                            </form>
                        </td>`;
                    pendingTbody.prepend(tr);
                });
            } catch (e) {}
        }

        async function pollLiveStatus() {
            if (document.hidden) return;
            try {
                const res = await fetch('/api/live-status', { cache: 'no-store' });
                if (!res.ok) return;
                const ct = res.headers.get('content-type') || '';
                if (!ct.includes('application/json')) return;
                const data = await res.json();

                if (data.role === 'user') {
                    const badge = document.getElementById('nav-receive-badge');
                    if (badge) {
                        badge.textContent = data.pending_count;
                        badge.classList.toggle('d-none', data.pending_count === 0);
                    }
                    const btnBadge = document.getElementById('btn-receive-badge');
                    if (btnBadge) {
                        btnBadge.textContent = data.pending_count;
                        btnBadge.classList.toggle('d-none', data.pending_count === 0);
                    }
                    const kpiPend = document.getElementById('kpi-pending-count');
                    if (kpiPend) kpiPend.textContent = data.pending_count;
                } else if (data.role === 'admin') {
                    const badge = document.getElementById('nav-alerts-badge');
                    if (badge) {
                        badge.textContent = data.unread_count;
                        badge.classList.toggle('d-none', data.unread_count === 0);
                    }
                }

                if (baselineTransferId === null) {
                    baselineTransferId = data.latest_transfer_id;
                } else if (data.latest_transfer_id > baselineTransferId) {
                    baselineTransferId = data.latest_transfer_id;
                    if (typeof refreshTransferStockFromServer === 'function') {
                        refreshTransferStockFromServer();
                    }
                    syncPendingDeliveriesInPlace();
                    syncTransfersTableInPlace();
                    if (data.role === 'user') {
                        showToast('New shipment dispatched from Main Warehouse!', 'warning');
                    }
                }

                if (data.role === 'admin') {
                    if (baselineNotifId === null) {
                        baselineNotifId = data.latest_notif_id;
                    } else if (data.latest_notif_id > baselineNotifId) {
                        baselineNotifId = data.latest_notif_id;
                        if (Date.now() - (window.__ssLastMutationAt || 0) > 3000) {
                            showToast('New user alert or daily sheet received!', 'warning');
                        }
                    }
                }

                const actId = data.latest_activity_id || 0;
                if (baselineActivityId === null) {
                    baselineActivityId = actId;
                } else if (actId > baselineActivityId) {
                    baselineActivityId = actId;
                    syncAdminDashboardInPlace();
                    syncAdminProductsInPlace();
                    syncTransfersTableInPlace();
                    syncPendingDeliveriesInPlace();
                }
            } catch (e) {}
        }

        pollLiveStatus();
        setInterval(pollLiveStatus, 3000);
    }
});
