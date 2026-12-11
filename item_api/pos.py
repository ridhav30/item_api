"""POS invoices pushed by an external system, created in the background queue.

po_no is the external unique id of a receipt: sending it again never creates a second invoice.
"""

import time

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt
from frappe.utils.background_jobs import is_job_enqueued
from frappe.utils.synchronization import filelock

MAX_BATCH = 500
STATUS_TTL = 7 * 24 * 60 * 60
WAIT_SECONDS = 60  # how long a request waits for its queued jobs


@frappe.whitelist(methods=["POST"])
def create_pos_invoices():
	"""Accept {"invoices": [...]}, a JSON array or a single receipt, and queue one job for each.

	Waits for the jobs, then answers {po_no, name} for each invoice that exists and
	{po_no, error} for the rest, which is what the POS app reads.
	"""
	frappe.has_permission(get_invoice_doctype(), "create", throw=True)

	receipts = frappe.request.get_json(silent=True)
	if isinstance(receipts, dict):
		receipts = receipts["invoices"] if "invoices" in receipts else [receipts]
	if not isinstance(receipts, list) or not receipts:
		frappe.throw(_("Send a JSON array of invoices with Content-Type: application/json"))
	if len(receipts) > MAX_BATCH:
		frappe.throw(_("Send at most {0} invoices in one request").format(MAX_BATCH))

	counter = get_user_counter()
	return wait_for_results([queue_receipt(r, counter) for r in receipts])


@frappe.whitelist(methods=["GET"])
def get_pos_invoice_status(po_no):
	"""Result of a queued receipt: queued, created, failed or not_found."""
	doctype = get_invoice_doctype()
	frappe.has_permission(doctype, "read", throw=True)

	invoice = find_invoice(doctype, po_no)
	if invoice:
		return {"po_no": po_no, "status": "created", "doctype": doctype, "invoice": invoice}

	return frappe.cache.get_value(status_key(po_no)) or {"po_no": po_no, "status": "not_found"}


@frappe.whitelist(methods=["POST"])
def get_batch_status():
	"""Sync status of many receipts at once.

	Body: {"po_nos": ["..", ".."]}, or the same array of receipts sent to create_pos_invoices.
	"""
	doctype = get_invoice_doctype()
	frappe.has_permission(doctype, "read", throw=True)

	body = frappe.request.get_json(silent=True)
	if isinstance(body, dict):
		body = body.get("po_nos") or body.get("invoices")
	if not isinstance(body, list) or not body:
		frappe.throw(_('Send {"po_nos": [...]} or an array of invoices'))
	if len(body) > MAX_BATCH:
		frappe.throw(_("Send at most {0} invoices in one request").format(MAX_BATCH))

	po_nos = [cstr(r.get("po_no") if isinstance(r, dict) else r) for r in body]
	if not all(po_nos):
		frappe.throw(_("Every entry needs a po_no"))

	invoices = {
		d.po_no: d.name
		for d in frappe.get_all(
			doctype,
			filters={"po_no": ["in", po_nos], "is_pos": 1, "docstatus": ["<", 2]},
			fields=["name", "po_no"],
		)
	}

	results = []
	for po_no in po_nos:
		if po_no in invoices:
			results.append({"po_no": po_no, "status": "synced", "synced": True, "name": invoices[po_no]})
			continue
		cached = frappe.cache.get_value(status_key(po_no)) or {}
		if cached.get("status") == "queued":
			results.append({"po_no": po_no, "status": "pending", "synced": False})
		elif cached.get("status") == "failed":
			results.append({"po_no": po_no, "status": "failed", "synced": False, "error": cached.get("error")})
		else:
			results.append({"po_no": po_no, "status": "not_found", "synced": False})

	synced = sum(r["synced"] for r in results)
	pending = sum(r["status"] == "pending" for r in results)
	return {
		"all_synced": synced == len(results),
		"total": len(results),
		"synced": synced,
		"pending": pending,
		"not_synced": len(results) - synced - pending,
		"results": results,
	}


def queue_receipt(receipt, counter=None):
	error = check_receipt(receipt) or check_counter(receipt, counter)
	if error:
		po_no = receipt.get("po_no") if isinstance(receipt, dict) else None
		# keep the reason and what was sent, as nothing reaches the worker for a rejected receipt
		frappe.log_error(title="POS receipt rejected", message=f"{error}\n\n{frappe.as_json(receipt)}")
		if po_no:
			set_status(cstr(po_no), "failed", error=error)
		return {"po_no": po_no, "status": "failed", "error": error}

	po_no = cstr(receipt["po_no"])
	doctype = get_invoice_doctype()
	invoice = find_invoice(doctype, po_no)
	if invoice:
		# upsert that does nothing on conflict: report the existing invoice as a success, unchanged
		return {"po_no": po_no, "status": "created", "synced": True, "doctype": doctype, "invoice": invoice, "name": invoice}

	job_id = f"pos_invoice::{po_no}"
	if not is_job_enqueued(job_id):
		set_status(po_no, "queued")
		frappe.enqueue(
			"item_api.pos.process_receipt",
			queue="default",
			job_id=job_id,
			deduplicate=True,
			receipt=receipt,
		)
	return {"po_no": po_no, "status": "queued"}


def wait_for_results(results):
	"""Replace each "queued" result with the outcome of its job."""
	deadline = time.monotonic() + WAIT_SECONDS
	waiting = {i: r["po_no"] for i, r in enumerate(results) if r["status"] == "queued"}
	while waiting and time.monotonic() < deadline:
		time.sleep(0.5)
		for i, po_no in list(waiting.items()):
			# read from Redis each time, not this request's local copy
			outcome = frappe.cache.get_value(status_key(po_no), expires=True, use_local_cache=False)
			if not outcome or outcome["status"] == "queued":
				continue
			if outcome["status"] == "created":
				outcome = {**outcome, "synced": True, "name": outcome["invoice"]}
			results[i] = outcome
			del waiting[i]

	for i in waiting:
		results[i]["error"] = "Still waiting in the ERPNext queue. It will be checked on the next sync."
	return results


def check_receipt(receipt):
	"""Cheap shape checks done before queueing. Returns an error message or None."""
	if not isinstance(receipt, dict):
		return "Each invoice must be an object"
	for field in ("po_no", "customer", "items", "payments"):
		if not receipt.get(field):
			return f"{field} is required"
	for field, required in (("items", ("item_code", "qty")), ("payments", ("mode_of_payment", "amount"))):
		rows = receipt[field]
		if not isinstance(rows, list):
			return f"{field} must be an array"
		for row in rows:
			if not isinstance(row, dict) or any(row.get(key) in (None, "") for key in required):
				return f"Each row in {field} needs {' and '.join(required)}"


@frappe.whitelist(methods=["POST"])
def sync_shifts():
	"""Open and close tills: creates the POS Opening Entry and POS Closing Entry for each shift."""
	from item_api.shifts import sync_shifts as run

	return run()


def get_user_counter():
	"""The POS Counter whose API key made this request, if any."""
	return frappe.db.get_value(
		"POS Counter", {"api_user": frappe.session.user, "enabled": 1}, ["name", "pos_profile"], as_dict=True
	)


def check_counter(receipt, counter):
	"""A counter may only create invoices for itself and its own POS Profile."""
	if not counter:
		return None
	if receipt.get("pos_profile") not in (None, "", counter.pos_profile):
		return f"POS Profile {receipt['pos_profile']} does not belong to counter {counter.name}"
	for field in ("pos_counter", "counter_code"):
		if receipt.get(field) not in (None, "", counter.name):
			return f"This API key belongs to counter {counter.name}, not {receipt[field]}"
	receipt.update(pos_profile=counter.pos_profile, pos_counter=counter.name)


def process_receipt(receipt):
	"""Background job: create and submit the invoice for one receipt."""
	po_no = cstr(receipt["po_no"])
	try:
		with filelock(f"pos_invoice_{frappe.scrub(po_no)}", timeout=60):
			doctype = get_invoice_doctype()
			name = find_invoice(doctype, po_no) or create_invoice(doctype, receipt).name
			# commit inside the lock so a parallel job sees this invoice
			frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		set_status(po_no, "failed", error=frappe.utils.strip_html(cstr(e)))
		raise
	set_status(po_no, "created", doctype=doctype, invoice=name)


def create_invoice(doctype, receipt):
	check_masters(receipt)
	profile = get_pos_profile(receipt)
	check_payment_modes(receipt, profile)

	doc = frappe.new_doc(doctype)
	doc.update(
		{
			"is_pos": 1,
			"pos_profile": profile.name,
			"company": profile.company,
			"customer": receipt["customer"],
			"po_no": cstr(receipt["po_no"]),
			"remarks": get_remarks(receipt),
			"update_stock": cint(receipt.get("update_stock", 1)),
			"set_warehouse": profile.warehouse,
			"ignore_pricing_rule": 1,
			"disable_rounded_total": cint(receipt.get("disable_rounded_total")),
			"apply_discount_on": receipt.get("apply_discount_on") or "Grand Total",
			"discount_amount": flt(receipt.get("discount_amount")),
		}
	)

	# custom fields, present on Sales Invoice
	doc.pos_counter = receipt.get("pos_counter") or receipt.get("counter_code")
	doc.pos_receipt_no = receipt.get("pos_receipt_no")

	# keep the time of the sale, which may be well before it is synced
	if receipt.get("posting_date"):
		doc.set_posting_time = 1
		doc.posting_date = receipt["posting_date"]
		doc.due_date = receipt.get("due_date") or receipt["posting_date"]
		if receipt.get("posting_time"):
			doc.posting_time = receipt["posting_time"]
	if receipt.get("selling_price_list"):
		doc.selling_price_list = receipt["selling_price_list"]

	for row in receipt["items"]:
		item = {"item_code": row["item_code"], "qty": flt(row["qty"]), "warehouse": profile.warehouse}
		if row.get("uom"):
			item["uom"] = row["uom"]
		if row.get("rate") is not None:
			item["rate"] = flt(row["rate"])
		doc.append("items", item)

	# the sale is linked to its till here; the POS flag is set when the till is closed (see shifts.py),
	# so a sale can sync before its opening entry and keeps its own date and time
	doc.pos_shift = receipt.get("pos_shift")

	doc.set_missing_values()
	# set_missing_values copies update_stock from the POS Profile; the payload's value wins
	doc.update_stock = cint(receipt.get("update_stock", 1))

	# the POS worked out tax from its own copy of the template; use the same rows
	if receipt.get("taxes"):
		set_taxes(doc, receipt, profile)

	# set_missing_values loads the profile's payment modes, so replace them with what was actually paid
	doc.set("payments", [])
	for row in receipt["payments"]:
		doc.append("payments", {"mode_of_payment": row["mode_of_payment"], "amount": flt(row["amount"])})

	doc.insert()
	# docstatus 0 in the payload means keep it as a draft
	if cint(receipt.get("docstatus", 1)):
		doc.submit()
	return doc


def check_masters(receipt):
	"""Fail with a readable message when the customer or an item does not exist."""
	if not frappe.db.exists("Customer", receipt["customer"]):
		frappe.throw(_("Customer {0} does not exist").format(receipt["customer"]))
	for row in receipt["items"]:
		if not frappe.db.exists("Item", row["item_code"]):
			frappe.throw(_("Item {0} does not exist").format(row["item_code"]))


def set_taxes(doc, receipt, profile):
	cost_center = profile.get("cost_center") or frappe.get_cached_value("Company", doc.company, "cost_center")
	doc.taxes_and_charges = receipt.get("taxes_and_charges")
	doc.set("taxes", [])
	for row in receipt["taxes"]:
		doc.append(
			"taxes",
			{
				"charge_type": row.get("charge_type") or "On Net Total",
				"account_head": row["account_head"],
				"description": row.get("description") or row["account_head"],
				"rate": flt(row.get("rate")),
				"tax_amount": flt(row.get("tax_amount")),
				"row_id": row.get("row_id"),
				"included_in_print_rate": cint(row.get("included_in_print_rate")),
				"cost_center": row.get("cost_center") or cost_center,
			},
		)


def check_payment_modes(receipt, profile):
	allowed = {row.mode_of_payment for row in profile.payments}
	for row in receipt["payments"]:
		if row["mode_of_payment"] not in allowed:
			frappe.throw(
				_("Payment method {0} is not allowed in POS Profile {1}").format(
					row["mode_of_payment"], profile.name
				)
			)


def get_pos_profile(receipt):
	"""pos_profile from the payload, else the POS Counter's, else a profile named like pos_counter,
	else the only enabled one."""
	counter = receipt.get("pos_counter") or receipt.get("counter_code")
	name = receipt.get("pos_profile")
	if not name and counter:
		name = frappe.db.get_value("POS Counter", {"name": counter, "enabled": 1}, "pos_profile")
	if not name:
		if counter and frappe.db.exists("POS Profile", counter):
			name = counter
		else:
			enabled = frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name")
			if len(enabled) != 1:
				frappe.throw(_("Send pos_profile in the payload"))
			name = enabled[0]
	return frappe.get_cached_doc("POS Profile", name)


def get_remarks(receipt):
	parts = [receipt.get("remarks")]
	if receipt.get("pos_counter"):
		parts.append(f"Counter: {receipt['pos_counter']}")
	if receipt.get("pos_receipt_no"):
		parts.append(f"Receipt: {receipt['pos_receipt_no']}")
	return " | ".join(cstr(p) for p in parts if p)


def get_invoice_doctype():
	"""POS Settings decides whether POS sales are POS Invoices or Sales Invoices."""
	return frappe.db.get_single_value("POS Settings", "invoice_type") or "POS Invoice"


def find_invoice(doctype, po_no):
	return frappe.db.get_value(doctype, {"po_no": po_no, "is_pos": 1, "docstatus": ["<", 2]})


def status_key(po_no):
	return f"item_api:pos_status:{po_no}"


def set_status(po_no, status, **details):
	frappe.cache.set_value(
		status_key(po_no), {"po_no": po_no, "status": status, **details}, expires_in_sec=STATUS_TTL
	)
