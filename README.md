# github-ticketing-tool

A GitHub based IT Service Management tool

## How it works in an organization?
- Send an email to a shared mailbox, which is monitored by an Azure Logic App.
- **For urgent request**, add one of: `urgent`, `important`, `critical` (case-insensitive) to your email subject. This will create a `P1` ticket.
- **Request updates** - You will be regularly updated on the issue status.
- **To add a comment** You can either directly post your comment on the issue, or just reply back to one of the email updates.

<details>
<summary> Check out limitations here </summary>
&nbsp;

- Any form of external attachments (images, docs, etc.) are not shown in the issue (both `email->issue`, `issue->email`).

</details>

---

For setup instructions, refer [here](./docs/technical_overview.md)