# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

"""Pull stock from other ERPNext instances and merge it into the qty the sync
pushes to CS-Cart.

Each external source is another Frappe/ERPNext site. We read its Bin quantities
over the standard REST resource API using token auth (api_key:api_secret), sum
actual_qty per item_code, and merge per the source's Merge Mode.

Reliability
-----------
* A reply is only trusted after `check_reply`: empty, or far smaller than the last
  good one, counts as a failure — never as "everything is at zero".
* Every good reply the background jobs fetch is saved in CSCart Source Cache
  (database, with a timestamp), so it survives a Redis flush or restart.
* A failed source puts a *hold* on the items it supplies (see `is_held`); the sync
  leaves those products untouched and carries on with the rest.
"""

import hashlib
import json

import frappe
import requests
from frappe.utils import cint, flt, get_datetime, now_datetime

PAGE = 2000
TIMEOUT = 30


def _source_config(src):
	"""Normalise a child-row Document (or dict) to a plain config with a
	decrypted secret."""
	if hasattr(src, "get_password"):
		secret = src.get_password("api_secret") if src.get("api_secret") else None
		get = src.get
	else:
		secret = src.get("api_secret")
		get = src.get
	return {
		"source_name": get("source_name"),
		"source_type": get("source_type") or "ERPNext",
		"base_url": (get("base_url") or "").strip().rstrip("/"),
		"api_key": (get("api_key") or "").strip(),
		"api_secret": secret,
		"warehouses": [w.strip() for w in (get("warehouses") or "").replace(",", "\n").splitlines() if w.strip()],
		"merge_mode": get("merge_mode") or "Add on top",
		"verify_ssl": bool(get("verify_ssl")),
	}


def fetch_stylus_rows(cfg):
	"""Return [{code, designation, brand, family, price, stock, is_active}] from
	the Stylus external API (ProductCode == ERP item_code)."""
	if not (cfg["base_url"] and cfg["api_key"] and cfg["api_secret"]):
		raise ValueError("Stylus source needs base URL, login and password.")
	resp = requests.get(
		cfg["base_url"] + "/api/StylusExternalClients/GetProductsInfo?code=",
		auth=(cfg["api_key"], cfg["api_secret"]),
		headers={"Accept": "application/json"},
		timeout=90, verify=cfg["verify_ssl"],
	)
	if resp.status_code != 200:
		raise ValueError("Stylus returned HTTP {0}: {1}".format(resp.status_code, (resp.text or "")[:160]))
	data = resp.json()
	if not isinstance(data, list):
		raise ValueError("Unexpected Stylus response (not a list).")
	out = []
	for r in data:
		code = (r.get("ProductCode") or "").strip()
		if not code:
			continue
		out.append({
			"code": code,
			"designation": r.get("ProductDesignation"),
			"brand": (r.get("Marca") or {}).get("Brand"),
			"family": (r.get("Familias") or {}).get("Family"),
			"price": flt(r.get("ProductPrice")),
			"stock": flt(r.get("QuantityAvailable")),
			"is_active": 1 if r.get("IsActive") else 0,
		})
	return out


def fetch_source_qty(cfg):
	"""Return {item_code: qty} for the source. ERPNext sums its Bin; Stylus
	reads QuantityAvailable per ProductCode.

	`cfg` is a normalised dict from _source_config.
	"""
	if cfg.get("source_type") == "Stylus":
		return {r["code"]: r["stock"] for r in fetch_stylus_rows(cfg)}

	if not (cfg["base_url"] and cfg["api_key"] and cfg["api_secret"]):
		raise ValueError("External source needs base URL, API key and secret.")

	session = requests.Session()
	session.headers.update({
		"Authorization": "token {0}:{1}".format(cfg["api_key"], cfg["api_secret"]),
		"Accept": "application/json",
	})

	filters = None
	if cfg["warehouses"]:
		filters = json.dumps([["warehouse", "in", cfg["warehouses"]]])

	out = {}
	start = 0
	url = cfg["base_url"] + "/api/resource/Bin"
	while True:
		params = {
			"fields": json.dumps(["item_code", "actual_qty"]),
			"limit_start": start,
			"limit_page_length": PAGE,
		}
		if filters:
			params["filters"] = filters
		resp = session.get(url, params=params, timeout=TIMEOUT, verify=cfg["verify_ssl"])
		if resp.status_code != 200:
			raise ValueError("Remote {0} returned HTTP {1}: {2}".format(
				cfg["base_url"], resp.status_code, (resp.text or "")[:160]))
		try:
			rows = (resp.json() or {}).get("data") or []
		except ValueError:
			raise ValueError("Remote {0} returned a non-JSON body.".format(cfg["base_url"]))
		if not rows:
			break
		for r in rows:
			code = r.get("item_code")
			if code:
				out[code] = flt(out.get(code, 0)) + flt(r.get("actual_qty"))
		if len(rows) < PAGE:
			break
		start += PAGE
	return out


def enabled_sources(settings):
	return [s for s in (settings.get("external_sources") or []) if s.get("enabled")]


FRESH_TTL = 300   # reuse a recently fetched result without hitting the remote again
FAIL_TTL = 60     # page views: do not wait on a dead remote again within a minute
MAX_DROP = 0.30   # a reply this much smaller than the last good one is rejected
MIN_BASELINE = 20  # below this, a percentage drop is noise
LAST_KNOWN_MAX_HOURS = 24  # "Use last known values" refuses anything older
SKIP, HOLD, LAST_KNOWN, LOCAL_ONLY = (
	"Skip the run", "Hold its items", "Use last known values", "Use local only")
ALL = "*"  # hold every item the source could supply (no last good values to narrow it)


class BadReply(ValueError):
	"""The source answered, but the answer cannot be trusted."""


# ---- last good values (database) ------------------------------------------

def _fingerprint(src):
	"""Changes when the source is pointed somewhere else, so an old baseline is
	never compared with a different catalogue."""
	parts = [src.get("source_type") or "ERPNext", (src.get("base_url") or "").strip().rstrip("/")]
	if parts[0] != "Stylus":
		parts += sorted(_lines(src.get("warehouses")))
	return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def _size(qtys):
	return len(qtys), sum(1 for q in qtys.values() if flt(q) > 0)


def baseline(src):
	"""Size of the last good reply: {item_count, in_stock_count, fetched_on} or None."""
	row = frappe.db.get_value("CSCart Source Cache", src.get("source_name"),
		["fingerprint", "item_count", "in_stock_count", "fetched_on"], as_dict=True)
	return row if row and row.fingerprint == _fingerprint(src) else None


def last_good(src):
	"""{qtys, fetched_on} of the last good reply, or None."""
	row = baseline(src)
	if not row:
		return None
	try:
		data = json.loads(frappe.db.get_value("CSCart Source Cache", src.get("source_name"), "data") or "{}")
	except ValueError:
		return None
	return {"qtys": data, "fetched_on": row.fetched_on} if data else None


def save_last_good(src, qtys):
	"""Store a checked reply. Background jobs only; the caller commits."""
	name = src.get("source_name")
	rows, in_stock = _size(qtys)
	values = {
		"fingerprint": _fingerprint(src), "fetched_on": now_datetime(),
		"item_count": rows, "in_stock_count": in_stock,
		"data": json.dumps(qtys, separators=(",", ":")), "last_error": None,
	}
	if frappe.db.exists("CSCart Source Cache", name):
		frappe.db.set_value("CSCart Source Cache", name, values)
	else:
		frappe.get_doc(dict(values, doctype="CSCart Source Cache", source_name=name)).insert(ignore_permissions=True)


def check_reply(src, qtys):
	"""Raise BadReply unless the reply looks like a real catalogue."""
	rows, in_stock = _size(qtys)
	if not rows:
		raise BadReply("returned an empty list")
	base = baseline(src)
	if not base:
		return
	for label, now, before in (("items", rows, cint(base.item_count)), ("items in stock", in_stock, cint(base.in_stock_count))):
		if before >= MIN_BASELINE and now < before * (1 - MAX_DROP):
			raise BadReply("returned {0} {1}, down from {2} on {3} — if this is real, press Accept on the source".format(
				now, label, before, str(base.fetched_on)[:16]))


# ---- fetching --------------------------------------------------------------

def _fresh_key(name):
	return "cscart_extqty_fresh:" + (name or "")


def _fail_key(name):
	return "cscart_extqty_fail:" + (name or "")


def _redis_get(key):
	try:
		# expires=True so an expired key is treated as a miss (not memoised stale).
		return frappe.cache().get_value(key, expires=True)
	except Exception:
		return None


def _redis_set(key, value, ttl):
	try:
		frappe.cache().set_value(key, value, expires_in_sec=ttl)
	except Exception:
		pass


def forget(name):
	"""Drop the short-lived Redis copies for a source."""
	for key in (_fresh_key(name), _fail_key(name)):
		try:
			frappe.cache().delete_value(key)
		except Exception:
			pass


def source_qty(src, live=False):
	"""Return (qtys, error). Page views reuse a result up to FRESH_TTL old (and a
	failure up to FAIL_TTL old). live=True (the sync) always asks the source, and
	saves a good reply as the new last good values."""
	name = src.get("source_name")
	if not live:
		fresh = _redis_get(_fresh_key(name))
		if fresh is not None:
			return fresh, None
		failed = _redis_get(_fail_key(name))
		if failed:
			return {}, failed
	try:
		qtys = fetch_source_qty(_source_config(src))
		check_reply(src, qtys)
	except Exception as e:
		frappe.log_error("External stock source '{0}' failed: {1}".format(name, e), "CSCart external stock")
		if live and frappe.db.exists("CSCart Source Cache", name):
			frappe.db.set_value("CSCart Source Cache", name, "last_error", str(e)[:500], update_modified=False)
		_redis_set(_fail_key(name), str(e)[:500], FAIL_TTL)
		return {}, str(e)
	forget(name)
	_redis_set(_fresh_key(name), qtys, FRESH_TTL)
	if live:
		save_last_good(src, qtys)
	return qtys, None


def collect(settings, live=False):
	"""Read every enabled source once. Returns a list of entries:

	name, src, qtys ....... what to calculate with (the last good values if it failed)
	error ................. why it failed, or None
	hold .................. None, or {item_code: last good qty} / ALL whose products
	                        must be left untouched while the source is down
	as_of ................. timestamp when qtys are last good values, else None
	"""
	mode = settings.get("external_fail_mode") or SKIP
	out = []
	for src in enabled_sources(settings):
		qtys, err = source_qty(src, live)
		entry = {"name": src.get("source_name") or "External", "src": src, "qtys": qtys,
			"error": err, "hold": None, "as_of": None}
		if err and mode != LOCAL_ONLY:
			last = last_good(src)
			if last:
				entry["qtys"], entry["as_of"] = last["qtys"], last["fetched_on"]
				age_h = (now_datetime() - get_datetime(last["fetched_on"])).total_seconds() / 3600.0
				if not (mode == LAST_KNOWN and age_h <= LAST_KNOWN_MAX_HOURS):
					entry["hold"] = last["qtys"]
			else:
				entry["hold"] = ALL
		out.append(entry)
	return out


def is_held(entries, code, local_qty, items_meta=None):
	"""Name of the failed source this item's stock depends on, or None."""
	for e in entries:
		hold = e["hold"]
		if hold is None:
			continue
		if "scope" not in e:
			e["scope"] = source_scope(e["src"], items_meta)
		if e["scope"] and not e["scope"](code):
			continue
		mode = e["src"].get("merge_mode") or "Add on top"
		if mode.startswith("Fill") and flt(local_qty) != 0:
			continue  # we have our own stock: this source adds nothing
		if hold == ALL or (code in hold if mode.startswith("Replace") else flt(hold.get(code)) != 0):
			return e["name"]
	return None


def _lines(value):
	return [v.strip() for v in (value or "").replace(",", "\n").splitlines() if v.strip()]


def source_scope(src, items_meta=None):
	"""Return a predicate(item_code)->bool limiting where the source applies,
	or None if the source has no include/exclude filters. "Only" lists restrict
	(AND across dimensions); "Except" lists remove (any match drops the item).
	Brand/group filters need `items_meta` (item_code -> {brand, item_group})."""
	items = set(_lines(src.get("scope_items")))
	brands = set(_lines(src.get("scope_brands")))
	groups = _lines(src.get("scope_item_groups"))
	x_items = set(_lines(src.get("exclude_items")))
	x_brands = set(_lines(src.get("exclude_brands")))
	x_groups = _lines(src.get("exclude_item_groups"))
	if not (items or brands or groups or x_items or x_brands or x_groups):
		return None

	expand = None
	if (groups or x_groups) and items_meta:
		from isoft_cscart_integration import erp
		expand = erp.expand_item_groups
	group_set = set(expand(groups)) if (groups and expand) else set()
	x_group_set = set(expand(x_groups)) if (x_groups and expand) else set()

	def ok(code):
		meta = (items_meta or {}).get(code) or {}
		brand, grp = meta.get("brand"), meta.get("item_group")
		# include ("Only ...") — AND across whatever is set
		if items and code not in items:
			return False
		if brands and items_meta and brand not in brands:
			return False
		if groups and items_meta and grp not in group_set:
			return False
		# exclude ("Except ...") — any match removes
		if code in x_items:
			return False
		if x_brands and items_meta and brand in x_brands:
			return False
		if x_groups and items_meta and grp in x_group_set:
			return False
		return True

	return ok


def per_source_qty(settings, items_meta=None, entries=None):
	"""Return [{name, qtys, error}] for each enabled source, with each source's
	qty limited to its scope."""
	out = []
	for e in (collect(settings) if entries is None else entries):
		scope = source_scope(e["src"], items_meta)
		qtys = {c: q for c, q in e["qtys"].items() if scope(c)} if scope else e["qtys"]
		out.append({"name": e["name"], "qtys": qtys, "error": e["error"]})
	return out


def merge_external(settings, base, failures=None, items_meta=None, entries=None):
	"""Merge every enabled external source into `base` (item_code -> raw qty),
	within each source's scope. Names of failed sources go to `failures`."""
	merged = dict(base)
	for e in (collect(settings) if entries is None else entries):
		if e["error"] and failures is not None:
			failures.append(e["name"])
		scope = source_scope(e["src"], items_meta)
		mode = e["src"].get("merge_mode") or "Add on top"
		for code, qty in e["qtys"].items():
			if scope and not scope(code):
				continue
			if mode.startswith("Add"):
				merged[code] = flt(merged.get(code, 0)) + flt(qty)
			elif mode.startswith("Fill"):
				if flt(merged.get(code, 0)) == 0:
					merged[code] = flt(qty)
			elif mode.startswith("Replace"):
				merged[code] = flt(qty)
	return merged
