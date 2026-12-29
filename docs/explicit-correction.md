# Correct a saved preference explicitly

Automatic correction from ordinary conversation is not supported for this release.
A successful chat reply, completed ingestion job, or empty review list does not
prove that a correction was stored. Natural-language ingestion remains a separate
model-dependent path; do not use it as the correction contract.

## Application workflow

1. Authenticate the user on your server. Supply an approved property key, exact
   value and explicit applicability (global or an authorized project).
2. Read that property's current selection in the same scope. For replacement,
   capture the owned current memory ID and its opaque version. A global fallback
   is not a project replacement target.
3. Show the old value, new value and scope for confirmation. Submit one typed
   replacement with `replaces_memory_id` and `replaces_version`. Keep the original
   receipt and request key; do not silently resubmit with a new key.
4. Poll the original job and read the selected scoped state. Admission/queued is
   not applied. Job completion alone is insufficient: verify the new record,
   its declaration and predecessor retirement. An unresolved or lost response
   stays unverified; a late result does not retroactively meet a deadline.
5. If the target/version is stale, preserve the refusal, read current state and
   ask the user to review a fresh declaration. Never automatically retarget it.

The existing typed path checks identity, evidence, authority, exact preference
identity and target version. It does not interpret arbitrary chat as permission,
choose a property/scope for the application, or guarantee that an answer model
follows a saved preference. Withholding/review status must be handled separately
from usable prompt context. A review card is not an applied correction.

## Northstar controls

In the existing chat, select **Property**, **Scope**, **Replace current** and
**Exact value**. Select **Review declaration**, inspect it, then confirm. Use
**Check owned operation** for an admitted request. **Read preferences** provides
a fresh scoped read. On reopening, saved browser receipts start unverified and
need a status check; receipt loss can lose operation tracking. Ordinary chat
transcripts are not automatically saved by this integration.

Only configured properties and authorized scopes are available. The existing
project-recall action supplies typed scope; generic recall must not be assumed
to include typed preferences. No cross-device receipt recovery is promised.

## Availability and evidence

The backend's `EXPLICIT_PREFERENCE_CLAIMS_ENABLED` gate must be enabled in an
approved environment; its default is false. A disabled endpoint is unavailable,
not a reason to fall back silently to natural-language ingestion. Installing an
SDK does not enable the backend gate or configure the application's catalogue.
This documentation change does not enable any environment or deploy the feature.

Bounded local verification demonstrated explicit replacement and stale-target
refusal with synthetic identity and controlled model/embedding substitutes.
It does not establish production readiness, real-browser identity coverage or
natural-language correction reliability. The failed automatic-correction result
is preserved; no further automatic-correction evaluation is part of this release.

See the [typed API contract](explicit_preference_contract.md) for request shapes,
validation and feature prerequisites. Operator service correction and source
review are separate contracts, not substitutes for a typed preference replacement.
