from datetime import date

import pandas as pd
import streamlit as st

from core.database import (
    create_purchase,
    get_purchase,
    list_purchases,
    list_suppliers,
    record_supplier_payment,
    read_archive_file,
    save_archive_file,
    update_purchase,
    update_supplier_cheque_status,
)
from core.formatting import money


PAYMENT_METHODS = ["Espèces", "Chèque", "Virement", "Carte", "Autre"]


def purchase_fields(prefix: str, purchase: dict | None = None):
    purchase = purchase or {}
    suppliers = list_suppliers()
    supplier_map = {int(row["id"]): str(row["name"]) for row in suppliers}
    if not supplier_map:
        st.warning("Ajoutez d'abord un fournisseur.")
        st.stop()
    current_supplier = int(purchase.get("supplier_id") or next(iter(supplier_map)))
    supplier_id = st.selectbox(
        "Fournisseur", list(supplier_map), format_func=lambda value: supplier_map[value],
        index=list(supplier_map).index(current_supplier), key=f"{prefix}_supplier",
    )
    purchase_date = st.date_input(
        "Date d'achat", value=date.fromisoformat(str(purchase.get("purchase_date") or date.today())[:10]),
        key=f"{prefix}_date",
    )
    reference = st.text_input("N° / référence de facture", value=str(purchase.get("invoice_reference") or ""), key=f"{prefix}_reference")
    description = st.text_area("Description", value=str(purchase.get("description") or ""), key=f"{prefix}_description")
    c1, c2, c3 = st.columns(3)
    subtotal = c1.number_input("Montant HT", min_value=0.0, value=float(purchase.get("subtotal") or 0), key=f"{prefix}_subtotal")
    tax = c2.number_input("TVA", min_value=0.0, value=float(purchase.get("tax_total") or 0), key=f"{prefix}_tax")
    total = c3.number_input("Montant TTC", min_value=0.0, value=float(purchase.get("total") or 0), key=f"{prefix}_total")
    method = st.selectbox("Mode de paiement prévu", PAYMENT_METHODS, key=f"{prefix}_method")
    has_due = st.checkbox("Une échéance est définie", value=bool(purchase.get("due_date")), key=f"{prefix}_has_due")
    due_date = st.date_input(
        "Échéance", value=date.fromisoformat(str(purchase.get("due_date") or date.today())[:10]),
        disabled=not has_due, key=f"{prefix}_due",
    )
    return {
        "supplier_id": supplier_id, "purchase_date": purchase_date,
        "invoice_reference": reference, "description": description,
        "subtotal": subtotal, "tax_total": tax, "total": total,
        "payment_method": method, "due_date": due_date if has_due else None,
    }


st.caption("Enregistrez les achats, les échéances et les règlements fournisseurs.")
mode = st.segmented_control("Action", ["Nouvel achat", "Consulter et payer"], default="Nouvel achat", required=True)

if mode == "Nouvel achat":
    values = purchase_fields("new_purchase")
    uploaded = st.file_uploader("Facture fournisseur (facultatif)", type=["pdf", "jpg", "jpeg", "png"])
    if st.button("Enregistrer l'achat", type="primary", icon=":material/save:"):
        try:
            purchase_id = create_purchase(values)
            if uploaded:
                save_archive_file(
                    uploaded.getvalue(), uploaded.name, "Facture fournisseur",
                    purchase_id=purchase_id, mime_type=uploaded.type,
                )
            st.success("Achat enregistré.")
        except ValueError as error:
            st.error(str(error))
else:
    purchases = list_purchases()
    if not purchases:
        st.info("Aucun achat enregistré.")
        st.stop()
    frame = pd.DataFrame(purchases)[
        ["purchase_date", "supplier_name", "invoice_reference", "total", "paid_amount", "balance", "status"]
    ]
    frame.columns = ["Date", "Fournisseur", "Référence", "TTC", "Réglé", "Reste", "Statut"]
    st.dataframe(frame, hide_index=True)
    purchase_id = st.selectbox(
        "Afficher l'achat", [int(row["id"]) for row in purchases],
        format_func=lambda value: next(
            f"{row['supplier_name']} · {row['invoice_reference'] or row['description']}"
            for row in purchases if int(row["id"]) == value
        ),
    )
    purchase = get_purchase(int(purchase_id))
    c1, c2, c3 = st.columns(3)
    c1.metric("Total TTC", money(purchase["total"], "MAD"))
    c2.metric("Réglé effectif", money(purchase["paid_amount"], "MAD"))
    c3.metric("Reste", money(purchase["balance"], "MAD"), purchase["status"])

    with st.expander("Modifier l'achat"):
        values = purchase_fields(f"edit_purchase_{purchase_id}", purchase)
        if st.button("Enregistrer les modifications", type="primary", key=f"save_purchase_{purchase_id}"):
            try:
                update_purchase(int(purchase_id), values)
                st.rerun()
            except ValueError as error:
                st.error(str(error))

    with st.expander("Ajouter un paiement", expanded=not bool(purchase["payments"])):
        payment_date = st.date_input("Date du paiement", value=date.today(), key=f"pay_date_{purchase_id}")
        amount = st.number_input("Montant", min_value=0.01, max_value=max(0.01, float(purchase["total"]) - float(purchase["committed_amount"])), key=f"pay_amount_{purchase_id}")
        method = st.selectbox("Mode", PAYMENT_METHODS, key=f"pay_method_{purchase_id}")
        cheque_status = st.selectbox("Étape du chèque", ["Émis", "Déposé", "Débité"], disabled=method != "Chèque", key=f"cheque_status_{purchase_id}")
        reference = st.text_input("Référence", key=f"pay_ref_{purchase_id}")
        notes = st.text_area("Notes", key=f"pay_notes_{purchase_id}")
        proof = st.file_uploader("Justificatif", type=["pdf", "jpg", "jpeg", "png"], key=f"pay_file_{purchase_id}")
        if st.button("Enregistrer le paiement", type="primary", key=f"record_payment_{purchase_id}"):
            try:
                payment_id = record_supplier_payment(
                    int(purchase_id), payment_date, amount, method, reference, notes,
                    cheque_status if method == "Chèque" else None,
                )
                if proof:
                    save_archive_file(
                        proof.getvalue(), proof.name, "Justificatif de paiement",
                        supplier_payment_id=payment_id, mime_type=proof.type,
                    )
                st.rerun()
            except ValueError as error:
                st.error(str(error))

    if purchase["payments"]:
        st.subheader("Paiements")
        for payment in purchase["payments"]:
            with st.container(border=True):
                st.write(f"{payment['payment_date']} · {payment['method']} · {money(payment['amount'], 'MAD')}")
                if payment["method"] == "Chèque":
                    status = st.selectbox(
                        "Étape", ["Émis", "Déposé", "Débité"],
                        index=["Émis", "Déposé", "Débité"].index(payment.get("cheque_status") or "Émis"),
                        key=f"payment_status_{payment['id']}",
                    )
                    if st.button("Mettre à jour", key=f"update_payment_{payment['id']}"):
                        update_supplier_cheque_status(int(payment["id"]), status)
                        st.rerun()

    if purchase["files"]:
        with st.expander(f"Justificatifs associés ({len(purchase['files'])})"):
            for archived in purchase["files"]:
                metadata, content = read_archive_file(int(archived["id"]))
                st.write(f"{metadata['document_type']} · {metadata['original_name']}")
                st.download_button(
                    "Télécharger",
                    data=content,
                    file_name=str(metadata["original_name"]),
                    mime=str(metadata["mime_type"]),
                    key=f"purchase_download_{metadata['id']}",
                )

    with st.expander("Ajouter un justificatif"):
        document_type = st.selectbox("Type", ["Facture fournisseur", "Chèque scanné", "Justificatif de paiement", "Autre"])
        attachment = st.file_uploader("Fichier", type=["pdf", "jpg", "jpeg", "png"], key=f"purchase_file_{purchase_id}")
        if st.button("Importer", key=f"upload_purchase_{purchase_id}", disabled=attachment is None):
            save_archive_file(
                attachment.getvalue(), attachment.name, document_type,
                purchase_id=int(purchase_id), mime_type=attachment.type,
            )
            st.rerun()
