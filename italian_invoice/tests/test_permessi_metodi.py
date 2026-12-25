"""Fase #154: every whitelisted method that reads or writes a document checks the caller's rights on it."""

import json
from unittest import mock

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from italian_invoice.api.delivery_note_billing_adjustment import (
	calculate_billing_gap,
	force_billing_complete,
	revert_billing_adjustment,
)
from italian_invoice.api.sales_invoice import recalculate_payment_schedule
from italian_invoice.italian_invoice.report.registro_iva_acquisti import registro_iva_acquisti as acquisti
from italian_invoice.italian_invoice.report.registro_iva_vendite import registro_iva_vendite as vendite
from italian_invoice.tests.fixtures import TEST_COMPANY as COMPANY
from italian_invoice.tests.test_numerazione import CUSTOMER, ITEM, _anagrafica, _crea_anagrafiche
from italian_invoice.utilities import fatture, fatture_passive

SUPPLIER = "_Test Permessi Fornitore"
SUPPLIER_VAT = "09876543210"
TERMS = "_Test Permessi 30 giorni"
FATTURA = {
	"fattura_elettronica_header": {
		"cedente_prestatore": {
			"dati_anagrafici": {"id_fiscale_iva": {"id_paese": "IT", "id_codice": SUPPLIER_VAT}}
		}
	},
	"fattura_elettronica_body": [
		{
			"dati_generali": {
				"dati_generali_documento": {"numero": "T154", "data": today(), "tipo_documento": "TD01"}
			},
			"dati_beni_servizi": {
				"dettaglio_linee": [
					{
						"numero_linea": 1,
						"descrizione": "Servizio",
						"quantita": "1",
						"prezzo_unitario": "70",
						"prezzo_totale": "70",
						"aliquota_iva": "0",
					}
				],
				"dati_riepilogo": [{"aliquota_iva": "0", "imponibile_importo": "70", "imposta": "0"}],
			},
		}
	],
}


class TestPermessiMetodi(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_crea_anagrafiche()
		_anagrafica(
			"Payment Terms Template",
			TERMS,
			template_name=TERMS,
			terms=[
				{"invoice_portion": 100, "due_date_based_on": "Day(s) after invoice date", "credit_days": 30}
			],
		)
		_anagrafica("Supplier Group", "_Test Permessi Gruppo", supplier_group_name="_Test Permessi Gruppo")
		_anagrafica(
			"Supplier",
			{"supplier_name": SUPPLIER},
			supplier_name=SUPPLIER,
			supplier_group="_Test Permessi Gruppo",
			tax_id=SUPPLIER_VAT,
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
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Fase154",
					"send_welcome_email": 0,
					"roles": [{"role": ruolo} for ruolo in ruoli],
				}
			).insert(ignore_permissions=True)
		frappe.set_user(email)

	def _fattura(self, conferma=True):
		frappe.db.set_value("Company", COMPANY, "custom_numero_alla_conferma", 0)
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": COMPANY,
				"customer": self.customer,
				"currency": "EUR",
				"items": [{"item_code": ITEM, "qty": 1, "rate": 100}],
			}
		).insert(ignore_permissions=True)
		if conferma:
			doc.submit()
		doc.db_set("payment_terms_template", TERMS)
		return doc

	def _ddt(self, rate=100):
		doc = frappe.get_doc(
			{
				"doctype": "Delivery Note",
				"company": COMPANY,
				"customer": self.customer,
				"currency": "EUR",
				"items": [{"item_code": ITEM, "qty": 1, "rate": rate}],
			}
		).insert(ignore_permissions=True)
		doc.submit()
		return doc

	def _ordine(self):
		doc = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"company": COMPANY,
				"supplier": self.supplier,
				"currency": "EUR",
				"schedule_date": add_days(today(), 7),
				"items": [{"item_code": ITEM, "qty": 1, "rate": 70}],
			}
		).insert(ignore_permissions=True)
		doc.submit()
		return doc

	def _ricevuta(self):
		doc = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": COMPANY,
				"supplier": self.supplier,
				"currency": "EUR",
				"items": [{"item_code": ITEM, "qty": 1, "rate": 70}],
			}
		).insert(ignore_permissions=True)
		doc.submit()
		return doc

	def _sdi(self):
		return frappe.get_doc(
			{
				"doctype": "Fattura Fornitori SDI",
				"via_webhook": 1,
				"company": COMPANY,
				"partita_iva_fornitore": SUPPLIER_VAT,
				"dati_fattura": json.dumps(FATTURA),
			}
		).insert(ignore_permissions=True)

	def _altro_articolo(self):
		utente, nome = frappe.session.user, "_Test Permessi Altro"
		frappe.set_user("Administrator")
		_anagrafica(
			"Item",
			nome,
			item_code=nome,
			stock_uom="Nos",
			is_stock_item=0,
			item_group="_Test Numerazione Gruppo Articoli",
		)
		frappe.set_user(utente)
		return nome

	def _senza(self, diritto):
		"""The user of the test without one right, the others as they are."""
		vero = frappe.permissions.has_permission
		return mock.patch(
			"frappe.permissions.has_permission",
			lambda doctype, ptype="read", *args, **kwargs: (
				ptype != diritto and vero(doctype, ptype, *args, **kwargs)
			),
		)

	def _solo(self, doctype, nome):
		"""User Permission: the user of the test sees one record only of that doctype."""
		utente = frappe.session.user
		frappe.set_user("Administrator")
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": utente,
				"allow": doctype,
				"for_value": nome,
				"apply_to_all_doctypes": 1,
			}
		).insert(ignore_permissions=True)
		frappe.set_user(utente)

	# Sales Invoice

	def test_scadenze_solo_con_il_diritto_sulla_fattura(self):
		fattura = self._fattura()
		prima = frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["name", "due_date"])
		self._come("Sales User")
		with self.assertRaises(frappe.PermissionError):
			recalculate_payment_schedule(fattura.name)
		self.assertEqual(
			frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["name", "due_date"]), prima
		)

	def test_scadenze_di_una_confermata_vogliono_il_diritto_di_conferma(self):
		# as Frappe does for any change to a submitted document
		fattura = self._fattura()
		self._come("Accounts User")
		with self._senza("submit"), self.assertRaises(frappe.PermissionError):
			recalculate_payment_schedule(fattura.name)

	def test_scadenze_di_una_bozza_vogliono_la_scrittura(self):
		bozza = self._fattura(conferma=False)
		self._come("Accounts User")
		with self._senza("write"), self.assertRaises(frappe.PermissionError):
			recalculate_payment_schedule(bozza.name)
		with self._senza("submit"):
			self.assertTrue(recalculate_payment_schedule(bozza.name)["success"])

	def test_scadenze_di_una_annullata_non_si_toccano(self):
		fattura = self._fattura()
		fattura.cancel()
		self._come("Accounts User")
		with self.assertRaisesRegex(frappe.ValidationError, "annullata"):
			recalculate_payment_schedule(fattura.name)

	def test_scadenze_ricalcolate_da_chi_puo(self):
		fattura = self._fattura()
		self._come("Accounts User")
		self.assertTrue(recalculate_payment_schedule(fattura.name)["success"])
		self.assertEqual(
			getdate(frappe.db.get_value("Sales Invoice", fattura.name, "due_date")),
			getdate(add_days(fattura.posting_date, 30)),
		)

	def test_scadenze_con_una_rata_pagata_non_si_toccano(self):
		# portal #156: the new rows would start again from zero paid
		fattura = self._fattura()
		campi = ["name", "due_date", "paid_amount", "outstanding"]
		rata = frappe.db.get_value("Payment Schedule", {"parent": fattura.name}, "name")
		frappe.db.set_value("Payment Schedule", rata, {"paid_amount": 40, "outstanding": 60})
		prima = frappe.get_all("Payment Schedule", {"parent": fattura.name}, campi)
		self._come("Accounts User")
		with self.assertRaisesRegex(frappe.ValidationError, "già pagata"):
			recalculate_payment_schedule(fattura.name)
		self.assertEqual(frappe.get_all("Payment Schedule", {"parent": fattura.name}, campi), prima)

	def _paga(self, fattura, importo):
		pagamento = get_payment_entry("Sales Invoice", fattura.name, party_amount=importo, bank_account=self._cassa())
		pagamento.update({"reference_no": "T156", "reference_date": today()})
		return pagamento.insert(ignore_permissions=True).submit()

	def _cassa(self):
		return frappe.db.get_value("Account", {"company": COMPANY, "account_type": "Cash", "is_group": 0}, "name")

	def _rifiutata(self, fattura):
		prima = frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["*"])
		self._come("Accounts User")
		with self.assertRaisesRegex(frappe.ValidationError, "già pagata"):
			recalculate_payment_schedule(fattura.name)
		self.assertEqual(frappe.get_all("Payment Schedule", {"parent": fattura.name}, ["*"]), prima)
		frappe.set_user("Administrator")

	def test_scadenze_dopo_un_pagamento_vero_o_uno_sconto_non_si_toccano(self):
		# a payment ERPNext does not write on the instalments: only the invoice knows it
		fattura = self._fattura()
		self._paga(fattura, 40)
		self.assertFalse(frappe.db.exists("Payment Schedule", {"parent": fattura.name, "paid_amount": ["!=", 0]}))
		self.assertEqual(frappe.db.get_value("Sales Invoice", fattura.name, "outstanding_amount"), 60)
		self._rifiutata(fattura)
		scontata = self._fattura()
		rata = frappe.db.get_value("Payment Schedule", {"parent": scontata.name}, "name")
		frappe.db.set_value("Payment Schedule", rata, {"discounted_amount": 100, "outstanding": 0})
		self._rifiutata(scontata)

	def test_scadenze_con_un_acconto_scalato_non_si_toccano(self):
		for conferma in (True, False):
			with self.subTest(conferma=conferma):
				fattura = self._fattura(conferma=conferma)
				fattura.db_set({"total_advance": 40, "outstanding_amount": 60})
				self._rifiutata(fattura)

	def test_la_nota_di_credito_non_eredita_il_pagato(self):
		fattura = self._fattura()
		self._paga(fattura, 40)
		rata = frappe.db.get_value("Payment Schedule", {"parent": fattura.name}, "name")
		frappe.db.set_value("Payment Schedule", rata, {"paid_amount": 40, "outstanding": 60})
		campi = ("payment_amount", "outstanding", "paid_amount", "discounted_amount")
		in_euro = ("base_payment_amount", "base_outstanding", "base_paid_amount")
		for prezzo in (100, 30):  # the whole invoice, a part of it
			with self.subTest(prezzo=prezzo):
				nota = make_sales_return(fattura.name)
				nota.items[0].rate = prezzo
				nota.insert(ignore_permissions=True)
				nota.save(ignore_permissions=True)  # the second save does not add them again
				self.assertEqual([[riga.get(campo) for campo in campi] for riga in nota.payment_schedule], [[prezzo, prezzo, 0, 0]])
				self.assertEqual([[riga.get(campo) for campo in in_euro] for riga in nota.payment_schedule], [[prezzo, prezzo, 0]])

	def test_le_rate_della_nota_di_credito_fanno_il_suo_totale(self):
		fattura = self._fattura()
		rata = frappe.get_doc("Payment Schedule", {"parent": fattura.name})
		rata.db_set({"invoice_portion": 33.33, "payment_amount": 33.33})
		for quota in (33.33, 33.34):
			altra = frappe.copy_doc(rata)
			altra.update({"parent": fattura.name, "parenttype": "Sales Invoice", "parentfield": "payment_schedule"})
			altra.update({"invoice_portion": quota, "payment_amount": quota})
			altra.insert(ignore_permissions=True)
		nota = make_sales_return(fattura.name)
		nota.items[0].rate = 10.01
		nota.insert(ignore_permissions=True)
		self.assertEqual([riga.payment_amount for riga in nota.payment_schedule], [3.34, 3.34, 3.33])

	def test_scadenze_senza_niente_di_pagato_si_ricalcolano(self):
		for caso, valori in {
			"arrotondata": {"grand_total": 99.6, "rounded_total": 100},
			"in valuta": {"currency": "USD", "base_grand_total": 90, "base_rounded_total": 0, "outstanding_amount": 90},
		}.items():
			with self.subTest(caso):
				fattura = self._fattura()
				fattura.db_set(valori)
				self._come("Accounts User")
				self.assertTrue(recalculate_payment_schedule(fattura.name)["success"])
				frappe.set_user("Administrator")

	def test_xml_non_dice_nulla_a_chi_non_ha_la_fattura(self):
		confermata, bozza, ddt = self._fattura(), self._fattura(conferma=False), self._ddt()
		self._come("Projects User")
		for metodo in (fatture.get_xml, fatture.validate_invoice):
			for nome in (confermata.name, bozza.name):
				self.assertRaises(frappe.PermissionError, metodo, nome, "Sales Invoice")
			self.assertRaises(frappe.PermissionError, metodo, "Administrator", "User")
		self._come("Stock User")  # writes this one, which is not an invoice
		self.assertRaises(frappe.PermissionError, fatture.get_xml, ddt.name, ddt.doctype)
		self._come("Accounts User")
		with self._senza("write"):
			self.assertRaises(
				frappe.PermissionError, fatture.validate_invoice, confermata.name, "Sales Invoice"
			)
		self.assertRaisesRegex(
			frappe.ValidationError, "confermata", fatture.get_xml, bozza.name, "Sales Invoice"
		)
		with mock.patch.object(fatture, "prepare_and_attach_invoice", side_effect=InterruptedError):
			self.assertRaises(InterruptedError, fatture.get_xml, confermata.name, "Sales Invoice")

	# Delivery Note

	def test_importi_del_ddt_solo_a_chi_lo_legge(self):
		ddt = self._ddt()
		self._come("Purchase User")
		self.assertRaises(frappe.PermissionError, calculate_billing_gap, ddt.name)
		self._come("Accounts User")
		self.assertEqual(calculate_billing_gap(ddt.name)["billing_gap"], 100)

	def test_forzare_la_fatturazione_vuole_il_diritto_di_conferma(self):
		ddt = self._ddt()
		self._come("Stock User")
		with self._senza("submit"):
			self.assertRaises(frappe.PermissionError, force_billing_complete, ddt.name, "prova")
			self.assertRaises(frappe.PermissionError, revert_billing_adjustment, ddt.name)
		self.assertRaisesRegex(frappe.ValidationError, "too large", force_billing_complete, ddt.name, "prova")

	def test_fatturazione_forzata_e_annullata_da_chi_conferma_i_ddt(self):
		ddt, registro = self._ddt(rate=0.5), "Delivery Note Billing Adjustment Log"
		self._come("Stock User")
		self.assertTrue(force_billing_complete(ddt.name, "prova"))
		self.assertEqual(frappe.db.get_value("Delivery Note", ddt.name, "per_billed"), 100)
		self.assertEqual(
			frappe.db.get_value(registro, {"delivery_note": ddt.name}, "adjusted_by"), frappe.session.user
		)
		self.assertTrue(revert_billing_adjustment(ddt.name))
		self.assertEqual(frappe.db.get_value("Delivery Note", ddt.name, "per_billed"), 0)
		self.assertFalse(frappe.db.exists(registro, {"delivery_note": ddt.name}))

	# Supplier invoices

	def test_associazioni_fornitore_articolo_solo_a_chi_scrive_gli_articoli(self):
		associazioni = [{"item_code": ITEM, "supplier_part_no": "T154-A"}]
		self._come("Accounts User")
		self.assertRaises(
			frappe.PermissionError, fatture_passive.save_item_supplier_mappings, associazioni, self.supplier
		)
		self._come("Item Manager", "Accounts User")
		fatture_passive.save_item_supplier_mappings(associazioni, self.supplier)
		self.assertTrue(frappe.db.exists("Item Supplier", {"parent": ITEM, "supplier_part_no": "T154-A"}))

	def test_import_della_fattura_ricorda_solo_per_chi_scrive_gli_articoli(self):
		def importa(codice, *articoli):
			frappe.clear_messages()
			return fatture_passive.process_supplier_invoice(
				{**FATTURA, "company": COMPANY},
				item_mappings={"1": {"item_code": ITEM}},
				remember_mappings=[
					{"item_code": articolo, "supplier_part_no": codice} for articolo in (ITEM, *articoli)
				],
			)

		def avvisi():
			return "non ricordate" in str(frappe.get_message_log())

		self._come("Accounts User")
		self.assertEqual(
			frappe.db.get_value("Purchase Invoice", importa("T154-B"), "supplier"), self.supplier
		)
		self.assertFalse(frappe.db.exists("Item Supplier", {"supplier_part_no": "T154-B"}))
		self.assertTrue(avvisi())
		self._come("Item Manager", "Accounts User")
		self.assertTrue(importa("T154-C"))
		self.assertTrue(frappe.db.exists("Item Supplier", {"parent": ITEM, "supplier_part_no": "T154-C"}))
		self.assertFalse(avvisi())
		altro = self._altro_articolo()
		self._solo("Item", ITEM)
		self.assertTrue(importa("T154-E", altro))
		self.assertEqual(
			frappe.get_all("Item Supplier", {"supplier_part_no": "T154-E"}, pluck="parent"), [ITEM]
		)
		self.assertTrue(avvisi())

	def test_import_senza_il_diritto_sui_fornitori_resta_un_errore_di_permesso(self):
		fattura = json.loads(json.dumps(FATTURA))
		cedente = fattura["fattura_elettronica_header"]["cedente_prestatore"]["dati_anagrafici"]
		cedente["id_fiscale_iva"]["id_codice"] = "00000000154"
		cedente["anagrafica"] = {"denominazione": "_Test Fornitore Nuovo"}
		self._come("Accounts User")
		self.assertRaises(
			frappe.PermissionError, fatture_passive.process_supplier_invoice, {**fattura, "company": COMPANY}
		)

	def test_import_rifiutato_prima_di_leggere(self):
		sdi = self._sdi()
		importa = fatture_passive.process_supplier_invoice
		self._come("Projects User")
		with mock.patch.object(fatture_passive, "get_or_create_supplier") as fornitore:
			self.assertRaises(frappe.PermissionError, importa, FATTURA)
			self._come("Accounts User")  # creates invoices, does not see the ones from SDI
			self.assertRaises(frappe.PermissionError, importa, FATTURA, sdi.name)
			fornitore.assert_not_called()

	def test_documenti_aperti_solo_a_chi_li_legge(self):
		ordine, ricevuta = self._ordine(), self._ricevuta()

		def aperti():
			risposta = fatture_passive.get_open_purchase_documents_summary(SUPPLIER_VAT)
			return [
				[riga.name for riga in risposta[chiave]]
				for chiave in ("purchase_orders", "purchase_receipts")
			]

		self._come("Accounts User")  # reads the supplier and its receipts, not its orders
		self.assertEqual(aperti(), [[], [ricevuta.name]])
		self._come("Purchase User")
		self.assertEqual(aperti(), [[ordine.name], [ricevuta.name]])

	def test_documenti_aperti_i_dieci_leggibili_anche_dopo_altri_dieci(self):
		vero = frappe.has_permission
		for crea, chiave, data in (
			(self._ordine, "purchase_orders", "transaction_date"),
			(self._ricevuta, "purchase_receipts", "posting_date"),
		):
			frappe.set_user("Administrator")
			primo = crea()
			primo.db_set(data, add_days(today(), -1))  # the last one of the list
			for _ in range(10):
				crea()
			self._come("Purchase User")

			def solo_il_primo(doctype, *args, doc=None, primo=primo, **kwargs):
				if doctype == primo.doctype and doc:
					return getattr(doc, "name", doc) == primo.name
				return vero(doctype, *args, doc=doc, **kwargs)

			with mock.patch.object(frappe, "has_permission", solo_il_primo):
				righe = fatture_passive.get_open_purchase_documents_summary(SUPPLIER_VAT)[chiave]
			self.assertEqual([riga.name for riga in righe], [primo.name])

	def test_fattura_da_ordine_o_ricevuta_solo_a_chi_legge_la_fattura_sdi(self):
		sdi, crea = self._sdi(), fatture_passive.create_purchase_invoice_from_document
		for doc in (self._ordine(), self._ricevuta()):
			self._come("Purchase User", "Accounts User")
			self.assertRaises(frappe.PermissionError, crea, doc.name, doc.doctype, "T154", sdi.name)
			self._come("Purchase User", "Accounts User", "System Manager")
			self.assertEqual(
				frappe.db.get_value(
					"Purchase Invoice", crea(doc.name, doc.doctype, "T154", sdi.name), "bill_no"
				),
				"T154",
			)
			frappe.set_user("Administrator")

	def test_articoli_solo_a_chi_li_legge(self):
		fatture_passive.save_item_supplier_mappings(
			[{"item_code": ITEM, "supplier_part_no": "T154-D"}], self.supplier
		)
		altro = self._altro_articolo()
		righe = json.dumps([{"numero_linea": 1, "descrizione": "T154-D"}])

		def trovati():
			cerca = fatture_passive.get_items_by_supplier(
				"Item", "_Test", "name", 0, 50, {"default_supplier": self.supplier}
			)
			return ITEM in [riga[0] for riga in cerca], 1 in fatture_passive.find_matching_items(
				self.supplier, righe
			)

		self._come("Projects User")
		self.assertRaises(
			frappe.PermissionError,
			fatture_passive.get_items_by_supplier,
			"Item",
			"",
			"name",
			0,
			20,
			{"default_supplier": self.supplier},
		)
		self.assertRaises(frappe.PermissionError, fatture_passive.find_matching_items, self.supplier, righe)
		self._come("Accounts User")
		self.assertEqual(trovati(), (True, True))
		self.assertEqual(fatture_passive.find_matching_items("_Test Fornitore senza articoli", righe), {})
		self._solo("Item", altro)
		self.assertEqual(trovati(), (False, False))

	def test_tipo_di_documento_solo_a_chi_lo_legge(self):
		self._come("Projects User")
		self.assertRaises(frappe.PermissionError, fatture_passive.check_document_type, "TD01")
		self._come("Accounts User")
		self.assertFalse(fatture_passive.check_document_type("TD01"))

	# VAT registers

	def test_registri_iva_solo_della_societa_dell_utente(self):
		vendita = self._fattura().name
		acquisto = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": COMPANY,
				"supplier": self.supplier,
				"currency": "EUR",
				"bill_no": "T154",
				"bill_date": today(),
				"items": [{"item_code": ITEM, "qty": 1, "rate": 70}],
			}
		).insert(ignore_permissions=True)
		acquisto.submit()
		altra = "_Test Permessi Altra"
		_anagrafica(
			"Company",
			altra,
			company_name=altra,
			abbr="_TPA",
			default_currency="EUR",
			country="Switzerland",
			custom_codice_sistema_interscambio="0000000",
		)

		def registrate():
			righe = json.dumps(
				[vendite.get_data(frappe._dict()), acquisti.get_data(frappe._dict())], default=str
			)
			return vendita in righe, acquisto.name in righe

		self._come("Accounts User")
		self.assertEqual(registrate(), (True, True))
		self._solo("Company", altra)
		self.assertEqual(registrate(), (False, False))
