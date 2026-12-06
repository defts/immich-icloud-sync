# Security

Report a vulnerability privately, from this repository's **Security** tab, **Report a
vulnerability**. Not in a public issue.

Worth reporting, among others:

- a secret (API key, token, iCloud session) reaching logs, API responses or webhooks;
- a request that could write to iCloud;
- a way for an asset to be deleted for good, or for a hidden photo to be shown;
- the HTTP API answering without its token when one is set.

An iCloud session, in `data_dir/sessions`, is as good as the account's password: never attach one,
nor a `data_dir`, to a report.

Fixes go into the next release.
