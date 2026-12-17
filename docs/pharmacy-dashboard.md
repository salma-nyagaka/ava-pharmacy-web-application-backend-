# Pharmacy overview

The admin home at `/admin/dashboard` is a read-only overview. It links to the existing order, prescription, and store/batch stock workflows. Other roles retain their existing workspaces; the new APIs require an authenticated, active administrator.

## APIs and definitions

- `GET /api/admin/overview/?range=7` accepts periods of 1, 7, or 30 calendar days, including today in `settings.TIME_ZONE` (Africa/Nairobi).
- `GET /api/admin/overview/orders/` returns five orders per page. Supported filters are `search`, `status`, `ordering`, `page`, `range`, `bucket=collected`, and an optional `day=YYYY-MM-DD` within the selected period.
- The existing API aliases under `/api/v1/`, `/avapharmacy/api/`, and `/avapharmacy/api/v1/` also support these endpoints.
- Responses use the existing JSON envelope and `Cache-Control: private, no-store`.

**Sales:** one earliest succeeded, dated payment intent per paid or refunded order; the intent amount is used instead of the order's creation-date total. Repeated successful payment attempts do not multiply the amount. A dated `payment_succeeded` audit event is the fallback for legacy records without a dated intent. The dashboard uses KES, matching the current payment model; deployments can set `DASHBOARD_CURRENCY` in Django settings. Other currencies and receipts with unknown dates are excluded and counted in a visible data-quality notice.

**Refunds:** full externally recorded refunds are deducted on the first `refunded` audit event date, using the collected amount. The original collection remains in its original period. A requested or approved return does not establish a completed refund. Undated refunds are flagged rather than assigned the last modification date. The overview covers pharmacy orders; consultation and laboratory revenue remain in their existing reports.

**Current work:** pending, paid, and processing orders; pending prescriptions; and distinct active medicine variants with a usable low-stock batch. These counts are independent of the selected sales period. Overdue work means at least 24 hours since submission or creation.

**Stock:** alert queries exclude inactive variants, products, store listings, and stores, as well as damaged stock. Low stock is a nonempty usable batch at or below its threshold (or reorder level when the threshold is zero). Expired and expiring-within-30-days alerts count batches with stock remaining. `attention=low|expired|expiring|out` on the stock-record API uses the same definitions as the overview.

## Interface

The main navigation shows Home, Orders, Prescriptions, Inventory, and Reports. Existing administrative destinations remain under More tools, and settings are in the profile disclosure. The overview provides date controls, actionable alerts, a keyboard-accessible sales chart with a table alternative, paginated order search, status and sort controls, separate retry states, responsive order cards, and reduced-motion support. Search, filters, and pagination are encoded in the URL and retained when returning from an order opened in the overview.

## Validation

Run `python manage.py test apps.orders.tests.test_dashboard apps.products.tests.test_stock_records_api` against the project's test database. The dashboard tests cover calendar boundaries, payment-date attribution, refunds, currency exclusions, retries, pagination, search, permissions, stock drill-down consistency, and bounded order-list query counts. No database migration is required by this change.

The frontend uses the existing React/Vite stack and has no new package dependencies. Run `npm run build` in the sibling frontend checkout. Browser verification uses an isolated temporary SQLite database with synthetic records, never the normal application database.
