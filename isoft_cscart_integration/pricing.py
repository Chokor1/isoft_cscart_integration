# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

"""Conditional website pricing (Settings -> Price Rules).

Rules are checked top to bottom; the first enabled rule whose condition matches
an item AND that can produce a price sets the website price. Anything else falls
back to the Selling Price List (sync.compute_site_price).

  When ......... "No local stock, source has stock" | "Has local stock" | "Any item"
  Source ....... External Stock Source name (blank = any source)
  Price From ... "Source price" (the source's own price — Stylus) | "ERP price list"
  Multiply By .. e.g. "1.1111 x 0.98"  ->  1.088878

A "Source price" is used exactly as the formula says (no VAT adjustment); an
"ERP price list" price first gets the usual VAT/rounding treatment."""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from isoft_cscart_integration import erp, external

NO_LOCAL = "No local stock, source has stock"
HAS_LOCAL = "Has local stock"
ANY = "Any item"
SOURCE_PRICE = "Source price"
ERP_PRICE = "ERP price list"


def parse_factor(value):
	"""'1.1111 x 0.98' / '1.1111*0.98' / '1,1111 × 0,98' -> 1.088878. Raises ValueError."""
	text = str(value if value is not None else "").strip() or "1"
	parts = [p.strip() for p in re.split(r"[*x×X]", text)]
	if not parts or any(not p for p in parts):
		raise ValueError(_("Multiplier '{0}' is not valid — use numbers like 1.1111 × 0.98").format(text))
	result = 1.0
	for p in parts:
		p = p.replace(",", ".")
		if not re.fullmatch(r"\d+(\.\d+)?", p):
			raise ValueError(_("Multiplier '{0}' is not valid — use numbers like 1.1111 × 0.98").format(text))
		result *= float(p)
	if result <= 0:
		raise ValueError(_("Multiplier '{0}' must be greater than 0").format(text))
	return result


def validate_rules(settings):
	"""Called on settings save: every enabled rule must be usable."""
	sources = {s.source_name: (s.source_type or "ERPNext") for s in (settings.external_sources or [])}
	for i, r in enumerate(settings.get("price_rules") or [], start=1):
		label = r.rule_name or _("Rule {0}").format(i)
		try:
			parse_factor(r.factor)
		except ValueError as e:
			frappe.throw(_("Price rule '{0}': {1}").format(label, e))
		if not r.enabled:
			continue
		if r.source and r.source not in sources:
			frappe.throw(_("Price rule '{0}': there is no External Stock Source called '{1}'.").format(label, r.source))
		if r.price_basis == SOURCE_PRICE:
			if not r.source:
				frappe.throw(_("Price rule '{0}': choose the Source whose price to use.").format(label))
			if sources.get(r.source) != "Stylus":
				frappe.throw(_("Price rule '{0}': only Stylus sources provide prices — '{1}' is an ERPNext source.").format(label, r.source))


def _rules(settings):
	out = []
	for r in settings.get("price_rules") or []:
		if not r.enabled:
			continue
		try:
			factor = parse_factor(r.factor)
		except ValueError:
			continue
		out.append({
			"name": r.rule_name or r.condition, "condition": r.condition or ANY,
			"source": (r.source or "").strip(), "basis": r.price_basis or SOURCE_PRICE, "factor": factor,
		})
	return out


def _source_prices(settings, source_name):
	"""{item_code: price} for a Stylus source, from the latest hourly snapshot."""
	src = next((s for s in external.enabled_sources(settings) if s.get("source_name") == source_name), None)
	if not src or (src.get("source_type") or "ERPNext") != "Stylus":
		return {}
	from isoft_cscart_integration import stylus
	snap = stylus.latest_snapshot()
	if not snap:
		return {}
	return {r.code: flt(r.price) for r in frappe.get_all("CSCart Stylus Snapshot Item",
		filters={"parent": snap["name"]}, fields=["code", "price"], limit_page_length=0)}


class PriceResolver:
	"""price(item_code, erp_rate) -> (website_price or None, rule_name or None)."""

	def __init__(self, settings, items_meta, item_codes=None):
		self.settings = settings
		self.rules = _rules(settings)
		self.local, self.src, self.src_prices = {}, {}, {}
		if not self.rules:
			return
		codes = list(item_codes) if item_codes is not None else list(items_meta or {})
		self.local = erp.local_raw_quantities(settings, codes)
		self.src = {d["name"]: d["qtys"] for d in external.per_source_qty(settings, items_meta)}
		for r in self.rules:
			if r["basis"] == SOURCE_PRICE and r["source"] not in self.src_prices:
				self.src_prices[r["source"]] = _source_prices(settings, r["source"])

	def _matches(self, rule, code):
		local = flt(self.local.get(code, 0))
		if rule["condition"] == HAS_LOCAL:
			return local > 0
		if rule["condition"] == NO_LOCAL:
			if local > 0:
				return False
			if rule["source"]:
				return flt((self.src.get(rule["source"]) or {}).get(code, 0)) > 0
			return any(flt(q.get(code, 0)) > 0 for q in self.src.values())
		return True

	def price(self, code, erp_rate=None):
		from isoft_cscart_integration.sync import compute_site_price
		for rule in self.rules:
			if not self._matches(rule, code):
				continue
			if rule["basis"] == SOURCE_PRICE:
				base = (self.src_prices.get(rule["source"]) or {}).get(code)
			else:
				base = compute_site_price(self.settings, erp_rate) if erp_rate not in (None, 0, 0.0) else None
			if not base:
				continue  # rule matched but has no price for this item -> try the next one
			return flt(base * rule["factor"], cint(self.settings.price_rounding)), rule["name"]
		if erp_rate in (None, 0, 0.0):
			return None, None
		return compute_site_price(self.settings, erp_rate), None
