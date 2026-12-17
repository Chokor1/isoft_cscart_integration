# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

"""Sync engine: scheduling, product-map refresh, planning and execution.

Design notes
------------
* One way only: ERPNext -> CS-Cart. The store is never read as a source of truth
  except during refresh_product_map (to learn the last known site values).
* Partial PUTs: only the fields the app owns (amount / price / status) are ever
  sent, combined into one call per product.
* Everything is recomputed each run and compared with the map, because v13 Bin
  updates do not reliably bump `modified`, so timestamp-watching is unsafe.
"""

import json
import re
import time
import uuid
from collections import defaultdict
from html import unescape

import frappe
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from isoft_cscart_integration import api, erp, external, pricing


def clean_name(value, limit=120):
	"""CS-Cart names may contain HTML (e.g. <bdi style=...>). Strip tags and
	unescape entities so Frappe's own HTML-escaping on save can't overflow the
	Data column, then truncate with headroom."""
	s = re.sub(r"<[^>]+>", " ", value or "")
	s = unescape(s)
	s = re.sub(r"\s+", " ", s).strip()
	return s[:limit]

LOCK_KEY = "cscart_sync_running"
LOCK_TTL = 900          # renewed while a run is alive, so a killed worker frees it quickly
HEARTBEAT_EVERY = 60
JOB_TIMEOUT = 3600
SEND_BUDGET = 45 * 60   # stop sending before the worker's timeout; the next run continues
RETRY_MINUTES = 10
MAX_QUICK_RETRIES = 3
ALERT_EVERY = 6 * 3600  # repeat the same warning email at most this often
CHANGES_CAP = 2000
COMMIT_EVERY = 20
MAX_CONSECUTIVE_FAILURES = 10

FREQ_MINUTES = {
	"Every 5 Minutes": 5,
	"Every 15 Minutes": 15,
	"Every 30 Minutes": 30,
	"Hourly": 60,
	"Every 6 Hours": 360,
	"Daily": 1440,
}


# ===========================================================================
# Locking
# ===========================================================================

class LockLost(Exception):
	pass


class RunLock(object):
	"""Redis lock with an owner, so a run can only renew or release its own."""

	def __init__(self):
		self.cache = frappe.cache()
		self.key = self.cache.make_key(LOCK_KEY)
		self.token = uuid.uuid4().hex.encode()
		self.beat = 0

	def acquire(self):
		self.beat = time.monotonic()
		return bool(self.cache.set(self.key, self.token, nx=True, ex=LOCK_TTL))

	def heartbeat(self):
		if time.monotonic() - self.beat < HEARTBEAT_EVERY:
			return
		owner = self.cache.get(self.key)
		if owner == self.token:
			self.cache.expire(self.key, LOCK_TTL)
		elif owner or not self.cache.set(self.key, self.token, nx=True, ex=LOCK_TTL):
			raise LockLost("Another run took over the lock; this one stopped.")
		self.beat = time.monotonic()

	def release(self):
		if self.cache.get(self.key) == self.token:
			self.cache.delete(self.key)


def is_running():
	cache = frappe.cache()
	return bool(cache.get(cache.make_key(LOCK_KEY)))


def fail_abandoned_logs():
	"""Logs still "Running" although nobody is: the worker was killed. Call only
	while no other run can be alive (holding the lock, or seeing it free)."""
	names = frappe.get_all("CSCart Sync Log", filters={"status": "Running"}, pluck="name")
	for name in names:
		frappe.db.set_value("CSCart Sync Log", name, {
			"status": "Failed", "finished_on": now_datetime(),
			"errors": "The worker stopped before this run finished (restart, timeout or crash).",
		}, update_modified=False)
	if names:
		frappe.db.commit()
	return len(names)


def _new_log(sync_type):
	log = frappe.get_doc({
		"doctype": "CSCart Sync Log", "sync_type": sync_type,
		"status": "Running", "started_on": now_datetime(),
	}).insert(ignore_permissions=True)
	frappe.db.commit()
	return log


# ===========================================================================
# Scheduling
# ===========================================================================

def scheduled_sync():
	"""Runs every 5 minutes from hooks. When a run is due (per Sync Frequency),
	enqueue it. With "Refresh map on every run" on, each run is a Full cycle —
	re-read the store, pull external sources, diff, and push — which is the
	recommended self-correcting setup. Otherwise it's a light incremental that
	trusts the mirror."""
	settings = frappe.get_single("CSCart Integration Settings")
	if not settings.enabled:
		return
	if is_running():
		return
	fail_abandoned_logs()

	now = now_datetime()
	freq = FREQ_MINUTES.get(settings.sync_frequency, 60)
	last = settings.last_attempt_on
	due = True
	if last:
		elapsed = (now - frappe.utils.get_datetime(last)).total_seconds() / 60.0
		due = elapsed >= (freq - 1)
	if not due and settings.next_retry_on:
		due = now >= get_datetime(settings.next_retry_on)
	if due:
		# Stamp now: a busy queue must not collect one more job every 5 minutes.
		_stamp({"last_attempt_on": now, "next_retry_on": None})
		_enqueue("Full" if settings.refresh_map_each_run else "Incremental")


def _stamp(values):
	frappe.db.set_value("CSCart Integration Settings", None, values, update_modified=False)
	frappe.db.commit()


def _schedule_retry(count_it=True):
	"""Try again in a few minutes instead of waiting for the next full interval.
	After MAX_QUICK_RETRIES failures in a row, fall back to the normal schedule.
	Returns how many quick retries had already been used."""
	used = cint(frappe.db.get_single_value("CSCart Integration Settings", "retry_count"))
	if not count_it:
		_stamp({"next_retry_on": add_to_date(now_datetime(), minutes=RETRY_MINUTES)})
	elif used < MAX_QUICK_RETRIES:
		_stamp({"next_retry_on": add_to_date(now_datetime(), minutes=RETRY_MINUTES), "retry_count": used + 1})
	return used


def _enqueue(sync_type):
	frappe.enqueue(
		"isoft_cscart_integration.sync.run_sync",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_name="cscart_sync_{0}".format(sync_type.lower()),
		sync_type=sync_type,
	)


# ===========================================================================
# Product map refresh
# ===========================================================================

def refresh_product_map(notes=None, heartbeat=None):
	"""Read the whole catalogue, then upsert the map by product_id. Nothing is
	written unless the read succeeds, and map rows are only removed when the read
	is proven complete."""
	notes = notes if notes is not None else []
	settings = frappe.get_single("CSCart Integration Settings")
	client = api.get_client(settings)

	existing = {
		r.name: r
		for r in frappe.get_all(
			"CSCart Product Map",
			fields=["name", "oos_disabled"],
			limit_page_length=0,
		)
	}
	products, complete = client.list_products(heartbeat)
	if not products:
		raise api.CSCartError("CS-Cart returned an empty product list; the map was left unchanged.")
	duplicates = defaultdict(list)

	for pid, p in products.items():
		sku = p.get("product_code")
		sku_norm = erp.normalize_sku(sku)
		if sku_norm:
			duplicates[sku_norm].append(pid)

		values = {
			"sku": sku,
			"sku_normalized": sku_norm,
			"product_name": clean_name(p.get("product")),
			"cscart_status": p.get("status"),
			"cscart_amount": cint(p.get("amount")),
			"cscart_price": flt(p.get("price")),
		}
		if pid in existing:
			if values["cscart_status"] == "A" and cint(existing[pid].oos_disabled):
				# Someone enabled it by hand: it is no longer "ours" to re-enable later.
				values["oos_disabled"] = 0
			frappe.db.set_value("CSCart Product Map", pid, values, update_modified=False)
		else:
			doc = frappe.get_doc({"doctype": "CSCart Product Map", "product_id": pid, **values})
			doc.insert(ignore_permissions=True)

	# Remove rows for products that are gone — only if the read is provably whole.
	stale = [name for name in existing if name not in products]
	if stale and not complete:
		notes.append("The product list from CS-Cart was incomplete ({0} read): {1} missing product(s) kept in the map.".format(
			len(products), len(stale)))
		stale = []
	for name in stale:
		frappe.delete_doc("CSCart Product Map", name, ignore_permissions=True, force=True)

	frappe.db.commit()

	# Link item_code by normalized SKU.
	link_map_to_items(settings)

	dup_skus = {k: v for k, v in duplicates.items() if len(v) > 1}
	return {"total": len(products), "complete": complete, "stale_removed": len(stale),
		"duplicate_skus": len(dup_skus), "duplicates": list(dup_skus)[:20]}


def link_map_to_items(settings=None):
	"""Set item_code on each map row whose normalized SKU matches an Item."""
	settings = settings or frappe.get_single("CSCart Integration Settings")
	items = erp.eligible_items(settings)
	norm_to_item = {}
	for code, meta in items.items():
		if meta["sku_normalized"]:
			norm_to_item[meta["sku_normalized"]] = code

	rows = frappe.get_all(
		"CSCart Product Map",
		fields=["name", "sku_normalized", "item_code"],
		limit_page_length=0,
	)
	linked = 0
	for r in rows:
		want = norm_to_item.get(r.sku_normalized)
		if want != r.item_code:
			frappe.db.set_value(
				"CSCart Product Map", r.name, "item_code", want, update_modified=False
			)
			linked += 1
	frappe.db.commit()
	return linked


# ===========================================================================
# Price helper
# ===========================================================================

def compute_site_price(settings, erp_rate):
	p = flt(erp_rate)
	if settings.erp_price_includes_vat:
		divisor = 1 + (flt(settings.vat_rate) / 100.0)
		if divisor:
			p = p / divisor
	return flt(p, cint(settings.price_rounding))


# ===========================================================================
# Planning
# ===========================================================================

def build_plan(settings):
	"""Return (plan, stats). plan is a list of actions:
	{action: update|create, product_id, item_code, sku, payload, kind:[...]}

	Every source is read exactly once, so stock and price rules see the same data.
	Products that depend on a source that is down are held: stock, status and any
	price rule that needs that source are left exactly as they are."""
	items = erp.eligible_items(settings)
	codes = list(items)
	need_qty = bool(settings.sync_stock or settings.create_products or settings.disable_out_of_stock)
	need_price = bool(settings.sync_price or settings.create_products)
	entries = external.collect(settings, live=True) if need_qty or need_price else []
	ext_failures = [{"name": e["name"], "error": e["error"], "as_of": e["as_of"]} for e in entries if e["error"]]
	qtys = erp.erp_quantities(settings, codes, items_meta=items, entries=entries) if need_qty else {}
	local = erp.local_raw_quantities(settings, codes) if need_qty else {}
	if need_qty and codes and not local and (settings.warehouses or not entries):
		# No stock records at all is a setup problem, not "everything sold out".
		frappe.throw("The selected warehouses hold no stock records. Check Settings > Stock Source; nothing was sent.")
	price_rows = erp.erp_price_rows(settings, items) if need_price else {}
	prices = {c: v["rate"] for c, v in price_rows.items()}
	erp_updates = []
	resolver = pricing.PriceResolver(settings, items, entries=entries) if need_price else None
	held = defaultdict(int)

	norm_to_item = {}
	for code, meta in items.items():
		if meta["sku_normalized"]:
			norm_to_item[meta["sku_normalized"]] = code

	map_rows = frappe.get_all(
		"CSCart Product Map",
		fields=["product_id", "sku_normalized", "item_code", "cscart_status", "cscart_amount", "cscart_price", "oos_disabled"],
		limit_page_length=0,
	)

	plan = []
	stats = {
		"stock_changes": 0,
		"price_changes": 0,
		"disabled": 0,
		"created": 0,
		"zero_outs": 0,
		"matched": 0,
		"price_waiting": 0,
	}
	mapped_norms = set()
	# Items disabled in ERP are normally filtered out of `items`; "Disable on site
	# when disabled in ERP" still needs to see them.
	disabled_items = {}
	if settings.sync_disable and settings.skip_disabled_items:
		disabled_items = {m["sku_normalized"]: m for m in erp.eligible_items(settings, disabled_only=True).values() if m["sku_normalized"]}

	for row in map_rows:
		item_code = row.item_code or norm_to_item.get(row.sku_normalized)
		if not item_code or item_code not in items:
			gone = disabled_items.get(row.sku_normalized)
			if gone and row.cscart_status == "A":
				plan.append({"action": "update", "product_id": row.product_id, "item_code": gone["item_code"],
					"sku": gone["sku"], "payload": {"status": "D"}, "kind": ["disable"]})
				stats["disabled"] += 1
			continue
		if row.sku_normalized:
			mapped_norms.add(row.sku_normalized)
		meta = items[item_code]
		stats["matched"] += 1
		site_disabled = (row.cscart_status == "D")
		erp_qty = cint(qtys.get(item_code, 0))
		payload = {}
		kinds = []
		held_by = external.is_held(entries, item_code, local.get(item_code, 0), items) if need_qty else None
		if held_by:
			held[held_by] += 1

		# --- stock ---
		if settings.sync_stock and not held_by and not (site_disabled and not settings.update_disabled_products):
			if erp_qty != cint(row.cscart_amount):
				payload["amount"] = erp_qty
				kinds.append("stock")
				stats["stock_changes"] += 1

		# --- price (Price Rules first, then the Selling Price List) ---
		price_rule = None
		if settings.sync_price and not (site_disabled and not settings.update_disabled_products):
			erp_rate = prices.get(item_code)
			d = resolver.detail(item_code, erp_rate)
			p, price_rule = d["price"], d["rule"]
			if d["set_erp"] and p is not pricing.HOLD and p and settings.price_list:
				rate = pricing.erp_rate_for(settings, p, d.get("round_to"))
				if abs(rate - flt(erp_rate)) >= 0.01:
					erp_updates.append({"item_code": item_code, "rate": rate, "old": erp_rate,
						"row": (price_rows.get(item_code) or {}).get("name"),
						"note": pricing.erp_price_note(settings, d, erp_rate), "rule": price_rule})
			if p is pricing.HOLD:
				p = None
				stats["price_waiting"] += 1
			elif p is None and erp_rate is not None and not settings.never_send_zero_price:
				p = compute_site_price(settings, erp_rate)  # an explicit 0 price list rate
			if p is not None:
				if abs(p - flt(row.cscart_price)) >= 0.01:
					payload["price"] = p
					kinds.append("price")
					stats["price_changes"] += 1

		# --- disable (item disabled in ERP) ---
		if settings.sync_disable and meta["disabled"] and row.cscart_status == "A":
			payload["status"] = "D"
			kinds.append("disable")
			stats["disabled"] += 1

		# --- out of stock: disable at 0, re-enable on restock ---
		# Only act on active ERP items, and only re-enable products that WE disabled
		# for being out of stock (oos_disabled) — never a product the store disabled.
		if settings.disable_out_of_stock and not held_by and not meta["disabled"] and "status" not in payload:
			if erp_qty == 0 and row.cscart_status == "A":
				payload["status"] = "D"
				kinds.append("oos-disable")
				stats["disabled"] += 1
			elif erp_qty > 0 and row.cscart_status == "D" and cint(row.oos_disabled):
				payload["status"] = "A"
				payload.setdefault("amount", erp_qty)
				kinds.append("restock-enable")
				stats["enabled"] = stats.get("enabled", 0) + 1

		# Taking a product off sale: counted together so max_zero_outs sees all of it.
		zero_out = cint(row.cscart_amount) > 0 and erp_qty == 0 and ("stock" in kinds or "oos-disable" in kinds)
		if zero_out:
			stats["zero_outs"] += 1

		if payload:
			action = {
				"action": "update",
				"product_id": row.product_id,
				"item_code": item_code,
				"sku": meta["sku"],
				"payload": payload,
				"kind": kinds,
			}
			if zero_out:
				action["zero_out"] = True
			if price_rule and "price" in kinds:
				action["price_rule"] = price_rule  # shown in the log; never sent to the store
			plan.append(action)

	# --- create ---
	if settings.create_products:
		for code, meta in items.items():
			if meta["sku_normalized"] in mapped_norms:
				continue
			p, create_rule = resolver.price(code, prices.get(code))
			if not p or p is pricing.HOLD or external.is_held(entries, code, local.get(code, 0), items):
				continue
			amount = cint(qtys.get(code, 0))
			create_payload = {
				"product": (meta.get(settings.new_product_name_field) or meta["item_name"] or code),
				"product_code": meta["sku"],
				"price": p,
				"amount": amount,
				"status": "D",
				"company_id": 1,
				"tax_ids": [cint(settings.new_product_tax_id or 8)],
			}
			if settings.new_product_category_id:
				cat = cint(settings.new_product_category_id)
				create_payload["category_ids"] = [cat]
				create_payload["main_category"] = cat
			plan.append({
				"action": "create",
				"product_id": None,
				"item_code": code,
				"sku": meta["sku"],
				"payload": create_payload,
				"kind": ["create"],
				"price_rule": create_rule,
			})
			stats["created"] += 1

	stats["unmatched_erp_items"] = len(items) - len(mapped_norms)
	stats["external_failures"] = ext_failures
	stats["held"] = dict(held)
	stats["erp_updates"] = erp_updates
	stats["item_uoms"] = {c: m.get("stock_uom") for c, m in items.items()}
	frappe.db.commit()  # keep the last good supplier values collected above
	return plan, stats


def hold_zero_outs(plan):
	"""Too many products would go off sale in one run: leave those as they are on the
	website and let everything else through. Returns (plan, how many were held)."""
	out, held = [], 0
	for a in plan:
		if a.get("zero_out"):
			held += 1
			payload = {k: v for k, v in a["payload"].items() if k not in ("amount", "status")}
			if not payload:
				continue
			a = dict(a, payload=payload, kind=[k for k in a["kind"] if k not in ("stock", "oos-disable")])
			a.pop("zero_out")
		out.append(a)
	return out, held


def _send_order(a):
	"""Overselling first: going off sale, then stock, then price, then new products."""
	if a["action"] == "create":
		return 3
	if a.get("zero_out") or "status" in a["payload"]:
		return 0
	return 1 if "amount" in a["payload"] else 2


# ===========================================================================
# Run
# ===========================================================================

def run_sync(sync_type="Incremental"):
	lock = RunLock()
	if not lock.acquire():
		return {"skipped": "another run is in progress"}

	start = time.monotonic()
	log, notes, info, stats, retry = None, [], [], {}, False
	try:
		fail_abandoned_logs()
		settings = frappe.get_single("CSCart Integration Settings")
		log = _new_log(sync_type)
		stamp = {"last_attempt_on": now_datetime(), "next_retry_on": None}
		if sync_type == "Full":
			stamp["last_full_attempt_on"] = now_datetime()
		_stamp(stamp)

		has_map = bool(frappe.db.count("CSCart Product Map"))
		if sync_type == "Full" or not has_map:
			try:
				result = refresh_product_map(notes, lock.heartbeat)
				if result["duplicates"]:
					info.append("Same SKU on more than one website product (each gets the full stock): {0}".format(
						", ".join(result["duplicates"])))
			except api.CSCartError as e:
				frappe.db.rollback()
				if not has_map:
					raise
				retry = True
				notes.append("Could not read the website, so this run used the map from the last successful read. {0}".format(e))
		lock.heartbeat()

		plan, stats = build_plan(settings)
		lock.heartbeat()

		# --- sources that are down ---
		fails = stats["external_failures"]
		for f in fails:
			n = stats["held"].get(f["name"], 0)
			notes.append("{0} is unavailable ({1}). {2}".format(f["name"], f["error"],
				"{0} product(s) it supplies were left unchanged.".format(n) if n else
				("Using its values from {0}.".format(str(f["as_of"])[:16]) if f["as_of"] else "")))
		if fails and (settings.external_fail_mode or external.SKIP) == external.SKIP:
			_schedule_retry()
			_finish(log, "Aborted", stats, start, error="Run skipped (fail mode = Skip the run); nothing sent.\n" + "\n".join(notes))
			return {"status": "Aborted", "log": log.name, "external_failures": [f["name"] for f in fails]}
		if stats["price_waiting"]:
			notes.append("{0} price(s) left unchanged: the source's prices are not available or are over {1} hours old.".format(
				stats["price_waiting"], pricing.MAX_PRICE_AGE_HOURS))

		# --- too many products going off sale at once ---
		limit = cint(settings.max_zero_outs)
		if limit > 0 and stats["zero_outs"] > limit:
			plan, n = hold_zero_outs(plan)
			stats["stock_changes"] -= n
			notes.append("{0} products would go to zero (limit {1}): these were left on the website and need checking. "
				"Everything else was sent. Raise Max Zero-Outs, or set it to 0 for no limit, if they are real.".format(n, limit))

		# --- batch ---
		plan.sort(key=_send_order)
		batch = cint(settings.max_updates_per_run)
		deferred = max(0, len(plan) - batch) if batch > 0 else 0
		to_send = plan[:batch] if deferred else plan

		erp_updates = stats["erp_updates"]
		erp_log = [{"action": "erp_price", "item_code": u["item_code"], "sku": u["item_code"],
			"kind": ["erp-price"], "payload": {"old": u["old"], "new": u["rate"]}, "price_rule": u["rule"]} for u in erp_updates]

		if settings.dry_run:
			if erp_updates:
				info.append("{0} ERP price(s) would be set from price rules (not written in Dry Run).".format(len(erp_updates)))
			_finish(log, "Dry Run", stats, start, plan=plan + erp_log, error="\n".join(notes + info))
			_advance_success_stamp(settings, sync_type)
			return {"status": "Dry Run", "log": log.name, "planned": len(plan)}

		result = _execute(settings, to_send, lock)
		if erp_updates:
			n, errs = pricing.set_erp_prices(settings, erp_updates, stats["item_uoms"])
			info.append("{0} ERP price(s) in {1} set from price rules.".format(n, settings.price_list))
			notes.extend(errs)
		deferred += result["not_sent"]
		if deferred:
			notes.append("{0} change(s) left for the next run, in about {1} minutes.".format(deferred, RETRY_MINUTES))
		nothing_worked = result["failed"] and not result["ok"]
		final = "Failed" if nothing_worked else ("Partial" if result["failed"] or notes else "Success")
		if result["error"]:
			notes.append(result["error"])

		used = 0
		if nothing_worked or result["tripped"] or retry:
			used = _schedule_retry()
		else:
			_stamp({"retry_count": 0})
			if deferred:
				_schedule_retry(count_it=False)
		stats["failed"] = result["failed"]
		_finish(log, final, stats, start, plan=to_send + erp_log, error="\n".join(notes + info), alert=used in (0, MAX_QUICK_RETRIES))
		if not nothing_worked:
			_advance_success_stamp(settings, sync_type)
		return {"status": final, "log": log.name, "sent": result["ok"], "failed": result["failed"]}

	except Exception as e:
		frappe.db.rollback()
		msg = frappe.get_traceback()
		frappe.log_error(msg, "CSCart Sync failed")
		try:
			used = _schedule_retry()
			if log:
				_finish(log, "Failed", stats, start, error="\n".join(notes + [msg[-4000:]]), alert=used in (0, MAX_QUICK_RETRIES))
		except Exception:
			frappe.log_error(frappe.get_traceback(), "CSCart Sync: could not close the log")
		return {"status": "Failed", "error": str(e)}
	finally:
		lock.release()


def _execute(settings, plan, lock):
	client = api.get_client(settings)
	ok = failed = consecutive = done = 0
	errors, tripped = [], False
	began = time.monotonic()

	for i, action in enumerate(plan):
		try:
			lock.heartbeat()
		except LockLost:
			frappe.db.commit()  # keep what was already sent
			raise
		if time.monotonic() - began > SEND_BUDGET:
			break
		done += 1
		try:
			if action["action"] == "create":
				resp = client.create_product(action["payload"])
				new_pid = str((resp or {}).get("product_id") or "")
				if new_pid:
					_upsert_map_after_create(new_pid, action)
			else:
				client.update_product(action["product_id"], action["payload"])
				_update_map_after_send(action)
			ok += 1
			consecutive = 0
		except Exception as e:
			failed += 1
			# A product that no longer exists says nothing about the store's health.
			if getattr(e, "status_code", None) != 404:
				consecutive += 1
			errors.append("{0} ({1}): {2}".format(action["item_code"], action.get("product_id"), e))
			if action.get("product_id"):
				frappe.db.set_value("CSCart Product Map", action["product_id"], "last_error",
					str(e)[:500], update_modified=False)
			if consecutive >= MAX_CONSECUTIVE_FAILURES:
				tripped = True
				errors.append("Circuit breaker: stopped after {0} consecutive failures.".format(consecutive))
				break

		# A status change is committed at once: losing the oos_disabled flag in a crash
		# would leave that product disabled for good.
		if (i + 1) % COMMIT_EVERY == 0 or "status" in action["payload"]:
			frappe.db.commit()

	frappe.db.commit()
	return {"ok": ok, "failed": failed, "tripped": tripped, "not_sent": len(plan) - done,
		"error": "\n".join(errors[:200]) if errors else None}


def _update_map_after_send(action):
	values = {"last_synced_on": now_datetime(), "last_error": None}
	pl = action["payload"]
	if "amount" in pl:
		values["cscart_amount"] = pl["amount"]
	if "price" in pl:
		values["cscart_price"] = pl["price"]
	if "status" in pl:
		values["cscart_status"] = pl["status"]
	kinds = action.get("kind") or []
	if "oos-disable" in kinds:
		values["oos_disabled"] = 1
	elif "restock-enable" in kinds:
		values["oos_disabled"] = 0
	frappe.db.set_value("CSCart Product Map", action["product_id"], values, update_modified=False)


def _upsert_map_after_create(product_id, action):
	pl = action["payload"]
	if frappe.db.exists("CSCart Product Map", product_id):
		return
	frappe.get_doc({
		"doctype": "CSCart Product Map",
		"product_id": product_id,
		"sku": pl.get("product_code"),
		"sku_normalized": erp.normalize_sku(pl.get("product_code")),
		"product_name": clean_name(pl.get("product")),
		"item_code": action["item_code"],
		"cscart_status": pl.get("status"),
		"cscart_amount": pl.get("amount"),
		"cscart_price": pl.get("price"),
		"last_synced_on": now_datetime(),
		"created_by_sync": 1,
	}).insert(ignore_permissions=True)


def _finish(log, status, stats, start, plan=None, error=None, alert=True):
	log.reload()
	log.status = status
	log.finished_on = now_datetime()
	log.duration_sec = round(time.monotonic() - start, 1)
	log.stock_changes = stats.get("stock_changes", 0)
	log.price_changes = stats.get("price_changes", 0)
	log.disabled = stats.get("disabled", 0)
	log.created = stats.get("created", 0)
	log.failed = stats.get("failed", 0)
	log.unmatched_erp_items = stats.get("unmatched_erp_items", 0)
	if plan is not None:
		log.planned_changes = len(plan)
		log.changes = json.dumps(_summarize_plan(plan), indent=2, default=str)
	if error:
		log.errors = error[:5000]
	log.save(ignore_permissions=True)
	frappe.db.commit()
	if alert and (status in ("Failed", "Aborted") or (status == "Partial" and error)):
		_alert(log, status)


def _alert(log, status):
	"""Email the configured recipient when a run fails or aborts."""
	email = (frappe.db.get_single_value("CSCart Integration Settings", "alert_email") or "").strip()
	if not email:
		return
	# The same problem every run is one email, not one per run. Numbers are ignored
	# so "74 products" and "75 products" count as the same problem.
	same = re.sub(r"\d+", "#", "{0}|{1}".format(status, (log.errors or "")[:300]))
	key = "cscart_alert:" + uuid.uuid5(uuid.NAMESPACE_OID, same).hex
	try:
		cache = frappe.cache()
		if not cache.set(cache.make_key(key), 1, nx=True, ex=ALERT_EVERY):
			return
	except Exception:
		pass
	try:
		frappe.sendmail(
			recipients=[email],
			subject="[CS-Cart Sync] {0} — {1}".format(status, log.name),
			message=(
				"CS-Cart sync run <b>{0}</b> finished with status <b>{1}</b>.<br><br>"
				"Errors:<br><pre>{2}</pre>"
			).format(log.name, status, frappe.utils.escape_html((log.errors or "")[:2000])),
			now=True,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "CSCart alert email failed")


def _summarize_plan(plan):
	return [
		{
			"action": a["action"],
			**({"product_id": a["product_id"]} if a["action"] != "erp_price" else {}),
			"item_code": a["item_code"],
			"sku": a.get("sku"),
			"kind": a.get("kind"),
			"payload": a["payload"],
			**({"price_rule": a["price_rule"]} if a.get("price_rule") else {}),
		}
		for a in plan[:CHANGES_CAP]
	]


def _advance_success_stamp(settings, sync_type):
	values = {"last_sync_on": now_datetime(), "last_status": "OK"}
	if sync_type == "Full":
		values["last_full_sync_on"] = now_datetime()
	frappe.db.set_value("CSCart Integration Settings", None, values, update_modified=False)
	frappe.db.commit()


# ===========================================================================
# Housekeeping
# ===========================================================================

def run_map_refresh():
	"""Standalone product-map refresh, wrapped in its own log + lock."""
	lock = RunLock()
	if not lock.acquire():
		return {"skipped": "another run is in progress"}
	start, log, notes = time.monotonic(), None, []
	try:
		fail_abandoned_logs()
		log = _new_log("Map Refresh")
		result = refresh_product_map(notes, lock.heartbeat)
		log.changes = json.dumps(result, indent=2)
		log.save(ignore_permissions=True)
		_finish(log, "Partial" if notes else "Success", {}, start, error="\n".join(notes), alert=False)
		return {"status": log.status, **result}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "CSCart Map Refresh failed")
		if log:
			_finish(log, "Failed", {}, start, error=frappe.get_traceback())
		return {"status": "Failed", "error": str(e)}
	finally:
		lock.release()


def cleanup_logs():
	cutoff = frappe.utils.add_days(frappe.utils.nowdate(), -30)
	old = frappe.get_all("CSCart Sync Log", filters={"creation": ["<", cutoff]}, pluck="name")
	for name in old:
		frappe.delete_doc("CSCart Sync Log", name, ignore_permissions=True, force=True, delete_permanently=True)
	frappe.db.commit()
	return len(old)
