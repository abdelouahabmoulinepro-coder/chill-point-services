import pandas as pd
import streamlit as st

from core.database import (
    SupplierInUseError,
    add_supplier,
    delete_supplier,
    list_purchases,
    list_suppliers,
    update_supplier,
)
from core.formatting import money


st.caption("Gérez vos fournisseurs et consultez leur historique d'achats et de paiements.")

with st.expander("Ajouter un fournisseur", expanded=not bool(list_suppliers(active_only=False))):
    with st.form("supplier_create"):
        name = st.text_input("Nom ou raison sociale")
        phone = st.text_input("Téléphone")
        email = st.text_input("E-mail")
        address = st.text_area("Adresse")
        ice = st.text_input("ICE (facultatif)")
        if_number = st.text_input("IF (facultatif)")
        submitted = st.form_submit_button("Enregistrer", type="primary", icon=":material/save:")
    if submitted:
        try:
            add_supplier(
                {"name": name, "phone": phone, "email": email, "address": address,
                 "ice": ice, "if_number": if_number}
            )
            st.success("Fournisseur enregistré.")
            st.rerun()
        except ValueError as error:
            st.error(str(error))

search = st.text_input("Rechercher", placeholder="Nom, téléphone ou e-mail", icon=":material/search:")
suppliers = list_suppliers(search, active_only=False)
if not suppliers:
    st.info("Aucun fournisseur trouvé.")

for supplier in suppliers:
    supplier_id = int(supplier["id"])
    with st.container(border=True):
        st.subheader(str(supplier["name"]))
        details = [str(value) for value in (supplier.get("phone"), supplier.get("email"), supplier.get("ice")) if value]
        if details:
            st.caption(" · ".join(details))
        purchases = list_purchases(supplier_id)
        paid = sum(float(row["paid_amount"]) for row in purchases)
        debt = sum(float(row["balance"]) for row in purchases)
        c1, c2, c3 = st.columns(3)
        c1.metric("Achats", len(purchases))
        c2.metric("Réglé", money(paid, "MAD"))
        c3.metric("Dette", money(debt, "MAD"))

        with st.expander("Modifier"):
            with st.form(f"supplier_edit_{supplier_id}"):
                edited_name = st.text_input("Nom", value=str(supplier["name"]))
                edited_phone = st.text_input("Téléphone", value=str(supplier.get("phone") or ""))
                edited_email = st.text_input("E-mail", value=str(supplier.get("email") or ""))
                edited_address = st.text_area("Adresse", value=str(supplier.get("address") or ""))
                edited_ice = st.text_input("ICE", value=str(supplier.get("ice") or ""))
                edited_if = st.text_input("IF", value=str(supplier.get("if_number") or ""))
                active = st.checkbox("Actif", value=bool(supplier.get("active", True)))
                save = st.form_submit_button("Enregistrer", type="primary")
            if save:
                try:
                    update_supplier(
                        supplier_id,
                        {"name": edited_name, "phone": edited_phone, "email": edited_email,
                         "address": edited_address, "ice": edited_ice, "if_number": edited_if,
                         "active": active},
                    )
                    st.rerun()
                except ValueError as error:
                    st.error(str(error))

        if purchases:
            with st.expander("Historique"):
                frame = pd.DataFrame(purchases)[
                    ["purchase_date", "invoice_reference", "description", "total", "paid_amount", "balance", "status"]
                ]
                frame.columns = ["Date", "Référence", "Description", "TTC", "Réglé", "Reste", "Statut"]
                st.dataframe(frame, hide_index=True)

        if st.button(
            "Supprimer", key=f"delete_supplier_{supplier_id}", icon=":material/delete:",
            disabled=bool(purchases),
        ):
            try:
                delete_supplier(supplier_id)
                st.rerun()
            except (SupplierInUseError, ValueError) as error:
                st.error(str(error))
