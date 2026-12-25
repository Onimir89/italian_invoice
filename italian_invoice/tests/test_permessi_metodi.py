"""Fase #154: every whitelisted method that reads or writes a document checks the caller's rights on it."""

import json
from unittest import mock

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from italian_invoice.api.delivery_note_billing_adjustment import calculate_billing_gap
from italian_invoice.api.sales_invoice import recalculate_payment_schedule
from italian_invoice.tests.fixtures import TEST_COMPANY as COMPANY
from italian_invoice.tests.test_numerazione import CUSTOMER, ITEM, _anagrafica, _crea_anagrafiche
from italian_invoice.utilities import fatture_passive

SUPPLIER = "_Test Permessi Fornitore"
SUPPLIER_VAT = "09876543210"
TERMS = "_Test Permessi 30 giorni"


class TestPermessiMetodi(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_crea_anagrafiche()
		_anagrafica(
			"Payment Terms Template", TERMS, template_name=TERMS,
			terms=[{"invoice_portion": 100, "due_date_based_on": "Day(s) after invoice date", "credit_days": 30}],
		)
		_anagrafica("Supplier Group", "_Test Permessi Gruppo", supplier_group_name="_Test Permessi Gruppo")
		_anagrafica(
			"Supplier", {"supplier_name": SUPPLIER},
			supplier_name=SUPPLIER, supplier_group="_Test Permessi Gruppo", tax_id=SUPPLIER_VAT,
		)
		cls.customer = frappe.db.get_value("Customer", {"customer_name": CUSTOMER}, "name")
		cls.supplier = frappe.db.get_value("Supplier", {"supplier_name": SUPPLIER}, "name")

	def setUp(self):
		# the methods commit: keep the test documents out of the site
		commit = mock.patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		frappe.db.savepoint("fase154")
		self.addCleanup(frappe.db.rollback, save_point="fase154")
		self.addCleanup(frappe.set_user, "Administrator")

	def _come(self, *ruoli):
		email = f"fase154-{'-'.join(ruoli).lower().replace(' ', '')}@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc({
				"doctype": "User", "email": email, "first_name": "Fase154", "send_welcome_email": 0,
				"roles": [{"role": ruolo} for ruolo in ruoli],
			}).insert(ignore_permissions=True)
		frappe.set_user(email)

	def _fattura(self):
		frappe.db.set_value("Company", COMPANY, "custom_numero_alla_conferma", 0)
		doc = frappe.get_doc({
			"doctype": "Sales Invoice", "company": COMPANY, "customer": self.customer, "currency": "EUR",
			"items": [{"item_code": ITEM, "qty": 1, "rate": 100}],
		}).insert(ignore_permissions=True)
		doc.submit()
		doc.db_set("payment_terms_template", TERMS)
		return doc

	def _ddt(self):
		doc = frappe.get_doc({
			"doctype": "Delivery Note", "company": COMPANY, "customer": self.customer, "currency": "EUR",
			"items": [{"item_code": ITEM, "qty": 1, "rate": 100}],
		}).insert(ignore_permissions=True)
		doc.submit()
		return doc

	def _ordine(self):
		doc = frappe.get_doc({
			"doctype": "Purchase Order", "company": COMPANY, "supplier": self.supplier, "currency": "EUR",
			"schedule_date": add_days(today(), 7), "items": [{"item_code": ITEM, "qty": 1, "rate": 70}],
		}).insert(ignore_permissions=True)
		doc.submit()
		return doc

	def test_scadenze_solo_con_il_diritto_sulla_fattura(self):
		fattura = self._fattura()
		prima = frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["name", "due_date"])
		self._come("Sales User")
		with self.assertRaises(frappe.PermissionError):
			recalculate_payment_schedule(fattura.name)
		self.assertEqual(frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["name", "due_date"]), prima)

	def test_scadenze_di_una_confermata_vogliono_il_diritto_di_conferma(self):
		# as Frappe does for any change to a submitted document
		fattura = self._fattura()
		self._come("Accounts User")
		negato = lambda doctype, ptype="read", *args, **kwargs: ptype != "submit"  # noqa: E731
		with mock.patch("frappe.permissions.has_permission", negato), self.assertRaises(frappe.PermissionError):
			recalculate_payment_schedule(fattura.name)

	def test_scadenze_ricalcolate_da_chi_puo(self):
		fattura = self._fattura()
		self._come("Accounts User")
		self.assertTrue(recalculate_payment_schedule(fattura.name)["success"])
		self.assertEqual(
			getdate(frappe.db.get_value("Sales Invoice", fattura.name, "due_date")),
			getdate(add_days(fattura.posting_date, 30)),
		)

	def test_importi_del_ddt_solo_a_chi_lo_legge(self):
		ddt = self._ddt()
		self._come("Purchase User")
		self.assertRaises(frappe.PermissionError, calculate_billing_gap, ddt.name)
		self._come("Accounts User")
		self.assertEqual(calculate_billing_gap(ddt.name)["billing_gap"], 100)

	def test_associazioni_fornitore_articolo_non_chiamabili_dal_browser(self):
		self._come("Accounts User")
		self.assertRaises(
			frappe.PermissionError, frappe.is_whitelisted, fatture_passive.save_item_supplier_mappings
		)

	def test_ordini_aperti_solo_a_chi_li_legge(self):
		ordine = self._ordine()
		self._come("Accounts User")  # reads the supplier, not its orders
		self.assertEqual(fatture_passive.get_open_purchase_documents_summary(SUPPLIER_VAT)["purchase_orders"], [])
		self._come("Purchase User")
		ordini = fatture_passive.get_open_purchase_documents_summary(SUPPLIER_VAT)["purchase_orders"]
		self.assertIn(ordine.name, [riga.name for riga in ordini])

	def test_fattura_da_ordine_solo_a_chi_legge_la_fattura_sdi(self):
		ordine = self._ordine()
		sdi = frappe.get_doc({
			"doctype": "Fattura Fornitori SDI", "via_webhook": 1, "company": COMPANY, "partita_iva_fornitore": SUPPLIER_VAT,
			"dati_fattura": json.dumps({"fattura_elettronica_body": [{"dati_generali": {"dati_generali_documento": {
				"numero": "T154", "data": today()}}}]}),
		}).insert(ignore_permissions=True)
		crea = fatture_passive.create_purchase_invoice_from_document
		self._come("Purchase User", "Accounts User")
		self.assertRaises(frappe.PermissionError, crea, ordine.name, "Purchase Order", "T154", sdi.name)
		frappe.set_user("Administrator")
		self.assertTrue(crea(ordine.name, "Purchase Order", "T154", sdi.name))

	def test_articoli_solo_a_chi_li_legge(self):
		righe = json.dumps([{"numero_linea": 1, "descrizione": ITEM}])
		cerca = ("Item", ITEM, "name", 0, 20, {"default_supplier": self.supplier})
		self._come("Projects User")
		self.assertRaises(frappe.PermissionError, fatture_passive.get_items_by_supplier, *cerca)
		self.assertRaises(frappe.PermissionError, fatture_passive.find_matching_items, self.supplier, righe)
		self._come("Accounts User")
		self.assertIn(ITEM, [riga[0] for riga in fatture_passive.get_items_by_supplier(*cerca)])
		self.assertEqual(fatture_passive.find_matching_items(self.supplier, righe), {})
