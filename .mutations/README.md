# Mutation evidence for #951 half 2 (PR #2405)

Run against `apps/syn-api/tests/test_951_workspace_image_override_is_visible.py`
(no Docker needed: `just mutation-evidence 2405 "<that file>" false`).

| Patch | Bug | Killed by |
|---|---|---|
| 01-always-false | `overridden` always false | `test_a_different_digest_is_an_override_and_warns_once`, `test_a_tag_without_a_digest_is_compared_exactly`, `test_a_registry_credential_is_redacted_on_health` |
| 02-compare-tags-not-digests | compares the repository:tag part, ignoring the digest | `test_the_same_digest_under_a_tag_is_not_an_override` |
| 03-no-redaction | references served with the credential intact | `test_a_registry_credential_is_redacted_on_health` |
