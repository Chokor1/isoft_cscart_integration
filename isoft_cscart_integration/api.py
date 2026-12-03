# Copyright (c) 2026, ITEC and contributors
# For license information, please see license.txt

"""Thin client for the CS-Cart REST API.

Auth is HTTP Basic: username = admin user's email, password = that user's API key.
Only the endpoints phase 1 needs are implemented: list, update (partial), create, ping.

A Cloudflare challenge returns an HTML body, not JSON, so every response is checked
for a JSON content type / parseable body before it is trusted.
"""

import time

import frappe
import requests
from frappe import _


class CSCartError(frappe.ValidationError):
	def __init__(self, message="", status_code=None):
		super(CSCartError, self).__init__(message)
		self.status_code = status_code


DEFAULT_TIMEOUT = 30
LIST_TIMEOUT = 90  # reading the catalogue is much slower than updating one product
LIST_PAGE_SIZE = 250
# 0, not "false": PHP treats the string "false" as truthy and loads heavy data.
LIST_LEAN_PARAMS = {
	"get_features": 0,
	"get_detailed": 0,
	"get_icon": 0,
	"get_additional": 0,
	"get_options": 0,
}


class CSCartClient:
	def __init__(self, store_url, api_user, api_key, verify_ssl=True, timeout=DEFAULT_TIMEOUT):
		if not (store_url and api_user and api_key):
			raise CSCartError(_("CS-Cart connection is not configured (store URL, user or key missing)."))
		self.base = store_url.strip().rstrip("/") + "/api/"
		self.verify_ssl = bool(verify_ssl)
		self.timeout = int(timeout or DEFAULT_TIMEOUT)
		self.session = requests.Session()
		self.session.auth = (api_user.strip(), api_key)
		self.session.headers.update(
			{
				"Content-Type": "application/json",
				"Accept": "application/json",
				"User-Agent": "ERPNext-CSCart-Sync/1.0",
			}
		)

	# ---- low level -------------------------------------------------------

	def _request(self, method, path, params=None, json_body=None, _retries=2, timeout=None):
		url = self.base + path.lstrip("/")
		last_exc = None
		if method == "POST":
			_retries = 0  # a create that timed out may have worked: never send it twice
		for attempt in range(_retries + 1):
			try:
				resp = self.session.request(
					method,
					url,
					params=params,
					json=json_body,
					timeout=timeout or self.timeout,
					verify=self.verify_ssl,
				)
			except requests.RequestException as e:
				last_exc = e
				if attempt < _retries:
					time.sleep(1.5 * (attempt + 1))
					continue
				raise CSCartError(_("CS-Cart request failed: {0}").format(e))

			# Retry transient statuses.
			if resp.status_code in (429, 500, 502, 503, 504) and attempt < _retries:
				time.sleep(1.5 * (attempt + 1))
				continue

			return self._parse(resp)

		if last_exc:
			raise CSCartError(_("CS-Cart request failed: {0}").format(last_exc))

	def _parse(self, resp):
		ct = (resp.headers.get("Content-Type") or "").lower()
		if resp.status_code == 204:
			return None
		if resp.status_code == 401:
			raise CSCartError(_("CS-Cart authentication failed (401). Check the API user and key."), 401)
		if resp.status_code == 403:
			raise CSCartError(
				_(
					"CS-Cart returned 403 (forbidden / Cloudflare challenge). "
					"Ask the site owner to add a WAF skip rule for /api/* from this server's IP."
				),
				403,
			)
		if "application/json" not in ct and "text/json" not in ct:
			snippet = (resp.text or "")[:200].replace("\n", " ")
			raise CSCartError(
				_("CS-Cart returned a non-JSON response ({0}). First bytes: {1}").format(
					resp.status_code, snippet
				),
				resp.status_code,
			)
		try:
			data = resp.json()
		except ValueError:
			raise CSCartError(_("CS-Cart returned an unparseable JSON body ({0}).").format(resp.status_code))

		if resp.status_code >= 400:
			msg = ""
			if isinstance(data, dict):
				msg = data.get("message") or data.get("error") or frappe.as_json(data)[:300]
			raise CSCartError(_("CS-Cart error {0}: {1}").format(resp.status_code, msg), resp.status_code)
		return data

	# ---- endpoints -------------------------------------------------------

	def ping(self):
		"""Return the total product count, proving auth + reachability."""
		data = self._request(
			"GET",
			"products",
			params={"items_per_page": 1, "page": 1, **LIST_LEAN_PARAMS},
		)
		total = 0
		if isinstance(data, dict):
			total = int((data.get("params") or {}).get("total_items") or 0)
		return total

	def _list_page(self, page, sort_by):
		data = self._request("GET", "products", timeout=max(self.timeout, LIST_TIMEOUT), _retries=3, params={
			"items_per_page": LIST_PAGE_SIZE, "page": page,
			"sort_by": sort_by, "sort_order": "asc", **LIST_LEAN_PARAMS,
		}) or {}
		return data.get("products") or [], int((data.get("params") or {}).get("total_items") or 0)

	def list_products(self, heartbeat=None):
		"""Read the whole catalogue. Returns ({product_id: product}, complete).

		Pages only line up under a fixed order, so sort by product ID; a store that
		ignores that sort falls back to product code. `complete` is True only when
		we hold exactly as many distinct products as CS-Cart says exist, before and
		after — anything else (a page boundary that moved, a truncated read) is not
		proof that a missing product is gone."""
		sort_by = "product_id"
		rows, total = self._list_page(1, sort_by)
		ids = [int(p.get("product_id") or 0) for p in rows]
		if ids != sorted(ids):
			sort_by = "code"
			rows, total = self._list_page(1, sort_by)
		first_total, page, fetched, products = total, 1, 0, {}
		while rows:
			fetched += len(rows)
			for p in rows:
				pid = str(p.get("product_id") or "")
				if pid:
					products[pid] = p
			if heartbeat:
				heartbeat()
			if total and fetched >= total:
				break
			page += 1
			rows, total = self._list_page(page, sort_by)
		return products, bool(products) and len(products) == total == first_total

	def get_product(self, product_id):
		return self._request("GET", "products/{0}".format(int(product_id)))

	def delete_product(self, product_id):
		"""Delete one product. Already gone (404) counts as deleted."""
		try:
			return self._request("DELETE", "products/{0}".format(int(product_id)))
		except CSCartError as e:
			if e.status_code == 404:
				return None
			raise

	def update_product(self, product_id, payload):
		"""PUT a partial payload. Only the keys present are changed server-side."""
		if not payload:
			return None
		return self._request("PUT", "products/{0}".format(product_id), json_body=payload)

	def create_product(self, payload):
		return self._request("POST", "products", json_body=payload)


def get_client(settings=None):
	"""Build a client from CSCart Integration Settings."""
	settings = settings or frappe.get_single("CSCart Integration Settings")
	return CSCartClient(
		store_url=settings.store_url,
		api_user=settings.api_user,
		api_key=settings.get_password("api_key") if settings.api_key else None,
		verify_ssl=settings.verify_ssl,
		timeout=settings.request_timeout,
	)
