#!/usr/bin/env python3
"""Send ACS email notifications to the original requester when issue events occur.

This script reads the GitHub event JSON from the path in GITHUB_EVENT_PATH and
sends an email using the ACS connection string in the secret `ACS_CONN_STRING`.

It supports these events:
- issues.assigned -> notifies about assignee change
- issues.closed -> notifies that the issue was closed
- issue_comment.created -> notifies when a comment is added

The script expects:
- ACS_CONN_STRING in env (from secrets)
- ACS_SENDER_ADDRESS in env (repo/organization variable)
- GITHUB_EVENT_PATH set by the runner
"""
import os
import sys
import json
import requests
import re
from typing import Optional

try:
    from azure.communication.email import EmailClient
except Exception:
    EmailClient = None

# Simple in-run cache for github display name lookups to avoid repeated API calls
_github_display_name_cache = {}


def send_email(conn_str: str, sender: str, to_address: str, subject: str, html_body: str, plain_text: Optional[str] = None, reply_to: Optional[str] = None):
    if EmailClient is None:
        raise RuntimeError("azure.communication.email is not installed")
    client = EmailClient.from_connection_string(conn_str)
    message = {
        "senderAddress": sender,
        "recipients": {"to": [{"address": to_address}]},
        "content": {
            "subject": subject,
            "plainText": plain_text or "",
            "html": html_body,
        },
    }
    # Optionally include a replyTo header if provided (address and optional display name)
    if reply_to:
        reply_obj = {"address": reply_to}
        message["replyTo"] = [reply_obj]
    poller = client.begin_send(message)
    result = poller.result()
    return getattr(result, "message_id", None)


def extract_requester_email_from_body(body: str) -> Optional[str]:
    """Heuristic email extraction:

    - Prefer a line that starts with "From:" and extract the first email address found on that
      line (handles forms like "From: John Doe <john@example.com>" and plain emails).
    - If no From: line exists, return the first email address found anywhere in the body.
    """
    if not body:
        return None

    # simple, robust email regex (covers common cases)
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

    # Look for From: line and only accept emails present on that line.
    for line in body.splitlines():
        line = line.strip()
        if line.lower().startswith('from:'):
            after = line[5:].strip()
            m = email_re.search(after)
            if m:
                return m.group(0)
            return None
    # No From: line found; do not extract any email
    return None


def extract_requester_name_from_body(body: str) -> Optional[str]:
    """Extract a display name from a 'From:' line in the issue body.

    Returns the name when present (e.g. 'John Doe' from 'From: John Doe <john@example.com>'
    or 'From: John Doe (john@example.com)'). If no explicit name is present, returns
    the local-part of the email (before @) when available, otherwise None.
    """
    if not body:
        return None

    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

    for line in body.splitlines():
        line = line.strip()
        if line.lower().startswith('from:'):
            after = line[5:].strip()
            # If the format is 'Name <email>' capture the part before '<'
            if '<' in after and '>' in after:
                name_part = after.split('<', 1)[0].strip().strip('"')
                if name_part:
                    return name_part
            # If the format is 'Name (email)' capture the part before '('
            if '(' in after and ')' in after:
                name_part = after.split('(', 1)[0].strip().strip('"')
                if name_part:
                    return name_part
            # If no explicit name but an email is present, use the local-part
            m = email_re.search(after)
            if m:
                local = m.group(0).split('@', 1)[0]
                return local
            return None
    return None


def get_github_display_name(login: str, token: Optional[str]) -> str:
    """Return the user's profile name if available, otherwise fall back to login.

    Uses the GitHub REST API /users/{username}. If `token` is provided, it will
    be used for authenticated requests (higher rate limits).
    """
    if not login:
        return ''

    # Check in-run cache first
    cached = _github_display_name_cache.get(login)
    if cached is not None:
        return cached
    try:
        # Support GitHub Enterprise by allowing an alternate API base URL via
        # GITHUB_API_URL (preferred) or GITHUB_SERVER_URL (legacy). If neither
        # is set, fall back to the public GitHub API.
        api_base = os.environ.get('GITHUB_API_URL') or os.environ.get('GITHUB_SERVER_URL')
        if api_base:
            # Normalize: if a server URL (e.g. https://github.mycorp.com) is
            # provided, convert to its API endpoint (append /api/v3 if missing).
            if api_base.startswith('http') and 'api' not in api_base:
                api_base = api_base.rstrip('/') + '/api/v3'
        else:
            api_base = 'https://api.github.com'

        url = f"{api_base.rstrip('/')}/users/{login}"
        headers = {'Accept': 'application/vnd.github+json'}
        if token:
            headers['Authorization'] = f'token {token}'
        resp = requests.get(url, headers=headers, timeout=10, verify=True)
        if resp.status_code == 200:
            data = resp.json()
            name = data.get('name')
            if name and name.strip():
                display = name.strip()
                _github_display_name_cache[login] = display
                return display
        else:
            # Helpful debug output when running in CI or function app: show API base and status
            print(f"GitHub lookup for '{login}' returned {resp.status_code} using API base '{api_base}'", file=sys.stderr)
    except Exception:
        # Silence and fallback to login
        pass
    # Cache the fallback (login) as well to avoid repeated API attempts for missing users
    _github_display_name_cache[login] = login
    return login


def render_request_email(header_title: str, message_html: str, issue_title: str, issue_number: int, issue_url: str, logo_url: str, assignee_display: str) -> str:
    """Return a full HTML document for request notifications.

    header_title: headline text (e.g. 'Your request #123 has been closed')
    message_html: small HTML snippet describing the action (may include tags)
    issue_title: issue subject/title
    issue_number: issue number
    issue_url: URL to the GitHub issue
    logo_url: remote URL for the logo (may be None)
    """
    logo = logo_url
    html = (
        f"<html><head><meta charset=\"utf-8\">"
        "<style>"
        "body{font-family:Arial,Helvetica,sans-serif;background-color:#A0AEB3;margin:0;padding:20px}"
        ".card{max-width:600px;margin:0 auto;background:white;border-radius:6px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,0.08)}"
        ".header{padding:28px 24px;text-align:center}"
        ".badge{width:64px;height:64px;display:inline-block;background:transparent;border-radius:8px;line-height:64px;}"
        ".content{padding:24px}"
        ".meta{background:#fafafa;border-radius:6px;padding:12px;margin:16px 0}"
        ".meta-table{width:100%;border-collapse:collapse;border:1px solid #ddd;background:#fff;margin-top:6px}"
        ".meta-table th,.meta-table td{border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}"
        ".meta-table th{width:30%;background:#f5f7f8;font-weight:600}"
        ".meta-table td b{font-weight:600}"
        ".btn{display:inline-block;background:#06a6f2;color:white;padding:12px 20px;border-radius:6px;text-decoration:none}"
        "</style></head><body>"
        "<div class=\"card\">"
        "<div class=\"header\">"
        f"<div class=\"badge\"><img src=\"{logo}\" alt=\"Organization Logo\" width=\"64\" height=\"64\" style=\"display:block;margin:0 auto;border:0;background:transparent;\"/></div>"
        f"<h3>{header_title}</h3>"
        "</div><div class=\"content\">"
        f"{message_html}"
        "<div class=\"meta\">"
        "<table class=\"meta-table\" role=\"presentation\" style=\"width:100%;border-collapse:collapse;border:1px solid #ddd;background:#fff;margin-top:6px;\">"
        f"<tr><th style=\"width:30%;background:#f5f7f8;font-weight:600;border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\">Subject</th><td style=\"border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\"><b>{issue_title}</b></td></tr>"
        f"<tr><th style=\"width:30%;background:#f5f7f8;font-weight:600;border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\">Request #</th><td style=\"border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\"><b>{issue_number}</b></td></tr>"
        f"<tr><th style=\"width:30%;background:#f5f7f8;font-weight:600;border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\">Assigned to</th><td style=\"border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;\"><b>{assignee_display}</b></td></tr>"
        "</table>"
        "</div>"
        "<p style=\"text-align:center;\">To add a comment, reply to this email or visit the ticket link below.</p>"
        f"<div style=\"text-align:center;margin-top:12px;\"><a class=\"btn\" href=\"{issue_url}\" style=\"display:inline-block;\">View Request</a></div>"
        "</div></div></body></html>"
    )
    return html


def main():
    event_path = os.environ.get('GITHUB_EVENT_PATH')
    if not event_path or not os.path.exists(event_path):
        print('Missing GITHUB_EVENT_PATH', file=sys.stderr)
        sys.exit(0)

    with open(event_path, 'r', encoding='utf-8') as fh:
        event = json.load(fh)

    event_name = os.environ.get('GITHUB_EVENT_NAME') or ''
    github_token = os.environ.get('GITHUB_TOKEN')

    # Determine type and extract issue payload
    issue = None
    action = None
    comment = None
    if 'issue' in event:
        issue = event.get('issue')
        action = event.get('action')
    if 'comment' in event:
        comment = event.get('comment')

    if not issue:
        print('No issue found in event; nothing to do')
        sys.exit(0)

    # Extract requester email from the issue body (caller included 'From:' line in issue body)
    body = issue.get('body') or ''
    requester_email = extract_requester_email_from_body(body)
    if not requester_email:
        print('No requester email found in issue body; skipping notification')
        sys.exit(0)

    # Compose message depending on action
    sender = os.environ.get('ACS_SENDER_ADDRESS')
    conn = os.environ.get('ACS_CONN_STRING')
    if not conn or not sender:
        print('ACS configuration missing; skipping', file=sys.stderr)
        sys.exit(0)

    subject = None
    html_body = None
    logo_url = os.environ.get('EMAIL_LOGO_URL')

    # Support multiple assignees: prefer issue.assignees (list), then event.assignees,
    # then single issue.assignee / event.assignee for backward compatibility.
    assignee_logins = []
    # issue-level assignees (preferred)
    issue_assignees = issue.get('assignees') if isinstance(issue, dict) else None
    if isinstance(issue_assignees, list) and issue_assignees:
        for a in issue_assignees:
            if isinstance(a, dict) and a.get('login'):
                assignee_logins.append(a.get('login'))
            elif isinstance(a, str) and a:
                assignee_logins.append(a)
    else:
        # fallback to event-level assignees
        event_assignees = event.get('assignees')
        if isinstance(event_assignees, list) and event_assignees:
            for a in event_assignees:
                if isinstance(a, dict) and a.get('login'):
                    assignee_logins.append(a.get('login'))
                elif isinstance(a, str) and a:
                    assignee_logins.append(a)
        else:
            # final fallback to single assignee fields
            assignee_obj = event.get('assignee') or (issue.get('assignee') if issue else None)
            if isinstance(assignee_obj, dict):
                if assignee_obj.get('login'):
                    assignee_logins.append(assignee_obj.get('login'))
            elif assignee_obj:
                assignee_logins.append(str(assignee_obj))

    # Convert logins to display names (use GitHub name if available)
    assignee_display_names = []
    for login in assignee_logins:
        if login:
            assignee_display_names.append(get_github_display_name(login, github_token))

    # Join multiple names nicely; if none, leave blank
    assignee_display = ', '.join(assignee_display_names) if assignee_display_names else ''

    requester_name = extract_requester_name_from_body(body) or "User"
    greeting = f"Hello {requester_name},"
    subject = f"Your request has been {action} - {issue.get('title')}"
    header_title = f"Your request #{issue.get('number')} has been {action}"
    issue_title = issue.get('title')
    issue_number = issue.get('number')
    issue_url = issue.get('html_url')

    if action == 'assigned':
        custom_message = f"Your request has been {action} to a member of our team. They will be in touch with you shortly."
        header_title = f"Your request #{issue_number} has been {action}"
        message_html = f"<p><strong>{greeting}</strong></p><p>{custom_message}</p>"
        html_body = render_request_email(header_title, message_html, issue_title, issue_number, issue_url, logo_url, assignee_display)

    elif action == 'closed':
        closer_login = event.get('sender', {}).get('login')
        closer_display = get_github_display_name(closer_login, github_token)

        custom_message = f"Your request has been {action} by <b>{closer_display}</b>."
        message_html = f"<p><strong>{greeting}</strong></p><p>{custom_message}</p>"
        html_body = render_request_email(header_title, message_html, issue_title, issue_number, issue_url, logo_url, assignee_display)

    elif comment is not None and (event.get('action') == 'created' or event_name == 'issue_comment'):
        commenter_login = comment.get('user', {}).get('login')
        commenter_display = get_github_display_name(commenter_login, github_token)
        
        comment_text = comment.get('body')
        action = 'commented on'

        subject = f"New comment on your request - {issue.get('title')}"
        custom_message = f"<b>{commenter_display}</b> commented on your request."

        header_title = f"Your request #{issue_number} has been {action}"
        message_html = f"<p><strong>{greeting}</strong></p><p>{custom_message}</p><p style=\"white-space:pre-wrap;\">Comment: {comment_text}</p>"
        html_body = render_request_email(header_title, message_html, issue_title, issue_number, issue_url, logo_url, assignee_display)
    elif action == 'reopened':
        reopener_login = event.get('sender', {}).get('login')
        reopener_display = get_github_display_name(reopener_login, github_token)

        custom_message = f"Your request has been reopened by <b>{reopener_display}</b>."
        message_html = f"<p><strong>{greeting}</strong></p><p>{custom_message}</p>"
        html_body = render_request_email(header_title, message_html, issue_title, issue_number, issue_url, logo_url, assignee_display)
    else:
        print('Unhandled event/action; nothing to do')
        sys.exit(0)

    try:
        reply_to_addr = os.environ.get('ACS_REPLY_TO_ADDRESS')
        msg_id = send_email(conn, sender, requester_email, subject, html_body, plain_text=None, reply_to=reply_to_addr)
        print('Sent message id:', msg_id)
    except Exception as e:
        print('Failed to send email:', e, file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
