import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.permissions import add_permission


SHIFT_FIELD = {
	"fieldname": "pos_shift",
	"label": "POS Shift",
	"fieldtype": "Data",
	"read_only": 1,
	"no_copy": 1,
	"search_index": 1,
}


def make_custom_fields():
	create_custom_fields(
		{
			"Sales Invoice": [
				{
					"fieldname": "pos_counter",
					"label": "POS Counter",
					"fieldtype": "Data",
					"insert_after": "pos_profile",
					"read_only": 1,
					"no_copy": 1,
				},
				{
					"fieldname": "pos_receipt_no",
					"label": "POS Receipt No",
					"fieldtype": "Data",
					"insert_after": "pos_counter",
					"read_only": 1,
					"no_copy": 1,
				},
				{
					"fieldname": "pos_shift",
					"label": "POS Shift",
					"fieldtype": "Data",
					"insert_after": "pos_receipt_no",
					"read_only": 1,
					"no_copy": 1,
					"search_index": 1,
				},
			],
			"POS Opening Entry": [SHIFT_FIELD],
			"POS Closing Entry": [SHIFT_FIELD],
		}
	)

	make_counter_role()


def make_counter_role():
	"""The role of a counter's API user. It may only read what the POS app loads for its counter."""
	if not frappe.db.exists("Role", "POS Counter User"):
		frappe.get_doc({"doctype": "Role", "role_name": "POS Counter User", "desk_access": 1}).insert()
	for doctype in ("Mode of Payment", "Sales Taxes and Charges Template", "POS Profile"):
		add_permission(doctype, "POS Counter User", 0)
