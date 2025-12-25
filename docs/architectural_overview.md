
# Architectural Overview

The diagram below shows the high-level flow for the project: an incoming email sent to a shared mailbox (the team's support address) → Logic App (which watches the shared mailbox inbox) → Azure Function (creates/updates GitHub issues) → GitHub (Issues + Actions) and back to the requester via Azure Communication Services (ACS). The Function uses Azure Table Storage for mapping and idempotency, Key Vault for secrets (via Managed Identity), and a scheduled CleanupTimerFunction for retention cleanup.

```mermaid
flowchart TD
	%% Top-down primary flow for readability
	Sender["User / Requester"] -- "1 - sends email" --> SharedMailbox["Shared Mailbox<br/>(support@contoso.com)"]
	LogicApp -- "2 - monitors inbox" --> SharedMailbox
	LogicApp -- "3 - HTTP Trigger" --> CreateFunc["Azure Function<br/>(CreateIssueFunction)"]

	%% Function responsibilities (split beneath the Function)
	CreateFunc -- "4.2 - issue exists?" --> TableStorage["Azure Table Storage<br/>(EmailIssueMapping w/ ProcessedMessageIds)"]
	CreateFunc -- "5 - auth" --> GitHubApp["GitHub App<br/>(auth + installation token)"]
	CreateFunc -- "4.1 - fetch secrets" --> KeyVault["Azure Key Vault<br/>(via Managed Identity)"]
    KeyVault --> CreateFunc

	%% GitHub interaction and issue lifecycle
	GitHubApp -- "not exists" --> NewIssue["Issue created"]
    GitHubApp -- "exists" --> OldIssue["Issue updated"]
	NewIssue --> GitHubActions["GitHub Actions<br/>(update-issues.yml)"]
	GitHubActions --> ProjectV2["Update Project properties (Priority, Start Date, Labels)"]
	NewIssue --> NotifyScript["Notify requester<br/>(notify-requester.yml)"]
    OldIssue --> NotifyScript

	%% Notification path (continues downward)
	%% Function sends an immediate acknowledgement after creating the issue
	NotifyScript -- "send email via ACS" --> SenderConfirm["Requester receives confirmation email"]

	%% Cleanup path (side/parallel helper)
	TableStorage --"4.3 - deletes ProcessedMessageIds >= 14d old" --> Cleanup["Azure Function<br>CleanupTimerFunction"]
    Cleanup --> TableStorage

	%% Minor supporting links
	GitHubApp -- "auth" --- GitHubActions

	classDef issueOrange fill:#ffa500,stroke:#333,stroke-width:1px;
	class NewIssue,OldIssue issueOrange;

	classDef infra fill:#AAAAAA,stroke:#999,stroke-width:1px;
	class KeyVault,TableStorage,Cleanup,ACS infra;
    

```

Notes:
- Incoming messages are delivered to a shared mailbox (for example `support@your-domain.example`). The Logic App monitors that mailbox inbox and forwards new messages to the Function.
- After the Function creates (or updates) the GitHub issue it sends an immediate confirmation email to the requester using Azure Communication Services (ACS) with the issue link. Separately, the `.github/scripts/notify_requester.py` script (run by workflows) is used for event-driven notifications (assignment, comments, close/reopen) and also sends email via ACS.
- The Function uses Azure Table Storage for conversation→issue mapping and a separate table for processed message idempotency.
- Secrets (GitHub App private key, ACS connection string, etc.) are retrieved from Azure Key Vault using the Function's Managed Identity.
- The GitHub Actions workflow runs when issues are opened/updated and can call the notify script (which uses ACS) to notify the original requester.
- `CleanupTimerFunction` periodically removes old processed-message markers according to `RETENTION_DAYS`.
