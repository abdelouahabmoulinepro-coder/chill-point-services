# Runbook de migration Hostinger (Ubuntu 24.04 + Docker Compose + PostgreSQL 17 + Nginx)

## 1. Prérequis sur le VPS Ubuntu 24.04

- Installer `docker.io` / Docker Engine + plugin `docker compose`, `nginx`, `certbot`, `python3-certbot-nginx`, `python3-venv`, `rclone` (ou `rsync`).
- Activer le pare-feu UFW : autoriser uniquement `22/tcp`, `80/tcp`, `443/tcp`. Ne jamais ouvrir `5432` ni `8501`.
- Déployer le dépôt dans `/opt/chill-point-services`.

## 2. Secrets et variables d'environnement (hors Git)

1. Créer `/opt/chill-point-services/.env` à partir de `.env.example` (`chmod 600 .env`) avec un `POSTGRES_PASSWORD` fort.
2. Créer `.streamlit/secrets.prod-admin.toml` (compte `postgres`, hôte `postgres`, `?sslmode=disable` sur le réseau interne Docker, `project_ref = ""`) et `.streamlit/secrets.toml` (copie runtime).
   - Vérifier que `.streamlit/secrets.toml` est lisible par l'UID `10001` du conteneur (`chown 10001:10001 .streamlit/secrets.toml && chmod 400 .streamlit/secrets.toml`).
3. Créer `/etc/chill-point/backup.passphrase` (`>= 20` caractères, `chmod 600`), `/etc/chill-point/secrets.backup.toml` (`chmod 600`) et `/etc/chill-point/backup.env` (`chmod 600`).

## 3. Initialisation et migration sans perte de données

1. Démarrer PostgreSQL seul :
   ```bash
   docker compose up -d postgres
   ```
2. Initialiser le schéma (si base neuve) :
   ```bash
   docker compose run --rm --no-deps -v $(pwd)/.streamlit/secrets.prod-admin.toml:/tmp/admin.toml:ro gestion-commerciale \
     python scripts/migrate_postgres.py --secrets-file /tmp/admin.toml
   ```
3. **Gel des écritures Supabase / Streamlit Cloud** : mettre l'application Streamlit Cloud en pause/maintenance, puis générer un dump final depuis Supabase (`scripts/backup_postgres.py --verify-restore --encrypt`), relever les comptages et totaux financiers.
4. Déchiffrer le dump final vers un fichier temporaire protégé (`umask 077`) et restaurer dans `postgres` :
   ```bash
   docker compose exec -T postgres psql -U postgres -d chill_point -v ON_ERROR_STOP=1 -c "DROP SCHEMA public CASCADE;"
   docker compose exec -T postgres pg_restore -U postgres -d chill_point --no-owner --no-acl < /tmp/restore.dump
   rm -f /tmp/restore.dump
   ```
5. Provisionner le rôle applicatif limité `chill_point_app` (génère `.streamlit/secrets.toml`) et valider :
   ```bash
   docker compose run --rm --no-deps \
     -v $(pwd)/.streamlit/secrets.prod-admin.toml:/tmp/admin.toml:ro \
     -v $(pwd)/.streamlit/secrets.toml:/tmp/runtime.toml \
     gestion-commerciale python scripts/provision_app_role.py \
       --admin-secrets /tmp/admin.toml --runtime-secrets /tmp/runtime.toml
   chown 10001:10001 .streamlit/secrets.toml && chmod 400 .streamlit/secrets.toml
   docker compose run --rm --no-deps gestion-commerciale \
     python scripts/production_readiness.py --secrets-file /app/.streamlit/secrets.toml
   ```
   Vérifier aussi le maintien de `[access]` (`login_id`, `display_name`, `password_hash`, `session_secret`) dans `.streamlit/secrets.toml` (`scripts/configurer_acces.py`).

## 4. Démarrage applicatif, Nginx et HTTPS

1. Démarrer l'application :
   ```bash
   docker compose up -d --build
   ```
2. Copier `deploy/nginx/chill-point-services.conf` dans `/etc/nginx/sites-available/`, remplacer `APP_DOMAIN_PLACEHOLDER`, activer le site, exécuter `certbot --nginx -d VOTRE_DOMAINE`, puis `nginx -t && systemctl reload nginx`.
3. Installer le venv sauvegarde (`/opt/chill-point-services/.venv` avec `requirements-backup.txt` et `requirements.txt`), copier `deploy/systemd/chill-point-backup.*` dans `/etc/systemd/system/`, puis :
   ```bash
   systemctl daemon-reload
   systemctl enable --now chill-point-backup.timer
   systemctl start chill-point-backup.service
   ```

## 5. Restauration et Rollback

- **Restauration** : arrêter `gestion-commerciale`, déchiffrer via `scripts/decrypt_backup.py --checksum ...`, restaurer dans une base temporaire de vérification si possible puis dans `chill_point`, ré-exécuter `provision_app_role.py` et `production_readiness.py`, redémarrer `gestion-commerciale`.
- **Archives commerciales** : le service de sauvegarde produit aussi un fichier `chill-point-archives-*.tar.gz.enc` depuis le volume privé `chill-point-data`. Pour une restauration contrôlée, monter un répertoire vide et exécuter `scripts/backup_archives.py restore --input ... --storage-dir ... --passphrase-file /etc/chill-point/backup.passphrase`, vérifier les fichiers, puis recopier le contenu dans `/app/data/archives` avec l'application arrêtée.
- **Rollback avant bascule DNS** : laisser Streamlit Cloud + Supabase actifs, corriger sur le VPS.
- **Rollback après bascule DNS** : couper `gestion-commerciale`, dumper `postgres` du VPS (`pg_dump --schema=public --no-owner --no-acl`), réimporter/réconcilier sur Supabase si des écritures ont eu lieu, puis rebasculer le DNS vers Streamlit Cloud.
