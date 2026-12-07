# Security

This is a small library and CLI that reads CSV files and JSON manifests you give it. It opens no network connections and runs no code from its input.

Report a problem through a private security advisory on the repository (Security tab, Report a vulnerability) or by opening an issue that leaves out exploit details.

What the code defends against, with a test for each:

- Dataset names become folder names, so they are checked against an allowlist. `../x` is refused.
- Numbers are plain ASCII decimals within 1e-30 to 1e30. `1_000`, non-ASCII digits, `NaN` and absurd exponents are refused.
- Region labels with control or invisible characters are refused, so a file cannot write escape codes to your terminal.
- A CSV over 64 MiB or with an oversized field is refused with an error, not a crash.
- Manifests are checked for shape, dataset, quarter and duplicates before any release is read, and each release is matched against its recorded checksum.
- The raw folder is addressed by hash. A leftover or edited file is detected and rewritten, not trusted.
- Two writers cannot hand out the same version number.

What it does not defend against: someone with write access to `ledger.db` or the raw folder. The append-only triggers stop mistakes through the API, not an attacker who can drop them.
