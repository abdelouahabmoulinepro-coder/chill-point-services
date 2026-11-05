import streamlit as st

from core.database import (
    CustomerInUseError,
    DuplicateValueError,
    add_customer,
    delete_customer,
    list_customers,
    update_customer,
)


st.caption("Centralisez les coordonnées de vos clients professionnels et particuliers.")

left, right = st.columns([1, 1.7], gap="large")

with left:
    with st.form("new_customer"):
        st.subheader("Nouveau client")
        name = st.text_input("Nom ou raison sociale", placeholder="Ex. Société Horizon")
        kind = st.segmented_control("Type", ["Entreprise", "Particulier"], default="Entreprise", required=True)
        contact_name = st.text_input("Personne à contacter")
        email = st.text_input("E-mail")
        phone = st.text_input("Téléphone")
        address = st.text_area("Adresse", height=90)
        tax_id = st.text_input("ICE / identifiant fiscal")
        code = st.text_input("Code client", placeholder="Automatique si vide")
        submitted = st.form_submit_button("Enregistrer le client", type="primary", icon=":material/save:")

    if submitted:
        if not name.strip():
            st.error("Le nom du client est obligatoire.")
        else:
            try:
                add_customer({"name": name, "kind": kind, "contact_name": contact_name, "email": email, "phone": phone, "address": address, "tax_id": tax_id, "code": code.strip()})
                st.toast("Client enregistré", icon=":material/check_circle:")
                st.rerun()
            except DuplicateValueError:
                st.error("Ce code client est déjà utilisé.")

with right:
    st.subheader("Répertoire clients")
    notice = st.session_state.pop("customer_notice", "")
    if notice:
        st.success(notice, icon=":material/check_circle:")
    search = st.text_input("Rechercher un client", placeholder="Nom, code, e-mail ou téléphone", icon=":material/search:")
    customers = list_customers(search)
    if not customers:
        st.info("Aucun client trouvé.", icon=":material/person_search:")
    else:
        for customer in customers:
            customer_id = int(customer["id"])
            with st.container(border=True):
                st.markdown(f"**{customer['name']}**")
                st.caption(f"{customer['code']} · {customer['kind']}")
                details = [
                    value
                    for value in [
                        customer.get("contact_name"),
                        customer.get("email"),
                        customer.get("phone"),
                    ]
                    if value
                ]
                if details:
                    st.write(" · ".join(str(value) for value in details))

                edit_column, delete_column = st.columns(2)
                if edit_column.button(
                    "Modifier",
                    key=f"edit_customer_{customer_id}",
                    icon=":material/edit:",
                    use_container_width=True,
                ):
                    st.session_state.editing_customer_id = customer_id
                    st.session_state.pop("deleting_customer_id", None)
                    st.rerun()
                if delete_column.button(
                    "Supprimer",
                    key=f"delete_customer_{customer_id}",
                    icon=":material/delete:",
                    use_container_width=True,
                ):
                    st.session_state.deleting_customer_id = customer_id
                    st.session_state.pop("editing_customer_id", None)
                    st.rerun()

                if st.session_state.get("editing_customer_id") == customer_id:
                    st.divider()
                    with st.form(f"customer_edit_form_{customer_id}"):
                        edited_name = st.text_input(
                            "Nom ou raison sociale",
                            value=str(customer["name"]),
                        )
                        edited_kind = st.segmented_control(
                            "Type",
                            ["Entreprise", "Particulier"],
                            default=str(customer["kind"]),
                            required=True,
                        )
                        edited_contact = st.text_input(
                            "Personne à contacter",
                            value=str(customer.get("contact_name") or ""),
                        )
                        edited_email = st.text_input(
                            "E-mail",
                            value=str(customer.get("email") or ""),
                        )
                        edited_phone = st.text_input(
                            "Téléphone",
                            value=str(customer.get("phone") or ""),
                        )
                        edited_address = st.text_area(
                            "Adresse",
                            value=str(customer.get("address") or ""),
                            height=90,
                        )
                        edited_tax_id = st.text_input(
                            "ICE / identifiant fiscal",
                            value=str(customer.get("tax_id") or ""),
                        )
                        edited_code = st.text_input(
                            "Code client",
                            value=str(customer.get("code") or ""),
                        )
                        save_column, cancel_column = st.columns(2)
                        save = save_column.form_submit_button(
                            "Enregistrer",
                            type="primary",
                            icon=":material/save:",
                            use_container_width=True,
                        )
                        cancel = cancel_column.form_submit_button(
                            "Annuler",
                            use_container_width=True,
                        )
                    if cancel:
                        st.session_state.pop("editing_customer_id", None)
                        st.rerun()
                    if save:
                        try:
                            update_customer(
                                customer_id,
                                {
                                    "name": edited_name,
                                    "kind": edited_kind,
                                    "contact_name": edited_contact,
                                    "email": edited_email,
                                    "phone": edited_phone,
                                    "address": edited_address,
                                    "tax_id": edited_tax_id,
                                    "code": edited_code,
                                },
                            )
                            st.session_state.pop("editing_customer_id", None)
                            st.session_state.customer_notice = "Client modifié avec succès."
                            st.rerun()
                        except DuplicateValueError:
                            st.error("Ce code client est déjà utilisé.")
                        except ValueError as error:
                            st.error(str(error))

                if st.session_state.get("deleting_customer_id") == customer_id:
                    st.divider()
                    st.warning(
                        "Confirmez la suppression définitive de ce client. "
                        "L'opération sera refusée si des documents lui sont associés.",
                        icon=":material/warning:",
                    )
                    confirm_column, cancel_column = st.columns(2)
                    confirm = confirm_column.button(
                        "Confirmer la suppression",
                        key=f"confirm_delete_customer_{customer_id}",
                        type="primary",
                        use_container_width=True,
                    )
                    cancel_delete = cancel_column.button(
                        "Annuler",
                        key=f"cancel_delete_customer_{customer_id}",
                        use_container_width=True,
                    )
                    if cancel_delete:
                        st.session_state.pop("deleting_customer_id", None)
                        st.rerun()
                    if confirm:
                        try:
                            delete_customer(customer_id)
                            st.session_state.pop("deleting_customer_id", None)
                            st.session_state.customer_notice = "Client supprimé avec succès."
                            st.rerun()
                        except CustomerInUseError as error:
                            st.error(str(error), icon=":material/block:")
                        except ValueError as error:
                            st.error(str(error))
        st.caption(f"{len(customers)} client(s)")
