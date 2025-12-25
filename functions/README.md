Azure Function (Python) — technical notes
=======================================

This document describes the `functions/` Azure Function app implementation: project layout, entry points, required environment variables, packaging rules for Azure Functions (Linux Consumption), local development, and deployment notes.

Project layout
--------------

- `functions/CreateIssueFunction/` — main function app code.
	- `__init__.py` — function entry point (HTTP trigger). This file contains the main handler which:
		- Parses the Logic App email payload.
		- Creates GitHub issues using the GitHub App flow (JWT → installation token).
		- Sends a reply via Azure Communication Services with a link to the created issue.
	- `function.json` — function bindings and route configuration.
- `functions/requirements.txt` — Python dependencies to install inside the `functions/` packaging directory.
- `functions/host.json` — Azure Functions host configuration.

Environment variables / secrets
-------------------------------

The function expects the following configuration accessible via environment variables or Key Vault references configured in the Function App:

- `GITHUB_APP_ID` — GitHub App numeric id (optional if using GH actions to provide runtime token)
- `GITHUB_APP_INSTALLATION_ID` — GitHub App installation id (used when exchanging JWT for an installation token)
- `GITHUB_APP_PRIVATE_KEY` — PEM contents of the GitHub App private key (or Key Vault reference)
- `ACS_CONNECTION_STRING` — Azure Communication Services connection string (for sending email/replies)
- `TICKET_STORAGE_ACCOUNT_NAME` or `STORAGE_ACCOUNT_NAME` — Storage account name used for Table Storage mapping. Pick one name and set it across deployment and docs to avoid confusion.
- `MAPPING_TABLE` — (optional) table name for conversation->issue mappings. Default: `EmailIssueMapping`.
- `PROCESSED_TABLE` — (optional) table name for processed message idempotency. Default: `ProcessedMessageIds`.
- `RETENTION_DAYS` — (optional) number of days to retain processed markers; `CleanupTimerFunction` removes expired processed entries. Default: 7.
- `ALLOW_CREATE_ON_MAPPING_FAILURE` — (optional) set to `false` to refuse creating new GitHub issues when table/mapping operations fail. Useful during troubleshooting. Default: `true`.
  
Note on ACS environment variable naming
--------------------------------------

Some scripts and workflows in this repository use `ACS_CONNECTION_STRING` while the GitHub Action notify script expects `ACS_CONN_STRING`. Both refer to the same Azure Communication Services connection string secret. To avoid confusion, make sure your Function App Key Vault or application settings and the repository/organization secrets include whichever name your consumer expects (or both).

Notify script expectations
--------------------------

The repository contains a helper script `.github/scripts/notify_requester.py` which is executed by a GitHub Actions workflow to notify requesters when issue events occur. Important notes:

- The notify script requires the ACS connection string and a verified sender email address to be available as environment variables (see `README.md` at the repo root for the full list of variables the script expects).
- The notify script only sends emails when it finds a `From:` line with an email address in the issue body. If your Function creates issues from incoming emails, ensure the `From:` header is preserved in the issue body so the workflow can extract the requester's address.

- `KEY_VAULT_NAME` / Managed Identity settings — optional: if using Key Vault, configure a managed identity for the Function App and set secrets there

Packaging and CI
----------------

To be compatible with Azure Functions (Linux Consumption), CI installs dependencies into `functions/.python_packages/lib/site-packages` and zips the `functions/` directory (not the repo root). The important points:

- Use `pip install -r functions/requirements.txt -t functions/.python_packages/lib/site-packages` in CI to install requirements into the package folder.
- Zip the `functions/` folder contents (including `.python_packages`) for deployment.

Deployment
----------

Deploy the zipped `functions/` folder to an Azure Function App (Linux Consumption) using your preferred method (Azure CLI, az functionapp deployment source config-zip, Terraform, or GitHub Actions). Ensure the Function App has the managed identity or app settings/Key Vault references configured so it can read the GitHub App private key and ACS secrets.

Troubleshooting
---------------

- If issues fail with "Resource not accessible by integration" when calling GraphQL or `node(id:...)` returns null:
	- Ensure the App is installed on the org that owns the ProjectV2, and the `GITHUB_APP_INSTALLATION_ID` corresponds to that installation.
	- Confirm the App has the `repository_projects` or `organization_projects` permission as required.
- If GraphQL returns a type mismatch when updating project fields, inspect the `__typename` of the field and pass the correct GraphQL input type (for example, `ProjectV2FieldValue` for date updates or `SingleSelectOptionId` for single-selects) — the Actions workflow includes debug logging to print fields and `__typename`.
- For packaging or import errors after deployment, confirm that `functions/.python_packages/lib/site-packages` was included in the zip and that `requirements.txt` was installed into that target location.

How to find the ProjectV2 node id
---------------------------------

Use the GraphQL API (with an installation token) to list organization or repository projectsV2 and copy the `id` value for the Project you want to target. The workflows use `PROJECT_V2_ID` to deterministically target a single project.
 
New behavior: conversation mapping & idempotency
-----------------------------------------------

- The `CreateIssueFunction` now persists mappings between incoming email identifiers (preferentially `conversationId`, and secondarily `internetMessageId` / Logic App message id) and the created GitHub issue number. This allows replies to previously-created issues to be posted as comments instead of creating new issues.
- To implement this the function uses Azure Table Storage (`azure-data-tables`) and requires the Function's Managed Identity to have the `Storage Table Data Contributor` role on the storage account.
- The function writes a processed-message marker (in `PROCESSED_TABLE`) for each incoming internetMessageId to make processing idempotent. The marker includes an `expires_at` timestamp and `CleanupTimerFunction` periodically removes expired markers.

Reply handling heuristics and robustness
--------------------------------------

- The function now:
	- Prefers `conversationId` to match replies to existing issues.
	- Falls back to `internetMessageId` or best-effort extraction from the HTML/plaintext body when top-level fields are missing.
	- Tries to extract an explicit issue number from the email body or subject (for replies to notification emails that include the issue URL).
	- Runs a quoted-reply stripper that preserves paragraph and line breaks so posted comments retain readable formatting (previously the stripped text could collapse into a single long line).

Packaging and CI notes
----------------------

- The function depends on `azure-data-tables` for Table Storage access. For Azure Functions packaging (Linux Consumption) ensure CI installs dependencies into the functions package folder, for example:

```bash
pip install -r functions/requirements.txt -t functions/.python_packages/lib/site-packages
zip -r functionapp.zip functions/
```

- If you see `ModuleNotFoundError: No module named 'azure.data'` on the runtime host, verify the deployed zip includes the `.python_packages` folder and that `azure-data-tables` is present under `functions/.python_packages/lib/site-packages/azure/data/tables`.

Timer-based cleanup
-------------------

- `CleanupTimerFunction` runs periodically to remove expired processed markers and stale mapping rows (controlled by `RETENTION_DAYS`). Ensure the function app has the appropriate schedule binding enabled in `function.json`.