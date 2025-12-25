
High-level overview
-------------------


Here is a very simple, non-technical explanation of what this project does and how it works:

- **Purpose**: When someone sends an email to the team's support address, this system automatically creates a GitHub issue so the team can track, triage, and work the request. The person who sent the email also receives an email confirming that a ticket was created.

- **Main pieces (what to picture)**:
	- Email receiver (Logic App): watches an inbox of a mailbox and forwards each incoming email to the an Azure Function App.
	- Azure Function (CreateIssueFunction): Reads the email, turns it into a GitHub issue, and sends a confirmation email back to the requester.
	- GitHub App: An identity used by the Function app to manage the GitHub Issues in a secure way.
	- GitHub Actions Workflow - For simpler cases, an actions workflow is setup to add necessary attributes (Priority, Start Date, Labels) to the issue in a project dashboard.
	- Azure Table Storage: a simple key-value store where the system remembers which incoming email conversation corresponds to which GitHub issue (so replies can be added as comments instead of creating new issues).
	- Azure Communication Services (ACS): used to send the confirmation email back to the person who requested help.


<details>
<summary> Detailed Overview </summary>

Core components
---------------

- Logic App
	- Monitors a shared mailbox for mails coming to inbox
	- Triggers the specific function using the endpoint URL by sending the email contents as a `POST` request.

- Azure Function (Python)
	- Location: `functions/CreateIssueFunction/`
	- Trigger: HTTP (invoked by a Logic App when an email arrives)
	- Responsibilities: parse the Logic App email payload, create a GitHub issue using a GitHub App, and send an acknowledgement email to the requestor with the issue link using Azure Communication Services.

- GitHub App
	- Used to authenticate against the GitHub API without long-lived personal access tokens.
	- Authentication flow: JWT signed with the App private key → exchange for an installation access token → use token for API calls and GraphQL mutations.

- GitHub Actions workflows
	- Workflow: `.github/workflows/update-issues.yml`
	- Purpose: when an issue is opened, add it to a configured ProjectV2 and set project fields:
		- Single-select `Priority` (e.g., P1 when URGENT or matching criteria, otherwise P3)
		- `Start date` field (set to the issue creation time)
	- Uses runtime-generated installation tokens (no long-lived PATs).

- Azure Key Vault and Managed Identity
	- Secrets (Function endpoint URL, GitHub App private key, ACS connection string, etc.) are stored securely and consumed by the Azure Function at runtime.


Configuration / Required secrets
--------------------------------

In order for the end-to-end flow to work, you must provide the following secrets (examples):

- For GitHub Actions (repo secrets)
    - `GH_APP_PVT_KEY` — GitHub App private key (PEM content)
    - `GH_APP_ID` — GitHub App ID (integer)
    - `GH_INSTALLATION_ID` — Installation ID for the App (integer)
    - `PROJECT_V2_ID` — Node ID of the target ProjectV2 (GraphQL node id)

- For Azure Function Deployment (Key Vault or app settings)
    To set this up, you can use the automatically generated GHA workflow to set this up.
    - `AZURE_CLIENT_ID`
    - `AZURE_SUBSCRIPTION_ID`
    - `AZURE_TENANT_ID`
    - `AZUREAPPSERVICE_PUBLISHPROFILE`

Notify script (sending replies to requesters)
--------------------------------------------

This repository includes a helper script used by GitHub Actions to notify the original requester when issue events occur. The script is located at `.github/scripts/notify_requester.py` and is intended to be executed in CI (GitHub Actions) where required secrets and environment variables are available.

What it does
- Sends an email to the original requester when an issue is assigned, closed, reopened, or receives a comment.
- Reads the GitHub event payload from the path provided by the runner (`GITHUB_EVENT_PATH`).
- Uses Azure Communication Services (ACS) to send email messages.

Environment variables (set as repository/organization variables or secrets)

**Required:**
- `ACS_CONN_STRING` — ACS connection string (secret)
- `ACS_SENDER_ADDRESS` — Verified sender email address for ACS
- `GITHUB_EVENT_PATH` — (provided by GitHub Actions runtime)
- `GITHUB_EVENT_NAME` — (provided by GitHub Actions runtime)

Additional runtime configuration (used by the Azure Function)
- `TICKET_STORAGE_ACCOUNT_NAME` or `STORAGE_ACCOUNT_NAME` — name of the Azure Storage account used for mapping tables. The function historically used `TICKET_STORAGE_ACCOUNT_NAME`; some tooling or scripts expect `STORAGE_ACCOUNT_NAME`. Ensure your app settings or Key Vault references include the name your deployment expects (or both) to avoid confusion.
- `MAPPING_TABLE` — (optional) Azure Table name for conversation->issue mapping. Default: `EmailIssueMapping`.
- `PROCESSED_TABLE` — (optional) Azure Table name for processed message idempotency. Default: `ProcessedMessageIds`.
- `RETENTION_DAYS` — (optional) how long processed markers are kept (default 7). Cleanup is handled by the `CleanupTimerFunction`.
- `ALLOW_CREATE_ON_MAPPING_FAILURE` — set to `false` to prevent the Function from creating a new GitHub issue when the mapping backend fails (useful while debugging mapping/Table Storage issues). Defaults to `true`.

**Optional:**
- `GITHUB_TOKEN` — used to lookup GitHub profile display names
- `COMPANY_NAME` — used in the email subject
- `EMAIL_LOGO_URL` — URL to display a logo in the email
Issue body format required by the script
The script will only send an email if it can extract the requester's email address from the issue body. It expects the issue body to include a line beginning with `From:` that contains the requester's email address. Examples:

```text
From: Jane Doe <jane.doe@example.com>

Details of the request...
```

or

```text
From: jane.doe@example.com

Details of the request...
```

If no `From:` line is present, the script will skip sending an email. This is intentional to avoid sending notifications based on loosely inferred addresses.

Note: the notify script parsing has been hardened to only accept explicit `From:` header lines (to avoid false-positives). If your Function-generated issue bodies do not include a `From:` line, the workflow will intentionally skip sending the notification. The Function now preserves a `From:` header in created issues (when possible) and also recommends including a short, machine-friendly token such as `Issue-ID: <n>` in the outgoing notification email body to make matching replies deterministic.

Dependencies
- The script requires `azure-communication-email` to be available in the Python environment when sending emails. Add it to your `requirements.txt` or ensure the GitHub Action installs it prior to execution.

Packaging note (Functions runtime)
- If you run the notify script or the Azure Function in CI/deployment pipelines, ensure the runtime packaging installs dependencies into the Function artifact folder. For the Functions app this repository uses `functions/.python_packages/lib/site-packages` as the target for `pip install -r functions/requirements.txt -t functions/.python_packages/lib/site-packages` so that modules like `azure-communication-email` and `azure-data-tables` are included in the deployed zip. A common runtime error is `ModuleNotFoundError: No module named 'azure.data'` when `azure-data-tables` was not placed in the Function artifact — verify your pipeline installs into the function package folder.

Testing locally
- You can run lightweight tests against the parsing functions without sending email. Consider adding a small pytest file that exercises `extract_requester_email_from_body` and the assignee parsing logic.

Recommendations
- Configure `GITHUB_TOKEN` in the workflow so the script can fetch display names for assignees using the GitHub API. The script caches lookups in-run to reduce API calls.
- Add a README entry in each workflow that consumes the script to document which secrets/variables the workflow must supply.

</details>