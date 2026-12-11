import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

# what a counter needs to find itself, read items and create invoices
API_ROLES = ("Stock User", "Accounts User", "POS Counter User")


class POSCounter(Document):
	def autoname(self):
		self.counter_code = (self.counter_code or "").strip().upper()
		if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{0,19}", self.counter_code):
			frappe.throw(_("Counter Code can use letters, numbers and hyphens, up to 20 characters"))
		self.name = self.counter_code

	def on_update(self):
		# disabling a counter stops its API key from working
		if self.api_user:
			frappe.db.set_value("User", self.api_user, "enabled", self.enabled)
			frappe.clear_cache(user=self.api_user)

	def on_trash(self):
		if self.api_user and frappe.db.exists("User", self.api_user):
			user = frappe.get_doc("User", self.api_user)
			user.enabled = 0
			user.api_key = None
			user.save(ignore_permissions=True)

	@frappe.whitelist(methods=["POST"])
	def generate_keys(self):
		"""Create the counter's API user if needed and issue a new key and secret.

		The secret is returned once. Generating again makes the old pair stop working.
		"""
		frappe.only_for("System Manager")
		if not self.enabled:
			frappe.throw(_("Enable the counter before generating keys"))

		user = self.get_api_user()
		secret = frappe.generate_hash(length=15)
		user.api_key = frappe.generate_hash(length=15)
		user.api_secret = secret
		user.save(ignore_permissions=True)

		self.db_set(
			{"api_user": user.name, "api_key": user.api_key, "keys_generated_on": now_datetime()}
		)
		return {"api_key": user.api_key, "api_secret": secret}

	def get_api_user(self):
		if self.api_user:
			user = frappe.get_doc("User", self.api_user)
			user.add_roles(*API_ROLES)
			return frappe.get_doc("User", self.api_user)

		email = f"pos-{self.name.lower()}@counter.local"
		if frappe.db.exists("User", email):
			# left over from a deleted counter with the same code
			user = frappe.get_doc("User", email)
			user.enabled = 1
		else:
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": f"POS Counter {self.name}",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		user.add_roles(*API_ROLES)
		return frappe.get_doc("User", email)


def get_permission_query_conditions(user=None):
	"""A counter's API user only sees its own counter."""
	user = user or frappe.session.user
	if "System Manager" in frappe.get_roles(user):
		return ""
	return f"`tabPOS Counter`.api_user = {frappe.db.escape(user)}"


def has_permission(doc, ptype=None, user=None):
	user = user or frappe.session.user
	return "System Manager" in frappe.get_roles(user) or doc.api_user == user
