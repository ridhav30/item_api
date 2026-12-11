"""Tills (shifts) of the POS app: POS Opening Entry when opened, POS Closing Entry when closed.

shift_id is the app's unique id for a till and is stored on both entries, so sending a till again
returns its entries instead of creating new ones.
"""

import datetime

import frappe
from frappe import _
from frappe.utils import cstr, flt, get_datetime, getdate, now_datetime
from frappe.utils.data import convert_utc_to_system_timezone
from frappe.utils.synchronization import filelock

MAX_SHIFTS = 100


def sync_shifts():
	from item_api.pos import get_invoice_doctype, get_user_counter

	counter = get_user_counter()
	if not counter:
		frappe.throw(_("This API key is not linked to an enabled POS Counter"))
	if get_invoice_doctype() != "Sales Invoice":
		frappe.throw(_("Tills need POS Settings > Invoice Type to be Sales Invoice"))

	body = frappe.request.get_json(silent=True)
	shifts = body.get("shifts") if isinstance(body, dict) else body
	if not isinstance(shifts, list) or not shifts:
		frappe.throw(_('Send {"shifts": [...]} with Content-Type: application/json'))
	if len(shifts) > MAX_SHIFTS:
		frappe.throw(_("Send at most {0} shifts in one request").format(MAX_SHIFTS))

	# oldest first, as a till can only open once the one before it is closed
	order = sorted(
		range(len(shifts)),
		key=lambda i: cstr(shifts[i].get("period_start_date")) if isinstance(shifts[i], dict) else "",
	)
	results = {}
	for i in order:
		results[i] = process_shift(shifts[i], counter)
	return [results[i] for i in range(len(shifts))]


def process_shift(shift, counter):
	shift_id = cstr(shift.get("shift_id")) if isinstance(shift, dict) else ""
	try:
		check_shift(shift, counter)
		with filelock(f"pos_shift_{frappe.scrub(shift_id)}", timeout=60):
			result = open_and_close(shift, counter)
			# each till is saved on its own, so a later failure cannot undo it
			frappe.db.commit()
		return result
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(title="POS shift rejected", message=f"{frappe.get_traceback()}\n\n{frappe.as_json(shift)}")
		return {"shift_id": shift_id or None, "error": frappe.utils.strip_html(cstr(e))}


def check_shift(shift, counter):
	if not isinstance(shift, dict) or not shift.get("shift_id"):
		frappe.throw(_("shift_id is required"))
	if shift.get("status") not in ("Open", "Closed"):
		frappe.throw(_("status must be Open or Closed"))
	if not shift.get("period_start_date"):
		frappe.throw(_("period_start_date is required"))
	if shift.get("pos_profile") not in (None, "", counter.pos_profile):
		frappe.throw(_("POS Profile {0} does not belong to counter {1}").format(shift["pos_profile"], counter.name))
	if shift.get("counter_code") not in (None, "", counter.name):
		frappe.throw(_("This API key belongs to counter {0}, not {1}").format(counter.name, shift["counter_code"]))


def open_and_close(shift, counter):
	shift_id = cstr(shift["shift_id"])
	opening = find_entry("POS Opening Entry", shift_id) or create_opening(shift, counter)
	result = {"shift_id": shift_id, "opening_entry": opening}

	if shift["status"] == "Closed":
		result["closing_entry"] = find_entry("POS Closing Entry", shift_id) or create_closing(
			shift, counter, opening
		)
	elif closing := find_entry("POS Closing Entry", shift_id):
		result["closing_entry"] = closing
	return result


def find_entry(doctype, shift_id):
	return frappe.db.get_value(doctype, {"pos_shift": shift_id, "docstatus": 1})


def create_opening(shift, counter):
	profile = frappe.get_cached_doc("POS Profile", counter.pos_profile)
	start = to_site_time(shift["period_start_date"])

	if not shift.get("balance_details"):
		frappe.throw(_("balance_details is required to open a till"))

	doc = frappe.new_doc("POS Opening Entry")
	doc.update(
		{
			"pos_shift": cstr(shift["shift_id"]),
			"pos_profile": profile.name,
			"company": profile.company,
			"user": frappe.session.user,
			"period_start_date": start,
			"posting_date": getdate(start),
			"set_posting_date": 1,
		}
	)
	for row in shift.get("balance_details") or []:
		doc.append(
			"balance_details",
			{"mode_of_payment": row["mode_of_payment"], "opening_amount": flt(row.get("opening_amount"))},
		)
	save_as_system(doc)
	return doc.name


def create_closing(shift, counter, opening_name):
	opening = frappe.get_doc("POS Opening Entry", opening_name)
	if opening.status != "Open":
		frappe.throw(_("POS Opening Entry {0} is {1}, not open").format(opening.name, opening.status))

	invoices = get_shift_invoices(shift, opening)
	end = to_site_time(shift["period_end_date"]) if shift.get("period_end_date") else now_datetime()

	doc = frappe.new_doc("POS Closing Entry")
	doc.update(
		{
			"pos_shift": cstr(shift["shift_id"]),
			"pos_opening_entry": opening.name,
			"pos_profile": opening.pos_profile,
			"company": opening.company,
			"user": opening.user,
			"period_start_date": opening.period_start_date,
			"period_end_date": end,
			"posting_date": getdate(end),
			"posting_time": end.strftime("%H:%M:%S"),
			"grand_total": sum(flt(d.grand_total) for d in invoices),
			"net_total": sum(flt(d.net_total) for d in invoices),
			"total_quantity": sum(flt(d.total_qty) for d in invoices),
			"total_taxes_and_charges": sum(flt(d.total_taxes_and_charges) for d in invoices),
		}
	)
	for d in invoices:
		doc.append(
			"sales_invoices",
			{
				"sales_invoice": d.name,
				"posting_date": d.posting_date,
				"customer": d.customer,
				"grand_total": d.grand_total,
				"is_return": d.is_return,
				"return_against": d.return_against,
			},
		)
	for row in get_taxes(invoices):
		doc.append("taxes", {"account_head": row.account_head, "amount": row.tax_amount})
	for row in get_payment_rows(shift, opening, invoices):
		doc.append("payment_reconciliation", row)

	# the POS flag was left off when the sales were saved; mark them now that they join a closing entry
	for d in invoices:
		frappe.db.set_value("Sales Invoice", d.name, "is_created_using_pos", 1, update_modified=False)

	save_as_system(doc)
	return doc.name


def get_shift_invoices(shift, opening):
	po_nos = [cstr(p) for p in shift.get("invoices") or []]
	if not po_nos:
		frappe.throw(_("A closed till needs the list of its invoices"))

	found = frappe.get_all(
		"Sales Invoice",
		filters={"po_no": ["in", po_nos], "docstatus": ["<", 2]},
		fields=[
			"name", "po_no", "docstatus", "owner", "pos_profile", "is_pos", "pos_closing_entry",
			"customer", "posting_date", "grand_total", "net_total", "total_qty",
			"total_taxes_and_charges", "change_amount", "account_for_change_amount",
			"is_return", "return_against",
		],
	)
	by_po = {d.po_no: d for d in found}

	problems = []
	if missing := [p for p in po_nos if p not in by_po]:
		problems.append(_("not in ERPNext yet: {0}").format(", ".join(missing)))
	if drafts := [p for p, d in by_po.items() if d.docstatus != 1]:
		problems.append(_("not submitted: {0}").format(", ".join(drafts)))
	if other := [p for p, d in by_po.items() if d.owner != opening.user or d.pos_profile != opening.pos_profile]:
		problems.append(_("made by another counter: {0}").format(", ".join(other)))
	if closed := [p for p, d in by_po.items() if d.pos_closing_entry]:
		problems.append(_("already in a closing entry: {0}").format(", ".join(closed)))
	if problems:
		frappe.throw(_("Invoices of this till are {0}").format("; ".join(problems)))

	invoices = [by_po[p] for p in po_nos]
	for d in invoices:
		d.doctype = "Sales Invoice"
	return invoices


def get_taxes(invoices):
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_taxes

	return get_taxes(invoices)


def get_payment_rows(shift, opening, invoices):
	"""Expected is worked out from the opening amounts and the invoices; closing is what the cashier counted."""
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_payments

	opened = {d.mode_of_payment: flt(d.opening_amount) for d in opening.balance_details}
	sold = {d.mode_of_payment: flt(d.amount) for d in get_payments(invoices)}
	counted = {
		d["mode_of_payment"]: flt(d.get("closing_amount"))
		for d in shift.get("payment_reconciliation") or []
		if d.get("closing_amount") is not None
	}

	rows = []
	for mode in dict.fromkeys([*opened, *sold, *counted]):
		expected = opened.get(mode, 0) + sold.get(mode, 0)
		closing = counted.get(mode, expected)
		rows.append(
			{
				"mode_of_payment": mode,
				"opening_amount": opened.get(mode, 0),
				"expected_amount": expected,
				"closing_amount": closing,
				"difference": closing - expected,
			}
		)
	return rows


def save_as_system(doc):
	"""Insert and submit as Administrator: a counter may not create these entries itself.

	This only runs after sync_shifts has checked that the request comes from the counter's own API key.
	The cashier stays the entry's user.
	"""
	api_user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		doc.insert()
		doc.submit()
	finally:
		frappe.set_user(api_user)


def to_site_time(value):
	"""An ISO time from the app (usually UTC, ending in Z) as a naive time in the site's time zone."""
	moment = datetime.datetime.fromisoformat(cstr(value).replace("Z", "+00:00"))
	if moment.tzinfo is None:
		return get_datetime(moment)
	utc = moment.astimezone(datetime.timezone.utc).replace(tzinfo=None)
	return convert_utc_to_system_timezone(utc).replace(tzinfo=None)
