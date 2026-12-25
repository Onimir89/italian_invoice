import frappe
from frappe import _
from frappe.utils import flt


def get_original_invoice(doc):
	if doc.return_against:
		original_invoice = frappe.get_doc("Sales Invoice", doc.return_against)
		return original_invoice
	else:
		return None


# se il cliente è soggetto a lettera di intento restituisce true
def is_subject_to_letter_of_intent(doc):
	if doc.customer:
		customer = frappe.get_doc("Customer", doc.customer)
		if customer.custom_abilita_lettera_dintento:
			return True
	return False


def copy_payment_schedule(doc, rows):
	"""The instalments of the invoice on its credit note: same terms, none of what was paid, and the amounts of the
	note, which may be for a part of the invoice. ERPNext leaves a credit note without any."""
	left = flt(abs(doc.rounded_total or doc.grand_total), 2)
	total, portions = left, sum(row.invoice_portion or 0 for row in rows)
	for index, row in enumerate(rows, 1):
		share = flt(total * (row.invoice_portion or 0) / portions, 2) if portions else 0
		amount = left if index == len(rows) else min(share, left)
		left = flt(left - amount, 2)
		row.name = row.parent = None
		row.payment_amount = row.outstanding = amount
		row.base_payment_amount = row.base_outstanding = flt(amount * (doc.conversion_rate or 1), 2)
		row.paid_amount = row.base_paid_amount = row.discounted_amount = 0
		doc.append("payment_schedule", row)


def set_vat_collectability(doc, customer):
	"""Imposta l'esigibilità IVA lato server (fonte di verità).

	Per le Pubbliche Amministrazioni è SEMPRE scissione dei pagamenti (obbligo
	fiscale, allineato al blocco `<EsigibilitaIVA>S</EsigibilitaIVA>` dell'XML).
	Per gli altri clienti si applica il default impostato sul cliente solo se il
	campo è vuoto, senza sovrascrivere una scelta deliberata.
	"""
	if customer.is_public_administration:
		doc.vat_collectability = "S-Scissione dei Pagamenti"
	elif not doc.vat_collectability and customer.custom_vat_collectability:
		doc.vat_collectability = customer.custom_vat_collectability


def manage_split_payment(doc, customer):
	# Controlla se il cliente ha il flag dello split payment
	if not customer.is_public_administration:
		return

	# Identifica i conti di tassa e di offset tra le preferenze della company
	company = frappe.get_doc("Company", doc.company)
	vat_account = company.get("custom_account_iva_split_payment")
	offset_account = company.get("custom_account_iva_split_payment_offset")

	vat_tax_row = None
	for tax in doc.taxes:
		if tax.account_head == vat_account:
			vat_tax_row = tax
			break

	if not vat_tax_row:
		# Nessuna IVA in split payment trovata, non facciamo nulla
		return

	offset_amount = vat_tax_row.tax_amount
	if offset_amount == 0:
		# Se l'IVA è zero, non serve creare offset
		return

	# Controlliamo se esiste già una riga di offset
	offset_description = "Offset IVA per split payment"
	offset_row = None
	for tax in doc.taxes:
		if tax.account_head == offset_account and tax.description == offset_description:
			offset_row = tax
			break

	if not offset_row:
		# Non esiste ancora, quindi la creiamo
		doc.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": offset_account,
				"description": offset_description,
				"tax_amount": -offset_amount,
			},
		)
		doc.calculate_taxes_and_totals()
	else:
		# Esiste già una riga di offset, verifichiamo se l'importo corrisponde
		# Se l'importo è cambiato, lo aggiorniamo.
		if offset_row.tax_amount != -offset_amount:
			offset_row.tax_amount = -offset_amount
			doc.calculate_taxes_and_totals()


def execute(doc, method=None):
	# Fase #36: the series (APERT or SINV) is chosen at insert from is_opening; changing it later
	# would put a SINV number on an opening invoice or an APERT number on one sent to SDI.
	if not doc.is_new() and doc.has_value_changed("is_opening"):
		frappe.throw(_("Sales Invoice {0}: «fattura di apertura» non si cambia dopo il salvataggio: crea una fattura nuova.").format(doc.name))
	if doc.amended_from and doc.is_opening != frappe.db.get_value("Sales Invoice", doc.amended_from, "is_opening"):
		frappe.throw(_("Sales Invoice {0}: la rettifica deve restare {1} come l'originale.").format(doc.name, "di apertura" if doc.is_opening != "Yes" else "non di apertura"))

	if doc.is_return:
		original_invoice = get_original_invoice(doc)

		if original_invoice:
			copy_payment_schedule(doc, original_invoice.payment_schedule)
			doc.payment_terms_template = original_invoice.payment_terms_template

	if is_subject_to_letter_of_intent(doc):
		# setto il campo custom_bollo_virtuale a 1
		doc.custom_bollo_virtuale = 1

		# per ogni item della fattura setta il campo custom_motivo_esenzione_iva con il valore "N3.5 se tax_rate è 0"
		for item in doc.items:
			if item.tax_rate == 0:
				item.custom_motivo_esenzione_iva = "N3.5"

		# se il cliente è soggetto a lettera di intento per ogni riga di tassa setta il campo custom_motivo_esenzione_iva con il valore "N3.5" se tax_rate è 0
		for tax in doc.taxes:
			if tax.rate == 0:
				tax.custom_motivo_esenzione_iva = "N3.5"

		# genera in alert che dice che il cliente è soggetto a lettera di intento e quindi il motivo esenzione iva è stato settato a N3.5
		frappe.msgprint(
			"Il cliente è soggetto a lettera di intento. Il motivo esenzione IVA è stato settato a N3.5 e il bollo virtuale è stato settato a 1"
		)

	# Una sola lettura del Customer per esigibilità IVA e split payment (DRY).
	customer = frappe.get_value(
		"Customer",
		doc.customer,
		["is_public_administration", "custom_vat_collectability"],
		as_dict=True,
	)
	set_vat_collectability(doc, customer)
	manage_split_payment(doc, customer)
