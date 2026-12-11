import frappe
from frappe.utils import cint, flt, getdate, nowdate

MAX_PAGE_LENGTH = 500


@frappe.whitelist(methods=["GET"])
def get_items(
	item_code=None, item_group=None, price_list=None, start=0, page_length=100,
	limit_start=None, limit_page_length=None, limit=None,
):
	"""Return items with selling rate, purchase prices and barcodes.

	Guests are rejected by @frappe.whitelist(); the caller also needs read access on Item.
	"""
	frappe.has_permission("Item", "read", throw=True)

	# also accept the paging names used by Frappe's standard list APIs
	if limit_start is not None:
		start = limit_start
	page_length = limit_page_length or limit or page_length

	filters = {}
	if item_code:
		filters["name"] = item_code
	if item_group:
		filters["item_group"] = item_group

	items = frappe.get_list(
		"Item",
		filters=filters,
		fields=["name", "item_name", "item_group", "stock_uom", "disabled", "last_purchase_rate", "valuation_rate"],
		order_by="name asc",
		start=max(cint(start), 0),
		page_length=min(max(cint(page_length), 1), MAX_PAGE_LENGTH),
	)
	if not items:
		return []

	codes = [d.name for d in items]
	price_list = price_list or frappe.db.get_single_value("Selling Settings", "selling_price_list")
	rates = get_rates(items, price_list)
	barcodes = get_barcodes(codes)

	return [
		{
			"item_code": d.name,
			"item_name": d.item_name,
			"item_group": d.item_group,
			"uom": d.stock_uom,
			"rate": rates.get(d.name, 0),
			"disabled": d.disabled,
			"last_purchase_rate": flt(d.last_purchase_rate),
			"valuation_rate": flt(d.valuation_rate),
			"barcodes": barcodes.get(d.name, []),
		}
		for d in items
	]


def get_rates(items, price_list):
	"""Latest currently valid selling price per item, in its stock UOM."""
	if not price_list:
		return {}

	uoms = {d.name: d.stock_uom for d in items}
	today = getdate(nowdate())
	prices = frappe.get_all(
		"Item Price",
		filters={"item_code": ["in", list(uoms)], "price_list": price_list, "selling": 1},
		fields=["item_code", "uom", "price_list_rate", "valid_from", "valid_upto", "customer", "batch_no"],
		order_by="valid_from desc, modified desc",
	)

	rates = {}
	for p in prices:
		# skip customer or batch specific prices and prices for other UOMs
		if p.customer or p.batch_no or (p.uom and p.uom != uoms[p.item_code]):
			continue
		if p.valid_from and p.valid_from > today:
			continue
		if p.valid_upto and p.valid_upto < today:
			continue
		rates.setdefault(p.item_code, flt(p.price_list_rate))
	return rates


def get_barcodes(codes):
	barcodes = {}
	rows = frappe.get_all(
		"Item Barcode",
		filters={"parent": ["in", codes], "parenttype": "Item"},
		fields=["parent", "barcode"],
		order_by="idx asc",
	)
	for r in rows:
		barcodes.setdefault(r.parent, []).append(r.barcode)
	return barcodes
