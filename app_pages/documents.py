from datetime import date, timedelta

import pandas as pd
import streamlit as st

from core.database import (
    DatabaseIntegrityError,
    InvoiceArchiveError,
    archive_invoice,
    calculate_lines,
    convert_document,
    create_document,
    find_conversion,
    get_document,
    get_document_revision_pdf,
    get_settings,
    list_customers,
    list_documents,
    list_document_revisions,
    list_items,
    update_document,
    update_document_status,
)
from core.formatting import DOCUMENT_LABELS, STATUS_OPTIONS, document_label, french_date, money
from core.pdf_export import build_document_pdf


def blank_lines(default_vat: float = 20.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "item_id": pd.Series([None], dtype="object"),
            "description": pd.Series([""], dtype="string"),
            "line_type": pd.Series(["CLASSIC"], dtype="string"),
            "quantity": pd.Series([1.0], dtype="float"),
            "unit": pd.Series(["unité"], dtype="string"),
            "unit_price": pd.Series([0.0], dtype="float"),
            "discount_rate": pd.Series([0.0], dtype="float"),
            "vat_rate": pd.Series([float(default_vat)], dtype="float"),
        }
    )


def invoice_lines(lines: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "id": line.get("id"),
                "item_id": line.get("item_id"),
                "description": line.get("description", ""),
                "line_type": line.get("line_type") or "CLASSIC",
                "quantity": float(line.get("quantity") or 0),
                "unit": line.get("unit") or "unité",
                "unit_price": float(line.get("input_amount", line.get("unit_price")) or 0),
                "discount_rate": float(line.get("discount_rate") or 0),
                "vat_rate": float(line.get("vat_rate") or 0),
            }
            for line in lines
        ]
    )


def as_date(value, fallback: date) -> date:
    if isinstance(value, date):
        return value
    if value:
        return date.fromisoformat(str(value)[:10])
    return fallback


def clear_invoice_edit_state(document_id: int) -> None:
    for prefix in [
        "invoice_edit_customer",
        "invoice_edit_issue_date",
        "invoice_edit_due_date",
        "invoice_edit_currency",
        "invoice_edit_price_mode",
        "invoice_edit_notes",
        "invoice_edit_terms",
        "invoice_edit_reason",
        "invoice_edit_lines_editor",
    ]:
        st.session_state.pop(f"{prefix}_{document_id}", None)


CURRENCIES = ["EUR", "XOF", "XAF", "USD", "GBP", "MAD", "DZD", "TND", "CDF"]
LINE_TYPES = {
    "CLASSIC": "Prestation classique",
    "FLAT": "Prestation forfaitaire",
    "DESCRIPTION": "Ligne descriptive",
}


settings = get_settings()
st.caption("Créez, consultez, exportez et convertissez vos documents commerciaux.")
mode = st.segmented_control("Action", ["Créer un document", "Consulter les documents"], default="Créer un document", required=True)

if mode == "Créer un document":
    customers = list_customers()
    if not customers:
        st.warning("Ajoutez au moins un client avant de créer un document.", icon=":material/person_add:")
        st.stop()

    st.session_state.setdefault("draft_lines", blank_lines(float(settings["default_vat"])))
    header_left, header_right = st.columns(2, gap="large")
    with header_left:
        doc_type = st.segmented_control("Type de document", list(DOCUMENT_LABELS), default="DEVIS", format_func=lambda value: DOCUMENT_LABELS[value], required=True)
        customer_map = {customer["id"]: f"{customer['name']} · {customer['code']}" for customer in customers}
        customer_id = st.selectbox("Client", customer_map, format_func=lambda value: customer_map[value])
        status = st.selectbox("Statut initial", STATUS_OPTIONS[doc_type])
    with header_right:
        issue_date = st.date_input("Date d'émission", value=date.today())
        default_due = date.today() + timedelta(days=30 if doc_type == "FACTURE" else 15)
        due_date = st.date_input("Échéance ou validité", value=default_due, disabled=doc_type == "BL")
        currency = st.selectbox("Devise", ["EUR", "XOF", "XAF", "USD", "GBP", "MAD", "DZD", "TND", "CDF"], index=["EUR", "XOF", "XAF", "USD", "GBP", "MAD", "DZD", "TND", "CDF"].index(settings["currency"]) if settings["currency"] in ["EUR", "XOF", "XAF", "USD", "GBP", "MAD", "DZD", "TND", "CDF"] else 0)
        price_input_mode = st.segmented_control(
            "Saisie des prix", ["HT", "TTC"], default="HT", required=True
        )

    st.subheader("Lignes du document")
    edited_lines = st.data_editor(
        st.session_state.draft_lines,
        key="document_lines_editor",
        num_rows="dynamic",
        hide_index=True,
        column_order=["line_type", "description", "quantity", "unit", "unit_price", "discount_rate", "vat_rate"],
        column_config={
            "item_id": None,
            "line_type": st.column_config.SelectboxColumn(
                "Type", options=list(LINE_TYPES), format_func=lambda value: LINE_TYPES[value]
            ),
            "description": st.column_config.TextColumn("Description", required=True, width="large"),
            "quantity": st.column_config.NumberColumn("Quantité", min_value=0.0, step=1.0, format="%.2f"),
            "unit": st.column_config.SelectboxColumn("Unité", options=["", "unité", "heure", "jour", "forfait", "kg", "m", "m²", "lot"]),
            "unit_price": st.column_config.NumberColumn(f"Prix / montant {price_input_mode} ({currency})", min_value=0.0, step=1.0, format="%.2f"),
            "discount_rate": st.column_config.NumberColumn("Remise %", min_value=0.0, max_value=100.0, format="%.1f"),
            "vat_rate": st.column_config.NumberColumn("TVA %", min_value=0.0, max_value=100.0, format="%.1f"),
        },
    )

    items = list_items()
    if items:
        item_map = {item["id"]: f"{item['sku']} · {item['name']}" for item in items}
        with st.container(horizontal=True, vertical_alignment="bottom"):
            selected_item = st.selectbox("Ajouter depuis le catalogue", item_map, format_func=lambda value: item_map[value], key="catalog_item")
            if st.button("Ajouter", icon=":material/add:"):
                item = next(entry for entry in items if entry["id"] == selected_item)
                description = item["name"]
                if item.get("description"):
                    description += "\n" + item["description"]
                new_row = pd.DataFrame([{"item_id": item["id"], "line_type": "CLASSIC", "description": description, "quantity": 1.0, "unit": item["unit"], "unit_price": float(item["unit_price"]), "discount_rate": 0.0, "vat_rate": float(item["vat_rate"])}])
                current = edited_lines[edited_lines["description"].astype(str).str.strip() != ""]
                st.session_state.draft_lines = pd.concat([current, new_row], ignore_index=True)
                st.session_state.pop("document_lines_editor", None)
                st.rerun()

    _, subtotal, tax_total, total = calculate_lines(
        edited_lines.to_dict("records"), price_input_mode
    )
    with st.container(horizontal=True, horizontal_alignment="right"):
        st.metric("Sous-total HT", money(subtotal, currency), border=True)
        st.metric("TVA", money(tax_total, currency), border=True)
        st.metric("Total TTC", money(total, currency), border=True)

    notes = st.text_area("Notes", placeholder="Informations utiles pour le client")
    terms = st.text_area("Conditions", placeholder="Délai de paiement, validité de l'offre, conditions de livraison…")
    if st.button("Créer le document", type="primary", icon=":material/save:"):
        try:
            _, number = create_document(
                doc_type=doc_type,
                customer_id=int(customer_id),
                issue_date=issue_date,
                due_date=None if doc_type == "BL" else due_date,
                status=status,
                currency=currency,
                lines=edited_lines.to_dict("records"),
                notes=notes,
                terms=terms,
                price_input_mode=price_input_mode,
            )
            st.session_state.draft_lines = blank_lines(float(settings["default_vat"]))
            st.session_state.pop("document_lines_editor", None)
            st.success(f"Le document {number} a été créé.", icon=":material/check_circle:")
        except ValueError as error:
            st.error(str(error))

else:
    notice = st.session_state.pop("invoice_notice", "")
    if notice:
        st.success(notice, icon=":material/check_circle:")
    with st.container(horizontal=True, vertical_alignment="bottom"):
        search = st.text_input("Rechercher", placeholder="Numéro ou client", icon=":material/search:")
        type_filter = st.selectbox("Type", [None, *DOCUMENT_LABELS], format_func=lambda value: "Tous les types" if value is None else DOCUMENT_LABELS[value])
        statuses = sorted({status for options in STATUS_OPTIONS.values() for status in options})
        status_filter = st.selectbox("Statut", [None, *statuses], format_func=lambda value: value or "Tous les statuts")
        show_archived = st.checkbox("Afficher les factures retirées", value=False)
    documents = list_documents(
        search,
        type_filter,
        status_filter,
        include_archived=show_archived or status_filter == "Annulée",
    )
    if not documents:
        st.info("Aucun document ne correspond à ces critères.", icon=":material/search_off:")
        st.stop()

    frame = pd.DataFrame(documents)[["number", "doc_type", "customer_name", "issue_date", "status", "total", "paid_amount", "balance"]]
    frame[["total", "paid_amount", "balance"]] = frame[["total", "paid_amount", "balance"]].astype(float)
    frame["doc_type"] = frame["doc_type"].map(DOCUMENT_LABELS)
    frame["issue_date"] = frame["issue_date"].map(french_date)
    frame.columns = ["Numéro", "Type", "Client", "Date", "Statut", "Total", "Payé", "Solde"]
    st.dataframe(
        frame,
        hide_index=True,
        column_config={
            "Total": st.column_config.NumberColumn(format="%.2f"),
            "Payé": st.column_config.NumberColumn(format="%.2f"),
            "Solde": st.column_config.NumberColumn(format="%.2f"),
        },
    )

    selected_id = st.selectbox("Afficher le document", [doc["id"] for doc in documents], format_func=lambda value: next(doc["number"] + " · " + doc["customer_name"] for doc in documents if doc["id"] == value))
    document = get_document(int(selected_id))
    with st.container(border=True):
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.subheader(f"{document_label(document['doc_type'])} {document['number']}")
            st.badge(document["status"], icon=":material/info:", color="blue")
        st.caption(f"Client : {document['customer_name']} · Émis le {french_date(document['issue_date'])} · Devise : {document['currency']}")
        line_frame = pd.DataFrame(document["lines"])[["line_type", "description", "quantity", "unit", "input_amount", "discount_rate", "vat_rate", "line_total"]]
        descriptive = line_frame["line_type"] == "DESCRIPTION"
        non_classic = line_frame["line_type"] != "CLASSIC"
        line_frame.loc[non_classic, ["quantity", "unit"]] = None
        line_frame.loc[descriptive, ["input_amount", "discount_rate", "vat_rate", "line_total"]] = None
        line_frame["line_type"] = line_frame["line_type"].map(LINE_TYPES)
        line_frame.columns = ["Type", "Description", "Quantité", "Unité", f"Montant saisi {document.get('price_input_mode', 'HT')}", "Remise %", "TVA %", "Total TTC"]
        st.dataframe(line_frame, hide_index=True)
        if document["doc_type"] != "BL" or settings.get("show_prices_on_delivery_note"):
            with st.container(horizontal=True, horizontal_alignment="right"):
                st.metric("Total TTC", money(document["total"], document["currency"]), border=True)
                if document["doc_type"] == "FACTURE":
                    st.metric("Solde", money(document["balance"], document["currency"]), border=True)

        pdf_bytes = build_document_pdf(document, settings)
        status_index = STATUS_OPTIONS[document["doc_type"]].index(document["status"])
        new_status = st.selectbox("Mettre à jour le statut", STATUS_OPTIONS[document["doc_type"]], index=status_index, key=f"status_{document['id']}")
        with st.container(horizontal=True):
            if st.button("Enregistrer le statut", icon=":material/save:"):
                try:
                    update_document_status(document["id"], new_status)
                    st.toast("Statut mis à jour", icon=":material/check_circle:")
                    st.rerun()
                except ValueError as error:
                    st.error(str(error), icon=":material/block:")
            st.download_button("Télécharger le PDF", data=pdf_bytes, file_name=f"{document['number']}.pdf", mime="application/pdf", icon=":material/download:")

            target = {"DEVIS": "FACTURE", "PROFORMA": "FACTURE", "FACTURE": "BL"}.get(document["doc_type"])
            if target:
                existing = find_conversion(document["id"], target)
                label = f"Déjà converti : {existing['number']}" if existing else f"Convertir en {document_label(target).lower()}"
                if st.button(label, icon=":material/swap_horiz:", disabled=existing is not None):
                    _, number = convert_document(document["id"], target)
                    st.success(f"Le document {number} a été créé.")
                    st.rerun()

        if document["doc_type"] in DOCUMENT_LABELS:
            invoice_id = int(document["id"])
            edit_column, delete_column = st.columns(2)
            if edit_column.button(
                "Modifier",
                key=f"edit_invoice_{invoice_id}",
                icon=":material/edit:",
                use_container_width=True,
            ):
                clear_invoice_edit_state(invoice_id)
                st.session_state.editing_invoice_id = invoice_id
                st.session_state.pop("deleting_invoice_id", None)
                st.rerun()
            if delete_column.button(
                "Supprimer",
                key=f"delete_invoice_{invoice_id}",
                icon=":material/delete:",
                use_container_width=True,
                disabled=document["doc_type"] != "FACTURE",
            ):
                st.session_state.deleting_invoice_id = invoice_id
                st.session_state.pop("editing_invoice_id", None)
                st.rerun()

            revisions = list_document_revisions(invoice_id)
            if revisions:
                with st.expander(f"Historique des modifications ({len(revisions)})"):
                    for revision in revisions:
                        revision_no = int(revision["revision_no"])
                        st.write(
                            f"Version {revision_no} · {revision['changed_at']} · "
                            f"{revision['change_reason']}"
                        )
                        st.download_button(
                            f"Télécharger le PDF de la version {revision_no}",
                            data=get_document_revision_pdf(int(revision["id"]), invoice_id),
                            file_name=f"{document['number']}-version-{revision_no}.pdf",
                            mime="application/pdf",
                            key=f"download_invoice_revision_{revision['id']}",
                            icon=":material/history:",
                        )

            if st.session_state.get("deleting_invoice_id") == invoice_id:
                st.warning(
                    "Confirmez le retrait de cette facture de la liste active. Son numéro, "
                    "ses lignes et ses traces seront conservés avec le statut Annulée.",
                    icon=":material/warning:",
                )
                confirm_column, cancel_column = st.columns(2)
                confirm_archive = confirm_column.button(
                    "Confirmer la suppression",
                    key=f"confirm_archive_invoice_{invoice_id}",
                    type="primary",
                    use_container_width=True,
                )
                cancel_archive = cancel_column.button(
                    "Annuler",
                    key=f"cancel_archive_invoice_{invoice_id}",
                    use_container_width=True,
                )
                if cancel_archive:
                    st.session_state.pop("deleting_invoice_id", None)
                    st.rerun()
                if confirm_archive:
                    try:
                        archive_invoice(invoice_id)
                        st.session_state.pop("deleting_invoice_id", None)
                        st.session_state.invoice_notice = (
                            f"La facture {document['number']} a été retirée de la liste active."
                        )
                        st.rerun()
                    except (InvoiceArchiveError, ValueError) as error:
                        st.error(str(error), icon=":material/block:")

            if st.session_state.get("editing_invoice_id") == invoice_id:
                st.divider()
                st.subheader(f"Modifier {document_label(document['doc_type']).lower()} {document['number']}")
                customers = list_customers(active_only=False)
                customer_map = {
                    int(customer["id"]): f"{customer['name']} · {customer['code']}"
                    for customer in customers
                }
                customer_ids = list(customer_map)
                current_customer = int(document["customer_id"])
                edited_customer = st.selectbox(
                    "Client",
                    customer_ids,
                    index=customer_ids.index(current_customer),
                    format_func=lambda value: customer_map[value],
                    key=f"invoice_edit_customer_{invoice_id}",
                )
                date_column, due_column = st.columns(2)
                edited_issue_date = date_column.date_input(
                    "Date d'émission",
                    value=as_date(document["issue_date"], date.today()),
                    key=f"invoice_edit_issue_date_{invoice_id}",
                )
                edited_due_date = due_column.date_input(
                    "Échéance",
                    value=as_date(
                        document.get("due_date"),
                        as_date(document["issue_date"], date.today()) + timedelta(days=30),
                    ),
                    key=f"invoice_edit_due_date_{invoice_id}",
                )
                edited_currency = st.selectbox(
                    "Devise",
                    CURRENCIES,
                    index=CURRENCIES.index(document["currency"])
                    if document["currency"] in CURRENCIES
                    else 0,
                    key=f"invoice_edit_currency_{invoice_id}",
                )
                edited_price_mode = st.segmented_control(
                    "Saisie des prix",
                    ["HT", "TTC"],
                    default=str(document.get("price_input_mode") or "HT"),
                    required=True,
                    key=f"invoice_edit_price_mode_{invoice_id}",
                )
                st.markdown("#### Prestations et produits")
                edited_invoice_lines = st.data_editor(
                    invoice_lines(document["lines"]),
                    key=f"invoice_edit_lines_editor_{invoice_id}",
                    num_rows="dynamic",
                    hide_index=True,
                    column_order=[
                        "line_type",
                        "description",
                        "quantity",
                        "unit",
                        "unit_price",
                        "discount_rate",
                        "vat_rate",
                    ],
                    column_config={
                        "id": None,
                        "item_id": None,
                        "line_type": st.column_config.SelectboxColumn(
                            "Type", options=list(LINE_TYPES), format_func=lambda value: LINE_TYPES[value]
                        ),
                        "description": st.column_config.TextColumn(
                            "Description", required=True, width="large"
                        ),
                        "quantity": st.column_config.NumberColumn(
                            "Quantité", min_value=0.0, step=1.0, format="%.2f"
                        ),
                        "unit": st.column_config.SelectboxColumn(
                            "Unité",
                            options=["", "unité", "heure", "jour", "forfait", "kg", "m", "m²", "lot"],
                        ),
                        "unit_price": st.column_config.NumberColumn(
                            f"Prix / montant {edited_price_mode} ({edited_currency})", min_value=0.0, step=1.0, format="%.2f"
                        ),
                        "discount_rate": st.column_config.NumberColumn(
                            "Remise %", min_value=0.0, max_value=100.0, format="%.1f"
                        ),
                        "vat_rate": st.column_config.NumberColumn(
                            "TVA %", min_value=0.0, max_value=100.0, format="%.1f"
                        ),
                    },
                )
                _, edited_subtotal, edited_tax, edited_total = calculate_lines(
                    edited_invoice_lines.to_dict("records"), edited_price_mode
                )
                total_columns = st.columns(3)
                total_columns[0].metric(
                    "Total HT", money(edited_subtotal, edited_currency), border=True
                )
                total_columns[1].metric(
                    "TVA", money(edited_tax, edited_currency), border=True
                )
                total_columns[2].metric(
                    "Total TTC", money(edited_total, edited_currency), border=True
                )
                edited_notes = st.text_area(
                    "Notes",
                    value=str(document.get("notes") or ""),
                    key=f"invoice_edit_notes_{invoice_id}",
                )
                edited_terms = st.text_area(
                    "Conditions",
                    value=str(document.get("terms") or ""),
                    key=f"invoice_edit_terms_{invoice_id}",
                )
                edited_reason = st.text_input(
                    "Motif de la modification",
                    placeholder="Ex. Correction de quantité demandée par le client",
                    key=f"invoice_edit_reason_{invoice_id}",
                )
                save_column, cancel_column = st.columns(2)
                save_invoice = save_column.button(
                    "Enregistrer les modifications",
                    key=f"save_invoice_{invoice_id}",
                    type="primary",
                    icon=":material/save:",
                    use_container_width=True,
                )
                cancel_edit = cancel_column.button(
                    "Annuler",
                    key=f"cancel_edit_invoice_{invoice_id}",
                    use_container_width=True,
                )
                if cancel_edit:
                    clear_invoice_edit_state(invoice_id)
                    st.session_state.pop("editing_invoice_id", None)
                    st.rerun()
                if save_invoice:
                    try:
                        update_document(
                            invoice_id,
                            customer_id=int(edited_customer),
                            issue_date=edited_issue_date,
                            due_date=edited_due_date,
                            currency=edited_currency,
                            lines=edited_invoice_lines.to_dict("records"),
                            notes=edited_notes,
                            terms=edited_terms,
                            change_reason=edited_reason,
                            price_input_mode=edited_price_mode,
                        )
                        clear_invoice_edit_state(invoice_id)
                        st.session_state.pop("editing_invoice_id", None)
                        st.session_state.invoice_notice = (
                            f"Le document {document['number']} a été modifié avec succès."
                        )
                        st.rerun()
                    except (DatabaseIntegrityError, ValueError) as error:
                        st.error(str(error), icon=":material/block:")
