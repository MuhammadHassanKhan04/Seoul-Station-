/**
 * Seoul Station Stock Management - Frontend Script
 */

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

    const runSearch = () => {
        const term = searchInput.value.trim().toLowerCase();
        const rows = table.querySelectorAll('tbody tr');
        rows.forEach(row => {
            const nameCell = row.querySelector('.product-name-cell');
            const text = (nameCell ? nameCell.textContent : row.textContent).toLowerCase();
            row.dataset.searchHidden = (!term || text.includes(term)) ? '0' : '1';
        });
        applyTableRowVisibility(table);
    };

    searchInput.addEventListener('input', runSearch);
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
    // 1. Inventory auto-calculation
    document.querySelectorAll('.inventory-row').forEach(row => {
        ['.inv-day-received', '.inv-sold', '.inv-night-received'].forEach(selector => {
            const el = row.querySelector(selector);
            if (el) {
                el.addEventListener('input', () => calculateRowClosing(row));
            }
        });
        calculateRowClosing(row);
    });

    // 2. Transfer form logic (Admin & Staff) - cross-browser reliable option rebuilding + exact stock display
    const transferCatFilter = document.getElementById('transfer-category-filter');
    const transferSearchInput = document.getElementById('transfer-product-search');
    const transferProductSelect = document.getElementById('transfer-product-select');
    const fromLocationSelect = document.getElementById('from-location-select');
    const toLocationSelect = document.getElementById('to-location-select');
    const availableStockBadge = document.getElementById('available-stock-badge');

    const cachedTransferOptions = transferProductSelect
        ? Array.from(transferProductSelect.options).filter(o => o.value !== '').map(o => ({
            value: o.value,
            name: o.dataset.name || o.textContent.trim(),
            categoryName: o.dataset.categoryName || '',
            categoryId: o.dataset.categoryId || '',
            stockMain: parseInt(o.dataset.stockMain) || 0,
            stockBranch: parseInt(o.dataset.stockBranch) || 0,
            stockFloor: parseInt(o.dataset.stockFloor) || 0,
            selected: o.selected
        }))
        : [];

    function getSourceLocation() {
        if (fromLocationSelect) return fromLocationSelect.value;
        return transferProductSelect ? (transferProductSelect.dataset.defaultLocation || 'branch_warehouse') : 'branch_warehouse';
    }

    function getStockForLocation(item, loc) {
        if (loc === 'main_warehouse') return item.stockMain;
        if (loc === 'branch_warehouse') return item.stockBranch;
        if (loc === 'floor') return item.stockFloor;
        return 0;
    }

    function updateStockBadge() {
        if (!transferProductSelect || !availableStockBadge) return;
        const opt = transferProductSelect.selectedOptions[0];
        const fromLoc = getSourceLocation();
        const maxInput = document.getElementById('transfer-quantity');

        if (opt && opt.value) {
            let stock = 0;
            if (fromLoc === 'main_warehouse') stock = parseInt(opt.dataset.stockMain) || 0;
            else if (fromLoc === 'branch_warehouse') stock = parseInt(opt.dataset.stockBranch) || 0;
            else if (fromLoc === 'floor') stock = parseInt(opt.dataset.stockFloor) || 0;

            availableStockBadge.textContent = `Available: ${stock} units`;
            availableStockBadge.className = stock > 0 ? 'pill pill-blue' : 'pill pill-danger';
            availableStockBadge.classList.remove('d-none');
            if (maxInput) {
                maxInput.max = stock;
            }
        } else {
            availableStockBadge.classList.add('d-none');
            if (maxInput) maxInput.removeAttribute('max');
        }
    }

    function rebuildTransferOptions(preserveSelection) {
        if (!transferProductSelect) return;
        const catId = transferCatFilter ? transferCatFilter.value : '';
        const term = transferSearchInput ? transferSearchInput.value.trim().toLowerCase() : '';
        const fromLoc = getSourceLocation();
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

            const stock = getStockForLocation(item, fromLoc);
            const opt = document.createElement('option');
            opt.value = item.value;
            opt.dataset.categoryId = item.categoryId;
            opt.dataset.stockMain = item.stockMain;
            opt.dataset.stockBranch = item.stockBranch;
            opt.dataset.stockFloor = item.stockFloor;
            opt.textContent = `${item.name} (${item.categoryName}) — ${stock} units`;

            if ((currentVal && currentVal === item.value) || (!preserveSelection && item.selected)) {
                opt.selected = true;
                selectedStillExists = true;
            }
            transferProductSelect.appendChild(opt);
            matchedCount++;
        });

        if (!selectedStillExists) {
            placeholder.selected = true;
        }
        if (matchedCount === 0) {
            placeholder.textContent = 'No matching products';
        }
        updateStockBadge();
    }

    if (transferProductSelect) {
        rebuildTransferOptions(false);
    }
    if (transferCatFilter) {
        transferCatFilter.addEventListener('change', () => rebuildTransferOptions(true));
    }
    if (transferSearchInput) {
        transferSearchInput.addEventListener('input', () => rebuildTransferOptions(true));
    }
    if (fromLocationSelect && toLocationSelect) {
        fromLocationSelect.addEventListener('change', function() {
            const from = this.value;
            Array.from(toLocationSelect.options).forEach(opt => {
                if (opt.value === from) {
                    opt.disabled = true;
                    opt.style.display = 'none';
                } else {
                    opt.disabled = false;
                    opt.style.display = '';
                }
            });
            if (from === 'main_warehouse') {
                toLocationSelect.value = 'branch_warehouse';
            } else if (from === 'branch_warehouse') {
                toLocationSelect.value = 'floor';
            }
            rebuildTransferOptions(true);
        });
    }
    if (transferProductSelect) {
        transferProductSelect.addEventListener('change', updateStockBadge);
    }

    // 3. Correction form product & location selection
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
            stockBranch: parseInt(o.dataset.stockBranch) || 0,
            stockFloor: parseInt(o.dataset.stockFloor) || 0
        }))
        : [];

    function updateCorrectionCurrentQty() {
        if (!corrProductSelect || !corrLocationSelect || !corrCurrentQty) return;
        const opt = corrProductSelect.selectedOptions[0];
        const loc = corrLocationSelect.value;
        if (opt && opt.value && loc) {
            let qty = 0;
            if (loc === 'main_warehouse') qty = opt.dataset.stockMain || 0;
            if (loc === 'branch_warehouse') qty = opt.dataset.stockBranch || 0;
            if (loc === 'floor') qty = opt.dataset.stockFloor || 0;
            corrCurrentQty.value = qty;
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
            const stock = getStockForLocation(item, loc);
            const opt = document.createElement('option');
            opt.value = item.value;
            opt.dataset.categoryId = item.categoryId;
            opt.dataset.stockMain = item.stockMain;
            opt.dataset.stockBranch = item.stockBranch;
            opt.dataset.stockFloor = item.stockFloor;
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
        if (corrCatFilter) {
            corrCatFilter.addEventListener('change', rebuildCorrectionOptions);
        }
    }

    // 4. Auto dismiss alerts after 5 seconds
    document.querySelectorAll('.alert-dismissible').forEach(alert => {
        setTimeout(() => {
            const bsAlert = bootstrap.Alert.getInstance(alert) || new bootstrap.Alert(alert);
            bsAlert.close();
        }, 5000);
    });

    setupTableSearch('table-search-input', 'searchable-table');
    setupCategoryFilter('filter-pills', 'filterable-item');

    // 5. Cross-browser real-time sync polling
    const userRole = document.body.dataset.userRole;
    if (userRole === 'admin' || userRole === 'user') {
        let baselineTransferId = null;
        let baselineNotifId = null;
        const path = window.location.pathname;
        const isInventoryForm = path.includes('/inventory');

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
                    if (baselineTransferId === null) {
                        baselineTransferId = data.latest_transfer_id;
                    } else if (data.latest_transfer_id > baselineTransferId) {
                        baselineTransferId = data.latest_transfer_id;
                        if (isInventoryForm) {
                            const banner = document.getElementById('live-sync-banner');
                            const text = document.getElementById('live-sync-text');
                            if (banner && text) {
                                text.textContent = 'New stock dispatched by Admin. Save your shift counts or check Receive Stock.';
                                banner.classList.remove('d-none');
                                banner.classList.add('d-flex');
                            }
                        } else if (path.includes('/user/dashboard') || path.includes('/user/receive') || path.includes('/user/transfer')) {
                            window.location.reload();
                        }
                    }
                } else if (data.role === 'admin') {
                    const badge = document.getElementById('nav-alerts-badge');
                    if (badge) {
                        badge.textContent = data.unread_count;
                        badge.classList.toggle('d-none', data.unread_count === 0);
                    }
                    if (baselineNotifId === null) {
                        baselineNotifId = data.latest_notif_id;
                    } else if (data.latest_notif_id > baselineNotifId) {
                        baselineNotifId = data.latest_notif_id;
                        if (!isInventoryForm && (path.includes('/admin/dashboard') || path.includes('/admin/transfer') || path.includes('/admin/notifications'))) {
                            window.location.reload();
                        }
                    }
                }
            } catch (e) {
                // Ignore transient network errors during polling
            }
        }

        pollLiveStatus();
        setInterval(pollLiveStatus, 4000);
    }
});
