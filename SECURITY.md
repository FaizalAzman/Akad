# Security policy

## Supported versions

Security fixes go into the latest minor release line only. If the current
release is 3.3.x, a fix ships as the next 3.3 patch release (or in the next
minor release); older minor lines are not patched. Upgrade to the latest
release before reporting, if you can.

| Version              | Supported |
| -------------------- | --------- |
| latest minor (x.y.*) | yes       |
| anything older       | no        |

## Reporting a vulnerability

Report vulnerabilities by opening a
[GitHub issue](https://github.com/FaizalAzman/Akad/issues/new/choose) with the
`security` label. If a working exploit would put users at risk, describe the
problem and its impact in the issue and leave the exploit out; the maintainer
will follow up there.

Include:

- the Akad version, Python version and operating system;
- what an attacker controls (for example a contract file, a dataset, a
  connection string or an environment variable) and what they gain;
- a minimal contract and dataset, or code, that reproduces it.

What to expect (Akad has one maintainer, so these are targets, not guarantees):

- an acknowledgement within 7 days;
- an assessment, and a fix plan if the report is confirmed, within 30 days;
- a patch release once the fix is ready,
  crediting you unless you ask not to be named.

## Scope

In scope: the `akad-framework` package (the `akad` library and CLI) and this
repository's release workflow. Examples: a contract expression that escapes
the expression allowlist, contract content that reaches SQL or Python
unchecked, secrets leaking into validation results or logs.

Out of scope: vulnerabilities in dependencies (pandas, PyArrow, DuckDB,
pyiceberg and others) unless Akad uses them in an unsafe way; report those
upstream. The documentation website is static and holds no user data.
