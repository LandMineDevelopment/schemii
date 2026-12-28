# Publish an isolated DuckDB reader

Use one dedicated, trusted directory outside the checkout. Close every writer
and export a complete standalone database. Never use a live file or ignore a
WAL. The directory must contain only a regular, unlinked file named `duckdb`.
The limit is 64 MiB. Both entries must belong to the operator and their primary
group. Set directory permissions to `0550` and file permissions to `0440`.
Choose a group allowed to read the data.

For example, beginning with a closed, checkpointed export and a **new** directory, run

```sh
directory="$HOME/schemii-sales-reader"
mkdir -m 0700 -- "$directory" &&
  install -m 0440 -- "$HOME/exports/sales.duckdb" "$directory/duckdb" &&
  chmod 0550 -- "$directory" &&
  ./start.sh --name sales --port auto --duckdb-directory "$directory"
```

Use the HTTPS URL printed by the launcher. The option requires an explicit
instance name on every start. The launcher checks the read-only mount with
the built application image before replacing the running service. The app
requires that same physical publication on startup.

After readiness, the launcher prints the public registration JSON. As a
provisioner, submit exactly that reference to
`POST /api/v1/admin/schemii-snapshots` in the authenticated same-origin API.
Grant only the intended roles access to the returned profile. A mount alone
grants no account access. For an unchanged restart, reuse the saved profile.

To withdraw, start the same named instance without the option or stop it
with `./start.sh --name sales --stop`. Wait for all readers to stop before
changing the files. A replacement, including an identical copy, is a new
publication. Use a new dedicated directory, register the new reference and
review grants. Prior references remain unavailable. Revoking or deleting
a profile and destroying the named instance leave the external directory
under the operator's control.
