# Working on MemoryOS

- Start with the [README](README.md) to integrate an app or the [development guide](DEVELOPMENT.md) to work on the code.
- Run focused checks for the paths you change. Use synthetic data and dedicated local services for integration tests.
- Preserve authentication, account scope, source attribution, and visibility checks when changing memory flows.
- Keep credentials, customer data, generated evidence, and local configuration out of commits.
- Report vulnerabilities through [SECURITY.md](SECURITY.md).

## Explicit-correction release boundary

Use explicit property/value/scope and version-bound replacement with user review.
Queued is not applied; stale targets require a fresh read and confirmation.
Automatic chat correction is unsupported for this release. Preserve its failure
evidence; no further evaluation loop or deployment is authorized by these docs.

## Verified typed-operation initialization fix

Typed preference jobs bypass unused extraction-model construction and proposal
interpretation. Ordinary ingestion still requires its configured provider.
Ownership, evidence, authority, scope, eligibility and version checks are unchanged.
The focused no-provider initialization regressions pass; the SQL regression
covers save, version-bound replacement and stale-target refusal with controlled
embeddings. These checks do not establish automatic correction or production
readiness. Exclude failed automatic-extraction experiments, local evidence and
infrastructure changes from this patch.