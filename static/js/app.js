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

function setupTableSearch(searchInputId, tableId) {
    const searchInput = document.getElementById(searchInputId);
    const table = document.getElementById(tableId);
    if (!searchInput || !table) return;

    searchInput.addEventListener('input', function() {
        const term = this.value.trim().toLowerCase();
        const rows = table.querySelectorAll('tbody tr');
        rows.forEach(row => {
            const text = row.innerText.toLowerCase();
            row.style.display = text.includes(term) ? '' : 'none';
        });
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
                if (filter === 'all' || item.dataset.category === filter) {
                    item.style.display = '';
                } else {
                    item.style.display = 'none';
                }
            });
        });
    });
}

document.addEventListener('DOMContentLoaded', function() {
    // Inventory auto-calculation
    document.querySelectorAll('.inventory-row').forEach(row => {
        ['.inv-day-received', '.inv-sold', '.inv-night-received'].forEach(selector => {
            const el = row.querySelector(selector);
            if (el) {
                el.addEventListener('input', () => calculateRowClosing(row));
            }
        });
        calculateRowClosing(row);
    });

    // Transfer form logic
    const transferCatFilter = document.getElementById('transfer-category-filter');
    const transferProductSelect = document.getElementById('transfer-product-select');
    const fromLocationSelect = document.getElementById('from-location-select');
    const toLocationSelect = document.getElementById('to-location-select');
    const availableStockBadge = document.getElementById('available-stock-badge');

    function updateStockBadge() {
        if (!transferProductSelect || !availableStockBadge || !fromLocationSelect) return;
        const opt = transferProductSelect.selectedOptions[0];
        const fromLoc = fromLocationSelect.value;
        const maxInput = document.getElementById('transfer-quantity');

        if (fromLoc === 'main_warehouse') {
            availableStockBadge.textContent = 'Main Warehouse: Unlimited';
            availableStockBadge.className = 'pill pill-blue';
            availableStockBadge.classList.remove('d-none');
            if (maxInput) maxInput.removeAttribute('max');
        } else if (opt && opt.value) {
            let stock = 0;
            if (fromLoc === 'branch_warehouse') {
                stock = parseInt(opt.dataset.stockBranch) || 0;
            } else if (fromLoc === 'floor') {
                stock = parseInt(opt.dataset.stockFloor) || 0;
            }
            availableStockBadge.textContent = `Available: ${stock} units`;
            availableStockBadge.className = 'pill pill-neutral';
            availableStockBadge.classList.remove('d-none');
            if (maxInput) maxInput.max = stock;
        } else {
            availableStockBadge.classList.add('d-none');
        }
    }

    if (transferCatFilter && transferProductSelect) {
        transferCatFilter.addEventListener('change', function() {
            const catId = this.value;
            Array.from(transferProductSelect.options).forEach(opt => {
                if (!opt.value) return;
                opt.style.display = (!catId || opt.dataset.categoryId === catId) ? '' : 'none';
            });
            transferProductSelect.value = '';
            updateStockBadge();
        });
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
            updateStockBadge();
        });
    }

    if (transferProductSelect) {
        transferProductSelect.addEventListener('change', updateStockBadge);
        updateStockBadge();
    }

    // Correction form product & location selection
    const corrProductSelect = document.getElementById('corr-product-select');
    const corrLocationSelect = document.getElementById('corr-location-select');
    const corrCurrentQty = document.getElementById('corr-current-qty');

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
        }
    }

    if (corrProductSelect && corrLocationSelect) {
        corrProductSelect.addEventListener('change', updateCorrectionCurrentQty);
        corrLocationSelect.addEventListener('change', updateCorrectionCurrentQty);
    }

    // Auto dismiss alerts after 5 seconds
    document.querySelectorAll('.alert-dismissible').forEach(alert => {
        setTimeout(() => {
            const bsAlert = bootstrap.Alert.getInstance(alert) || new bootstrap.Alert(alert);
            bsAlert.close();
        }, 5000);
    });

    setupTableSearch('table-search-input', 'searchable-table');
    setupCategoryFilter('filter-pills', 'filterable-item');
});
