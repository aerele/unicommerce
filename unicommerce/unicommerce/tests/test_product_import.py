import copy
import dataclasses
import json
from typing import ClassVar
from unittest.mock import patch

import frappe
import requests
import responses
from ecommerce_core.ecommerce_core.doctype.ecommerce_item import ecommerce_item
from ecommerce_core.product_import import runner
from ecommerce_core.product_import.registry import get_provider

from unicommerce.product_import import UnicommerceProductImportAdapter
from unicommerce.unicommerce import product as uni_product
from unicommerce.unicommerce.constants import MODULE_NAME
from unicommerce.unicommerce.tests.test_client import TestCaseApiClient

SEARCH_URL = "https://demostaging.unicommerce.com/services/rest/v1/product/itemType/search"
ITEM_GET_URL = "https://demostaging.unicommerce.com/services/rest/v1/catalog/itemType/get"

SEARCH_PAGE = {
	"successful": True,
	"totalRecords": 8,
	"elements": [
		{"skuCode": "SKU-001", "name": "Amrutam Honey 500g", "enabled": True},
		{"skuCode": "SKU-002", "name": None, "enabled": True},
	],
}


class ProductImportTestCase(TestCaseApiClient):
	"""Runs every test against a clean slate for TEST_SKUS and undoes its writes afterwards.

	Other unicommerce suites commit items for the same SKUs, which would turn "created" into
	"skipped" (or fail with ItemPriceDuplicateItem), so they are purged inside the savepoint.
	"""

	TEST_SKUS = ("TITANIUM_WATCH", "UNI-RUNNER-2", "MC-100")
	RUNNER_BRAND = "Unicommerce Runner Test Brand"
	SAVEPOINT = "unicommerce_product_import_test"

	def setUp(self):
		super().setUp()
		frappe.db.savepoint(self.SAVEPOINT)
		self.purge_test_skus()

	def tearDown(self):
		frappe.db.rollback(save_point=self.SAVEPOINT)
		super().tearDown()

	def purge_test_skus(self):
		skus = ("in", self.TEST_SKUS)
		frappe.db.delete("Ecommerce Item", {"integration": MODULE_NAME, "integration_item_code": skus})
		frappe.db.delete("Ecommerce Item", {"erpnext_item_code": skus})
		frappe.db.delete("Item Price", {"item_code": skus})
		for child in ("Item Barcode", "Item Default", "Item Tax", "UOM Conversion Detail"):
			frappe.db.delete(child, {"parent": skus, "parenttype": "Item"})
		frappe.db.delete("Item", {"name": skus})
		frappe.db.delete("Brand", {"name": self.RUNNER_BRAND})


class TestUnicommerceProductImportAdapter(ProductImportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.adapter = UnicommerceProductImportAdapter(client=cls.client)

	def search_mock(self, body=SEARCH_PAGE, **kwargs):
		return self.responses.add(responses.POST, SEARCH_URL, status=200, json=body, **kwargs)

	def test_is_enabled_reflects_settings(self):
		"""requirement: the page only shows the provider when Unicommerce is enabled"""
		self.assertTrue(self.adapter.is_enabled())

	def test_get_products_maps_one_page(self):
		"""requirement: listing returns provider products with an opaque offset cursor"""
		self.search_mock()

		page = self.adapter.get_products(limit=2)

		self.assertEqual(
			[
				{"id": "SKU-001", "name": "Amrutam Honey 500g", "sku": "SKU-001"},
				{"id": "SKU-002", "name": "SKU-002", "sku": "SKU-002"},
			],
			page["products"],
		)
		self.assertEqual(page["total"], 8)
		self.assertEqual(page["next_cursor"], "o:2")
		self.assertEqual(
			{"searchOptions": {"displayStart": 0, "displayLength": 2, "getCount": True}},
			json.loads(self.responses.calls[0].request.body),
		)

	def test_get_products_follows_offset_cursor(self):
		"""requirement: the cursor resumes listing at the recorded offset"""
		self.search_mock()

		page = self.adapter.get_products(limit=2, cursor="o:6")

		request_body = json.loads(self.responses.calls[0].request.body)
		self.assertEqual(6, request_body["searchOptions"]["displayStart"])
		# 6 + 2 >= totalRecords: no further page
		self.assertIsNone(page["next_cursor"])

	def test_get_products_without_total_falls_back_to_page_length(self):
		"""requirement: a missing totalRecords does not break pagination"""
		self.search_mock(body={"successful": True, "elements": SEARCH_PAGE["elements"]})

		full_page = self.adapter.get_products(limit=2)
		last_page = self.adapter.get_products(limit=3)

		self.assertEqual(full_page["next_cursor"], "o:2")
		self.assertIsNone(full_page["total"])
		self.assertIsNone(last_page["next_cursor"])

	def test_get_products_passes_search_keyword(self):
		"""requirement: the page's search box filters the remote catalog"""
		body = {
			"keyword": "honey",
			"searchOptions": {"displayStart": 0, "displayLength": 2, "getCount": True},
		}
		self.search_mock(match=[responses.json_params_matcher(body)])

		self.adapter.get_products(limit=2, search="honey")

	def test_get_products_failure_raises(self):
		"""requirement: a failed search surfaces as an error instead of an empty catalog"""
		self.search_mock(body={"successful": False, "errors": [{"message": "boom"}]})

		# The error log commits, which would destroy this test's isolation savepoint.
		with patch("unicommerce.unicommerce.api_client.create_unicommerce_log"):
			self.assertRaises(frappe.ValidationError, self.adapter.get_products, 2)

	def test_get_provider_count(self):
		"""requirement: the stats card shows the remote catalog size"""
		self.search_mock()

		self.assertEqual(8, self.adapter.get_provider_count())

	def test_sync_product_creates_item_and_mapping(self):
		"""requirement: single sync imports the SKU and reports 'created'"""
		result = self.adapter.sync_product("TITANIUM_WATCH")

		self.assertEqual("created", result["action"])
		self.assertEqual("TITANIUM_WATCH", result["item_code"])
		self.assertTrue(frappe.db.exists("Item", "TITANIUM_WATCH"))
		self.assertTrue(ecommerce_item.is_synced(MODULE_NAME, "TITANIUM_WATCH"))

	def test_sync_product_of_synced_sku_is_a_no_op(self):
		"""requirement: re-syncing a mapped SKU does not fail and reports 'skipped'"""
		self.adapter.sync_product("TITANIUM_WATCH")

		result = self.adapter.sync_product("TITANIUM_WATCH")

		self.assertEqual("skipped", result["action"])
		self.assertEqual(1, frappe.db.count("Item", {"item_code": "TITANIUM_WATCH"}))


class TestUnicommerceProductSyncRunner(ProductImportTestCase):
	"""The shared Core runner driving the Unicommerce adapter end to end (HTTP mocked)."""

	RUNNER_SKU = "UNI-RUNNER-2"
	SKUS: ClassVar[list] = list(ProductImportTestCase.TEST_SKUS)

	def setUp(self):
		super().setUp()
		self.adapter = UnicommerceProductImportAdapter(client=self.client)
		self.provider = dataclasses.replace(get_provider("unicommerce"), adapter=self.adapter)

		item = copy.deepcopy(self.load_fixture("product-MC-100"))
		item["itemTypeDTO"].update(
			skuCode=self.RUNNER_SKU, scanIdentifier=self.RUNNER_SKU, brand=self.RUNNER_BRAND, ean="", upc=""
		)
		self.responses.add(
			responses.POST,
			ITEM_GET_URL,
			status=200,
			json=item,
			match=[responses.json_params_matcher({"skuCode": self.RUNNER_SKU})],
		)

	def run_selected(self, skus):
		"""Run a selected-products sync; the runner's own logs are mocked (they commit by design)."""
		with (
			patch.object(runner, "get_provider", return_value=self.provider),
			patch.object(runner, "create_integration_log") as integration_log,
			patch.object(frappe.db, "commit") as commit,
		):
			result = runner.run_bulk_sync_job("unicommerce", product_ids=skus)

		commit.assert_not_called()  # nothing inside a product savepoint may commit
		self.assertEqual(result["status"], integration_log.call_args.kwargs["status"])
		return result

	def assert_imported(self, sku):
		self.assertTrue(frappe.db.exists("Item", sku))
		self.assertTrue(ecommerce_item.is_synced(MODULE_NAME, sku))

	def test_all_products_succeed(self):
		"""requirement: 3 SKUs through the Core runner -> Success, 3 items, no savepoint error"""
		result = self.run_selected(self.SKUS)

		self.assertEqual("Success", result["status"])
		self.assertEqual((3, 0, []), (result["created"], result["failed"], result["failed_ids"]))
		for sku in self.SKUS:
			self.assert_imported(sku)

	def test_failing_product_is_rolled_back_alone(self):
		"""requirement: one failing SKU leaves no partial rows; the others persist -> Partial Success"""
		create_item_dict = uni_product._create_item_dict

		def fail_after_partial_write(uni_item):
			item_dict = create_item_dict(uni_item)  # inserts the SKU's Brand: a partial write
			if uni_item["skuCode"] == self.RUNNER_SKU:
				raise frappe.ValidationError("boom")
			return item_dict

		with patch.object(uni_product, "_create_item_dict", side_effect=fail_after_partial_write):
			result = self.run_selected(self.SKUS)

		self.assertEqual("Partial Success", result["status"])
		self.assertEqual(
			(2, 1, [self.RUNNER_SKU]), (result["created"], result["failed"], result["failed_ids"])
		)
		self.assert_imported("TITANIUM_WATCH")
		self.assert_imported("MC-100")
		self.assertFalse(frappe.db.exists("Item", self.RUNNER_SKU))
		self.assertFalse(ecommerce_item.is_synced(MODULE_NAME, self.RUNNER_SKU))
		self.assertFalse(frappe.db.exists("Brand", self.RUNNER_BRAND))

	def test_search_retries_transient_http_errors(self):
		"""requirement: a 503 from item search is retried with backoff instead of aborting"""
		self.responses.add(responses.POST, SEARCH_URL, status=503)
		self.responses.add(responses.POST, SEARCH_URL, status=503)
		self.responses.add(responses.POST, SEARCH_URL, status=200, json=SEARCH_PAGE)

		with patch.object(runner, "sleep") as sleep, patch(
			"unicommerce.unicommerce.api_client.create_unicommerce_log"
		):
			page = runner._fetch_products_page_with_retry(self.provider)

		self.assertEqual(["SKU-001", "SKU-002"], [p["id"] for p in page["products"]])
		self.assertEqual(3, len(self.responses.calls))
		self.assertEqual(2, sleep.call_count)

	def test_search_does_not_retry_client_errors(self):
		"""requirement: a 400 is deterministic and surfaces immediately with its status code"""
		self.responses.add(responses.POST, SEARCH_URL, status=400)

		with patch.object(runner, "sleep") as sleep, patch(
			"unicommerce.unicommerce.api_client.create_unicommerce_log"
		):
			with self.assertRaises(requests.HTTPError) as ctx:
				runner._fetch_products_page_with_retry(self.provider)

		self.assertEqual(400, ctx.exception.response.status_code)
		self.assertEqual(1, len(self.responses.calls))
		sleep.assert_not_called()

	def test_synced_product_is_skipped_without_import(self):
		"""requirement: an already synced SKU is skipped without fetching or importing it"""
		self.adapter.sync_product("TITANIUM_WATCH")

		with patch("unicommerce.product_import._import_product") as import_product:
			result = self.run_selected(["TITANIUM_WATCH"])

		import_product.assert_not_called()
		self.assertEqual("Success", result["status"])
		self.assertEqual((0, 1, 0), (result["created"], result["skipped"], result["failed"]))
