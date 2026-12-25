"""Fase portal #164: the schema of the day, read without the network, and names of natural persons."""

import datetime
from unittest import mock

import frappe
from frappe.tests import UnitTestCase

from italian_invoice.validation import xml_validator
from italian_invoice.validation.xml_validator import XMLInvoiceValidator

INDIRIZZO = {
	"address_line1": "Via di Prova 1",
	"pincode": "80100",
	"city": "Napoli",
	"state_code": "NA",
	"country_code": "IT",
}


def fattura(tipo="TD01", regime="RF01-Ordinario", **cliente):
	azienda = {
		"doctype": "Company",
		"country_code": "IT",
		"tax_id": "00743110157",
		"fiscal_code": "00743110157",
		"fiscal_regime": regime,
		"name": "Azienda di Prova",
		"contact": {},
		"registration_data": {},
		"address": INDIRIZZO,
	}
	return {
		"transmission_format_code": "FPR12",
		"progressive_number": "PROVA1",
		"type_of_document": tipo,
		"currency": "EUR",
		"posting_date": "2026-12-25",
		"unamended_name": "PROVA-1",
		"causale": "Prova",
		"grand_total": 122,
		"conversion_rate": 1,
		"company_data": azienda,
		"cedente_prestatore": azienda,
		"cessionario_committente": {
			"type": "Company",
			"name": "Cliente di Prova",
			"tax_id": "00743110157",
			"recipient_code": "0000000",
			"address": INDIRIZZO,
			**cliente,
		},
		"e_invoice_items": [
			frappe._dict(idx=1, item_code="A", item_name="Prova", qty=1, stock_uom="nr", net_rate=100, tax_rate=22)
		],
		"tax_data": {"22": {"taxable_amount": 100, "tax_amount": 22}},
		"vat_collectability": "I",
		"payment_schedule": [
			{"mode_of_payment_code": "MP05-Bonifico", "due_date": "2027-01-24", "payment_amount": 122}
		],
	}


def xml(**valori):
	return frappe.render_template(
		"italian_invoice/templates/fatture/new-e-invoice.xml", {"doc": fattura(**valori)}, is_path=True
	)


class TestSchemaXml(UnitTestCase):
	def setUp(self):
		self.rete = []
		for nome in ("getaddrinfo", "socket.connect"):
			# xmlschema falls back in silence on its own copy: a failure is not enough, no call at all
			uscita = mock.patch(f"socket.{nome}", side_effect=OSError("rete vietata"))
			self.rete.append(uscita.start())
			self.addCleanup(uscita.stop)

	def _valida(self, giorno, testo):
		with mock.patch.object(xml_validator, "getdate", return_value=giorno):
			return XMLInvoiceValidator().validate(testo)

	def test_valida_senza_rete(self):
		valido, rapporto = XMLInvoiceValidator().validate(xml())
		self.assertTrue(valido, rapporto)
		self.assertFalse([uscita.call_args for uscita in self.rete if uscita.called])

	def test_schema_in_vigore_nel_giorno(self):
		prima, dal = datetime.date(2027, 1, 10), datetime.date(2027, 1, 11)
		for giorno in (prima, dal):
			self.assertTrue(self._valida(giorno, xml(tipo="TD29"))[0])  # new in 1.2.3
			self.assertFalse(self._valida(giorno, xml(tipo="TD99"))[0])
		self.assertFalse(self._valida(prima, xml(regime="RF21"))[0])  # new in 1.2.4
		self.assertTrue(self._valida(dal, xml(regime="RF21"))[0])

	def test_cognome_intero(self):
		persona = {"type": "Individual", "tax_id": None, "fiscal_code": "RSSMRA80A01H501U"}
		testo = xml(**persona, name="Maria De Luca")
		self.assertIn("<Nome>Maria</Nome>", testo)
		self.assertIn("<Cognome>De Luca</Cognome>", testo)
		testo = xml(**persona, name="Anna Maria De Luca", first_name="Anna Maria", last_name="De Luca")
		self.assertIn("<Nome>Anna Maria</Nome>", testo)
		self.assertIn("<Cognome>De Luca</Cognome>", testo)

	def test_un_campo_solo_non_si_mescola_col_nome_del_cliente(self):
		persona = {"type": "Individual", "tax_id": None, "fiscal_code": "RSSMRA80A01H501U", "name": "Mario Rossi"}
		for campi in (
			{"first_name": "Mario Rossi"},
			{"first_name": "Mario", "last_name": "  "},
			{"last_name": "Rossi"},
			{"first_name": " ", "last_name": " "},
		):
			with self.subTest(campi):
				testo = xml(**persona, **campi)
				self.assertIn("<Nome>Mario</Nome>", testo)
				self.assertIn("<Cognome>Rossi</Cognome>", testo)
