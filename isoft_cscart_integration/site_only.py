# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

"""Products that exist on the website but not in the ERP, and deleting them.

"Not in the ERP" is strict: the website SKU matches no Item at all — disabled,
non-stock, variant and filtered-out Items all count as existing — neither by item
code, nor by the configured SKU field, nor by barcode. This is much narrower than
"unmatched" on the Products page, which also covers Items the sync skips.

Deleting is permanent on the store, so every product is checked again, one by one,
at the moment of deletion, and saved in CSCart Deleted Product first."""

import json
import time

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from isoft_cscart_integration import api, erp, sync

SETTINGS_DT = "CSCart Integration Settings"
MAX_PER_JOB = 500


def erp_skus(settings=None):
	"""Every normalised SKU that means "this exists in the ERP"."""
	settings = settings or frappe.get_single(SETTINGS_DT)
	field = settings.sku_field or "item_code"
	values = set(frappe.db.sql_list("select name from `tabItem`"))
	if field != "item_code" and frappe.get_meta("Item").has_field(field):
		values.update(frappe.get_all("Item", pluck=field, limit_page_length=0))
	values.update(frappe.db.sql_list("select barcode from `tabItem Barcode`"))
	return {n for n in (erp.normalize_sku(v) for v in values) if n}


def get_rows(settings=None):
	known = erp_skus(settings)
	rows = frappe.get_all("CSCart Product Map",
		fields=["product_id", "sku", "sku_normalized", "product_name", "cscart_status", "cscart_amount", "cscart_price"],
		order_by="sku asc", limit_page_length=0)
	return [r for r in rows if not r.sku_normalized or r.sku_normalized not in known]


def check_deletable(product_id, known):
	"""(map row, reason it must not be deleted or None)."""
	row = frappe.db.get_value("CSCart Product Map", product_id,
		["product_id", "sku", "sku_normalized", "product_name", "item_code", "cscart_status", "cscart_amount", "cscart_price"], as_dict=True)
	if not row:
		return None, _("Not in the product map any more")
	if row.item_code or (row.sku_normalized and row.sku_normalized in known):
		return row, _("It exists in the ERP now")
	return row, None


def run_delete(product_ids, user):
	"""Background job. One product at a time: check, back up, delete, confirm."""
	lock = sync.RunLock()
	if not lock.acquire():
		_log_busy(product_ids, user)
		return {"skipped": "a sync is running"}
	start, log, done = time.monotonic(), None, {"Deleted": 0, "Skipped": 0, "Failed": 0}
	errors, consecutive = [], 0
	try:
		sync.fail_abandoned_logs()
		log = sync._new_log("Delete")
		settings = frappe.get_single(SETTINGS_DT)
		if settings.dry_run:
			raise api.CSCartError(_("Dry Run is on: nothing was deleted."))
		client = api.get_client(settings)
		known = erp_skus(settings)
		for pid in product_ids:
			lock.heartbeat()
			if time.monotonic() - start > sync.SEND_BUDGET:
				errors.append(_("Stopped after {0} minutes; select the remaining products again.").format(sync.SEND_BUDGET // 60))
				break
			result, message = _delete_one(client, str(pid), known, user)
			done[result] += 1
			frappe.db.commit()
			if result == "Failed":
				consecutive += 1
				errors.append("{0}: {1}".format(pid, message))
				if consecutive >= sync.MAX_CONSECUTIVE_FAILURES:
					errors.append(_("Stopped after {0} failures in a row.").format(consecutive))
					break
			else:
				consecutive = 0
		log.reload()
		log.planned_changes = len(product_ids)
		log.changes = json.dumps(done, indent=2)
		log.save(ignore_permissions=True)
		final = "Success" if not errors else ("Partial" if done["Deleted"] else "Failed")
		sync._finish(log, final, {"failed": done["Failed"]}, start, error="\n".join(errors), alert=False)
		return dict(done, status=final)
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "CSCart delete products failed")
		if log:
			sync._finish(log, "Failed", {"failed": done["Failed"]}, start, error="\n".join(errors + [str(e)]), alert=False)
		return dict(done, status="Failed", error=str(e))
	finally:
		lock.release()


def _delete_one(client, pid, known, user):
	row, reason = check_deletable(pid, known)
	if reason:
		return _record(pid, row, "Skipped", reason, user)
	try:
		live = client.get_product(pid)
	except api.CSCartError as e:
		if e.status_code != 404:
			return _record(pid, row, "Failed", str(e), user)
		frappe.delete_doc("CSCart Product Map", pid, ignore_permissions=True, force=True)
		return _record(pid, row, "Skipped", _("Already gone from the website"), user)
	if not isinstance(live, dict) or str(live.get("product_id") or "") != pid:
		return _record(pid, row, "Failed", _("The website returned a different product"), user)
	# The map can be hours old: judge the product as it is on the website right now.
	norm = erp.normalize_sku(live.get("product_code"))
	if norm != (row.sku_normalized or None):
		return _record(pid, row, "Skipped", _("Its SKU changed on the website to {0}").format(live.get("product_code")), user, live)
	if norm and norm in known:
		return _record(pid, row, "Skipped", _("It exists in the ERP now"), user, live)

	# Saved before deleting, so a crash in between still leaves the backup.
	name = _record(pid, row, "Failed", _("Deletion started"), user, live, name_only=True)
	frappe.db.commit()
	try:
		client.delete_product(pid)
		try:
			client.get_product(pid)
			result, message = "Failed", _("The website still has this product after the delete request")
		except api.CSCartError as e:
			if e.status_code != 404:
				raise
			result, message = "Deleted", ""
	except api.CSCartError as e:
		result, message = "Failed", str(e)
	frappe.db.set_value("CSCart Deleted Product", name, {"result": result, "message": message[:500]})
	if result == "Deleted":
		frappe.delete_doc("CSCart Product Map", pid, ignore_permissions=True, force=True)
	return result, message


def _record(pid, row, result, message, user, live=None, name_only=False):
	row = row or frappe._dict()
	doc = frappe.get_doc({
		"doctype": "CSCart Deleted Product", "product_id": pid, "sku": row.sku,
		"product_name": sync.clean_name(row.product_name), "site_status": row.cscart_status,
		"site_amount": cint(row.cscart_amount), "site_price": flt(row.cscart_price),
		"result": result, "message": str(message)[:500], "requested_by": user, "deleted_on": now_datetime(),
		"backup": json.dumps(live, indent=1, default=str, ensure_ascii=False) if live else None,
	}).insert(ignore_permissions=True)
	return doc.name if name_only else (result, message)


def _log_busy(product_ids, user):
	log = sync._new_log("Delete")
	log.status = "Aborted"
	log.finished_on = now_datetime()
	log.planned_changes = len(product_ids)
	log.errors = _("A sync was running, so nothing was deleted. Try again when it finishes. Requested by {0}.").format(user)
	log.save(ignore_permissions=True)
	frappe.db.commit()
