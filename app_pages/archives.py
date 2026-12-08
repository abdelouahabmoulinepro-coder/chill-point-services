from datetime import date

import streamlit as st

from core.storage import ArchiveStorageError, ensure_storage_ready

from core.database import (
    create_bank_statement,
    delete_archive_file,
    list_archive_files,
    list_suppliers,
    read_archive_file,
    save_archive_file,
)


st.caption("Archive privée des justificatifs commerciaux et relevés bancaires.")
try:
    ensure_storage_ready()
except ArchiveStorageError as error:
    st.error(str(error), icon=":material/cloud_off:")
    st.stop()

with st.expander("Archiver un relevé bancaire"):
    bank = st.text_input("Banque")
    account = st.text_input("Compte bancaire")
    c1, c2 = st.columns(2)
    month = c1.selectbox("Mois", list(range(1, 13)), index=date.today().month - 1)
    year = c2.number_input("Année", min_value=2000, max_value=2200, value=date.today().year)
    comment = st.text_area("Commentaire")
    statement_file = st.file_uploader("Relevé", type=["pdf", "jpg", "jpeg", "png"])
    if st.button("Archiver le relevé", type="primary", disabled=statement_file is None):
        try:
            statement_id = create_bank_statement(bank, account, int(month), int(year), comment)
            save_archive_file(
                statement_file.getvalue(), statement_file.name, "Relevé bancaire",
                bank_statement_id=statement_id, mime_type=statement_file.type,
            )
            st.success("Relevé archivé.")
            st.rerun()
        except ValueError as error:
            st.error(str(error))

suppliers = list_suppliers(active_only=False)
supplier_map = {int(row["id"]): str(row["name"]) for row in suppliers}
c1, c2, c3 = st.columns(3)
search = c1.text_input("Rechercher", placeholder="Nom de fichier ou type")
document_type = c2.selectbox(
    "Type", [None, "Facture fournisseur", "Chèque scanné", "Justificatif de paiement", "Relevé bancaire", "Autre"],
    format_func=lambda value: value or "Tous",
)
supplier_id = c3.selectbox(
    "Fournisseur", [None, *supplier_map], format_func=lambda value: supplier_map.get(value, "Tous")
)

filter_dates = st.checkbox("Filtrer par date d'archivage")
date_from, date_to = None, None
if filter_dates:
    d1, d2 = st.columns(2)
    date_from = d1.date_input("Du", value=date(date.today().year, 1, 1))
    date_to = d2.date_input("Au", value=date.today())

files = list_archive_files(
    search, document_type, supplier_id, created_from=date_from, created_to=date_to
)
if not files:
    st.info("Aucune archive ne correspond aux filtres.")

for item in files:
    with st.container(border=True):
        title = f"{item['document_type']} · {item['original_name']}"
        st.markdown(f"**{title}**")
        context = item.get("supplier_name") or item.get("bank_name") or ""
        if context:
            st.caption(str(context))
        try:
            metadata, content = read_archive_file(int(item["id"]))
            if str(metadata["mime_type"]).startswith("image/"):
                st.image(content, width=420)
            elif metadata["mime_type"] == "application/pdf":
                st.pdf(content, height=500)
            c1, c2 = st.columns(2)
            c1.download_button(
                "Télécharger", data=content, file_name=str(metadata["original_name"]),
                mime=str(metadata["mime_type"]), key=f"download_archive_{item['id']}",
            )
            if c2.button("Supprimer", key=f"delete_archive_{item['id']}", icon=":material/delete:"):
                delete_archive_file(int(item["id"]))
                st.rerun()
        except ValueError as error:
            st.error(str(error))
