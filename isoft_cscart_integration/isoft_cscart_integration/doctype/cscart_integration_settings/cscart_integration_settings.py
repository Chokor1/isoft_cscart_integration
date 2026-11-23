# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class CSCartIntegrationSettings(Document):
	def validate(self):
		self.validate_price_sync()
		self.validate_price_list_currency()
		self.validate_sku_field()
		self.validate_store_url()
		from isoft_cscart_integration.pricing import validate_rules
		validate_rules(self)

	def validate_price_sync(self):
		# Price Rules can price items on their own (e.g. from Stylus), so a price
		# list is only required when no enabled rule exists.
		has_rules = any(r.enabled for r in (self.get("price_rules") or []))
		if self.sync_price and not self.price_list and not has_rules:
			frappe.throw(_("Select a Selling Price List or add a Price Rule before enabling Sync Price."))

	def validate_price_list_currency(self):
		if not self.price_list:
			return
		row = frappe.db.get_value(
			"Price List", self.price_list, ["currency", "selling"], as_dict=True
		)
		if not row:
			return
		if not row.selling:
			frappe.throw(_("Price List {0} is not a Selling price list.").format(self.price_list))
		if row.currency and row.currency != "AOA":
			frappe.msgprint(
				_("Warning: Price List {0} currency is {1}, not AOA. The CS-Cart store stores prices in AOA.").format(
					self.price_list, row.currency
				),
				indicator="orange",
				alert=True,
			)

	def validate_sku_field(self):
		field = self.sku_field or "item_code"
		meta = frappe.get_meta("Item")
		if field != "item_code" and not meta.has_field(field):
			frappe.throw(_("SKU Field {0} does not exist on Item.").format(field))

	def validate_store_url(self):
		if self.store_url:
			self.store_url = self.store_url.strip().rstrip("/")
			if not self.store_url.startswith(("http://", "https://")):
				frappe.throw(_("Store URL must start with http:// or https://"))
