# 033: Encrypted nightly database backups

Date: 2026-11-11

## Context

All data sits on one disk on the data Droplet. A nightly dump must leave the box, must be useless
to anyone who gets the object store key, and must be proven to restore. The backup uses the S3 API
only, so it works with any S3-compatible store.

## Options

- Encryption: none, relying on the store; gpg with a public key; or age with a public recipient.
- Upload: rclone, the AWS CLI, the MinIO client, or curl with its built-in S3 request signing.
- Retention: the backup script deletes old dumps, or the bucket expires them with a lifecycle rule.

## Decision

At 03:30 UTC, after the morning note and its last retry, cron runs `infra/ops/backup.sh` on the
data box. It runs `pg_dump -Fc` inside the Postgres container over the local socket, pipes it
through age to the public recipient in `BACKUP_AGE_RECIPIENT`, and uploads it with
`curl --aws-sigv4` into a bucket used only for backups, with its own key (see record 029). Daily dumps go under
`daily/` and the copy taken on the first of each month goes under `monthly/`. Retention is a
lifecycle rule on the bucket: `daily/` expires after 14 days and `monthly/` after 400 days. A
row-count manifest goes next to each dump.

We use age rather than gpg because the key is one line in config, there is no keyring or trust
database, and the tool is small and in the Ubuntu archive. The private key never goes on a VM.

`infra/ops/restore.sh` restores only into a new database whose name starts with `restore_`. It
refuses any name that exists, never drops anything, and checks the result against the manifest. The
operator runs a restore test every month.

## Consequences

A leaked store key or a compromised data box cannot read old dumps. R2 has no object lock, so the
backup key can delete them, as record 029 states. Losing the age private key loses every backup, so
it is kept in two offline places. The backup bucket is on R2, off the box, and uses the shared
`OBJECT_STORE_ENDPOINT`. To undo, replace curl with rclone. The dump and the encryption stay as they
are.

## Amendment, 2026-12-01

`infra/ops/restore.sh` takes a local, already downloaded dump with `--file` and the age key with
`--identity`. It does not download from the bucket, so no single place holds both the backup token
and the age private key. Besides a new `restore_` database, it can restore into the production
database name with `--force-prod`, and only when that database exists and holds no tables, as it
does on a rebuilt box. The backup stamp is the current UTC time, or the `--stamp` argument when one
is given. It is never read from the env file.
