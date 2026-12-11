from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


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
			]
		}
	)
