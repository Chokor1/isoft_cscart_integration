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
"ERP price list" price first gets the usual VAT/rounding treatment.

"Round the price" (Benguela style) rounds the rule's result to the nearest step:
with 50, remainder 0-24 -> 00, 25-74 -> 50, 75-99 -> next 100."""

import math
import re

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from isoft_cscart_integration import erp, external

NO_LOCAL = "No local stock, source has stock"
HAS_LOCAL = "Has local stock"
ANY = "Any item"
SOURCE_PRICE = "Source price"
ERP_PRICE = "ERP price list"
# Stylus prices come from the hourly snapshot; older than this they are not used
# and the website price is left as it is.
MAX_PRICE_AGE_HOURS = 3


class _Hold(object):
	"""price() result: leave the website price unchanged."""
	def __repr__(self):
		return "HOLD"


HOLD = _Hold()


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


def round_nearest(price, step):
	"""Nearest multiple of `step`, halves up: 115,010 -> 115,000; 115,025 -> 115,050.
	Never rounds a price down to 0 (the price is kept as it is)."""
	price, step = flt(price), flt(step)
	if step <= 0 or price <= 0:
		return price
	result = flt(math.floor(flt(price / step, 6) + 0.5) * step, 6)
	return result if result > 0 else price


def validate_rules(settings):
	"""Called on settings save: every enabled rule must be usable."""
	sources = {s.source_name: (s.source_type or "ERPNext") for s in (settings.external_sources or [])}
	for i, r in enumerate(settings.get("price_rules") or [], start=1):
		label = r.rule_name or _("Rule {0}").format(i)
		try:
			parse_factor(r.factor)
		except ValueError as e:
			frappe.throw(_("Price rule '{0}': {1}").format(label, e))
		if r.get("round_price") and flt(r.get("round_to")) <= 0:
			frappe.throw(_("Price rule '{0}': 'Round to nearest' must be greater than 0 (e.g. 50).").format(label))
		if not r.enabled:
			continue
		if r.get("set_erp_price"):
			if r.price_basis != SOURCE_PRICE:
				frappe.throw(_("Price rule '{0}': 'Also set the ERP price' needs Price from = Source price. "
					"With the ERP price list it would multiply the price again on every run.").format(label))
			if not settings.price_list:
				frappe.throw(_("Price rule '{0}': choose the Selling Price List to write the price into.").format(label))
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
			"factor_text": (r.factor or "1").strip(), "set_erp": bool(r.get("set_erp_price")),
			"round_to": flt(r.get("round_to")) if r.get("round_price") else 0,
		})
	return out


def _source_prices(settings, source_name):
	"""{item_code: price} for a Stylus source, from the latest hourly snapshot.
	None when that snapshot is too old (or missing) to price from."""
	src = next((s for s in external.enabled_sources(settings) if s.get("source_name") == source_name), None)
	if not src or (src.get("source_type") or "ERPNext") != "Stylus":
		return {}
	from isoft_cscart_integration import stylus
	snap = stylus.latest_snapshot()
	if not snap or get_datetime(snap["taken_on"]) < add_to_date(now_datetime(), hours=-MAX_PRICE_AGE_HOURS):
		return None
	return {r.code: flt(r.price) for r in frappe.get_all("CSCart Stylus Snapshot Item",
		filters={"parent": snap["name"]}, fields=["code", "price"], limit_page_length=0)}


class PriceResolver:
	"""price(item_code, erp_rate) -> (website_price | None | HOLD, rule_name or None)."""

	def __init__(self, settings, items_meta, item_codes=None, entries=None):
		self.settings = settings
		self.rules = _rules(settings)
		self.items_meta, self.entries = items_meta, []
		self.local, self.src, self.src_prices = {}, {}, {}
		if not self.rules:
			return
		codes = list(item_codes) if item_codes is not None else list(items_meta or {})
		self.local = erp.local_raw_quantities(settings, codes)
		self.entries = external.collect(settings) if entries is None else entries
		self.src = {d["name"]: d["qtys"] for d in external.per_source_qty(settings, items_meta, self.entries)}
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
				# Only this source: not when any other source also has it.
				if any(flt(q.get(code, 0)) > 0 for name, q in self.src.items() if name != rule["source"]):
					return False
				return flt((self.src.get(rule["source"]) or {}).get(code, 0)) > 0
			return any(flt(q.get(code, 0)) > 0 for q in self.src.values())
		return True

	def _unknown(self, rule, code):
		"""True when the rule depends on a source that is down, so nobody can say
		whether it applies to this item right now."""
		if rule["condition"] != NO_LOCAL:
			return False
		local = flt(self.local.get(code, 0))
		if local > 0:
			return False
		# Every source counts: "only this source" also needs the others to be at 0.
		return bool(external.is_held(self.entries, code, local, self.items_meta))

	def display_price(self, code, erp_rate=None):
		"""price() for screens: a held price shows as unknown."""
		p, rule = self.price(code, erp_rate)
		return (None, "{0} (on hold)".format(rule)) if p is HOLD else (p, rule)

	def price(self, code, erp_rate=None):
		d = self.detail(code, erp_rate)
		return d["price"], d["rule"]

	def detail(self, code, erp_rate=None):
		"""{price, rule, base, factor, factor_text, source, set_erp, round_to, unrounded}:
		the price and how it was made. price is a number, None or HOLD."""
		from isoft_cscart_integration.sync import compute_site_price
		for rule in self.rules:
			out = {"rule": rule["name"], "base": None, "factor": rule["factor"], "factor_text": rule["factor_text"],
				"source": rule["source"], "set_erp": rule["set_erp"] and rule["basis"] == SOURCE_PRICE,
				"round_to": rule["round_to"]}
			if self._unknown(rule, code):
				return dict(out, price=HOLD)
			if not self._matches(rule, code):
				continue
			if rule["basis"] == SOURCE_PRICE:
				if self.src_prices.get(rule["source"]) is None:
					return dict(out, price=HOLD)  # prices too old: never fall through to another price
				base = (self.src_prices.get(rule["source"]) or {}).get(code)
			else:
				base = compute_site_price(self.settings, erp_rate) if erp_rate not in (None, 0, 0.0) else None
			if not base:
				continue  # rule matched but has no price for this item -> try the next one
			raw = flt(base * rule["factor"], cint(self.settings.price_rounding))
			price = round_nearest(raw, rule["round_to"]) if rule["round_to"] else raw
			return dict(out, base=base, unrounded=raw, price=price)
		price = None if erp_rate in (None, 0, 0.0) else compute_site_price(self.settings, erp_rate)
		return {"price": price, "rule": None, "set_erp": False, "round_to": 0}


def erp_rate_for(settings, site_price, round_to=0):
	"""The Selling Price List rate that makes the sync send `site_price`:
	the inverse of sync.compute_site_price. When the list includes VAT and the
	rule rounds, the shop price (with VAT) is rounded too."""
	rate = flt(site_price)
	if settings.erp_price_includes_vat:
		rate = rate * (1 + flt(settings.vat_rate) / 100.0)
		if round_to:
			rate = round_nearest(rate, round_to)
	return flt(rate, 2)


def erp_price_note(settings, d, old_rate):
	"""The Item Price note: where this price came from."""
	n = lambda v: "{0:,.2f}".format(flt(v))
	if d.get("round_to"):
		text = 'Set by the CS-Cart sync, price rule "{0}": {1} price {2} x {3} = {4}, rounded to the nearest {5}: {6} (website price, excl. VAT).'.format(
			d["rule"], d["source"] or "source", n(d["base"]), d["factor_text"], n(d.get("unrounded")),
			"{0:g}".format(flt(d["round_to"])), n(d["price"]))
	else:
		text = 'Set by the CS-Cart sync, price rule "{0}": {1} price {2} x {3} = {4} (website price, excl. VAT).'.format(
			d["rule"], d["source"] or "source", n(d["base"]), d["factor_text"], n(d["price"]))
	if settings.erp_price_includes_vat:
		text += " This list includes {0}% VAT: {1}.".format(flt(settings.vat_rate),
			n(erp_rate_for(settings, d["price"], d.get("round_to"))))
	text += " Updated {0}.".format(frappe.utils.format_datetime(now_datetime(), "dd-MM-yyyy HH:mm"))
	if old_rate:
		text += " Previous price: {0}.".format(n(old_rate))
	return text


def set_erp_prices(settings, updates, item_uoms):
	"""Write each {item_code, rate, row, note} into the Selling Price List.
	Returns (done, errors)."""
	done, errors = 0, []
	for u in updates:
		try:
			if u["row"]:
				doc = frappe.get_doc("Item Price", u["row"])
				doc.price_list_rate = u["rate"]
				doc.note = u["note"]
			else:
				doc = frappe.get_doc({"doctype": "Item Price", "price_list": settings.price_list,
					"item_code": u["item_code"], "uom": item_uoms.get(u["item_code"]),
					"price_list_rate": u["rate"], "note": u["note"]})
			doc.flags.ignore_permissions = True
			doc.save() if not doc.is_new() else doc.insert()
			done += 1
		except Exception as e:
			frappe.db.rollback()
			errors.append("{0}: ERP price not set: {1}".format(u["item_code"], e))
		else:
			frappe.db.commit()
	return done, errors
