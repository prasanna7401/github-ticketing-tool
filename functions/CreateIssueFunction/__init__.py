import os
import json
import logging
import time
from urllib.parse import urlparse, quote

import azure.functions as func
import requests
import jwt
from azure.identity import ManagedIdentityCredential
from azure.keyvault.secrets import SecretClient
from azure.communication.email import EmailClient
import table_helpers


GITHUB_API = "https://api.github.com"


def load_github_app_private_key():
    """Fetch the GitHub App private key PEM from Azure Key Vault.

    Expects environment variable `GITHUB_APP_KEY_URI` which should be a Key Vault
    secret URI (version optional). This function always reads the latest secret
    value using the Function App's Managed Identity. Raises a RuntimeError when
    the URI is missing or malformed.
    """
    key_uri = os.getenv("GITHUB_APP_KEY_URI")
    if not key_uri:
        raise RuntimeError(
            "GITHUB_APP_KEY_URI must be set and the Function App must use "
            "Managed Identity to access Key Vault"
        )

    parsed = urlparse(key_uri)
    vault_url = f"{parsed.scheme}://{parsed.netloc}"
    path_parts = parsed.path.strip('/').split('/')
    if len(path_parts) < 2 or path_parts[0].lower() != 'secrets':
        raise RuntimeError("GITHUB_APP_KEY_URI must be a valid Key Vault secret URI")

    secret_name = path_parts[1]

    credential = ManagedIdentityCredential()
    client = SecretClient(vault_url=vault_url, credential=credential)
    secret = client.get_secret(secret_name)
    return secret.value


def make_jwt(app_id, private_key_pem):
    """Create a short-lived JWT signed with the GitHub App private key.

    The JWT is valid for ~9 minutes and used to request an installation token
    from GitHub. `private_key_pem` should be the PEM text loaded from Key Vault.
    """
    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + (9 * 60),
        "iss": app_id,
    }
    encoded = jwt.encode(payload, private_key_pem, algorithm="RS256")
    return encoded


def get_installation_token(app_jwt, installation_id):
    """Exchange the App JWT for an installation access token.

    The returned token is used to act on behalf of the installation (create issues).
    """
    url = f"{GITHUB_API}/app/installations/{installation_id}/access_tokens"
    headers = {
        "Authorization": f"Bearer {app_jwt}",
        "Accept": "application/vnd.github+json",
    }
    r = requests.post(url, headers=headers)
    r.raise_for_status()
    return r.json()["token"]


def create_github_issue(token, owner, repo, title, body):
    """Create an issue in the given repository using an installation token."""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/issues"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    # Add the 'request' label to issues created by this function so they can be
    # easily filtered. If the label does not exist it will
    # be created by GitHub with a default color.
    payload = {"title": title, "body": body, "labels": ["request"]}
    r = requests.post(url, headers=headers, json=payload)
    r.raise_for_status()
    return r.json()


def post_comment_to_github(token, owner, repo, issue_number, body):
    url = f"{GITHUB_API}/repos/{owner}/{repo}/issues/{issue_number}/comments"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    r = requests.post(url, headers=headers, json={"body": body}, timeout=15)
    r.raise_for_status()
    return r.json()


def send_email_via_acs(from_address, to_address, bcc_address, subject, html_body):
    """Send email using Azure Communication Services Email.

    The ACS connection string must be stored in Key Vault and referenced via
    environment variable `ACS_CONNECTION_STRING_KEY_URI`. This function reads
    the secret using Managed Identity and sends the email using the connection
    string. Raises when the environment variable is missing or Key Vault access
    fails.
    """
    conn_key_uri = os.getenv("ACS_CONNECTION_STRING_KEY_URI")
    if not conn_key_uri:
        raise RuntimeError(
            "ACS_CONNECTION_STRING_KEY_URI must be set to the Key Vault secret URI "
            "for the ACS connection string"
        )

    try:
        parsed = urlparse(conn_key_uri)
        vault_url = f"{parsed.scheme}://{parsed.netloc}"
        path_parts = parsed.path.strip('/').split('/')
        if len(path_parts) < 2 or path_parts[0].lower() != 'secrets':
            raise RuntimeError("ACS_CONNECTION_STRING_KEY_URI must be a valid Key Vault secret URI")
        secret_name = path_parts[1]

        credential = ManagedIdentityCredential()
        client = SecretClient(vault_url=vault_url, credential=credential)

        secret = client.get_secret(secret_name)
        conn_str = secret.value
        logging.info("Fetched ACS connection string from Key Vault secret %s", secret_name)
    except Exception:
        logging.exception("Failed to read ACS connection string from Key Vault URI: %s", conn_key_uri)
        raise

    email_client = EmailClient.from_connection_string(conn_str)

    # Construct ACS Email message payload
    message = {
        "senderAddress": from_address,
        "content": {
            "subject": subject,
            "plainText": None,
            "html": html_body,
        },
        "recipients": {"to": [{"address": to_address}]},
    }

    # Optionally include BCC recipient when configured
    if bcc_address:
        try:
            # Support a comma-separated list of bcc addresses
            bcc_list = [addr.strip() for addr in str(bcc_address).split(',') if addr.strip()]
            if bcc_list:
                message.setdefault('recipients', {})
                message['recipients']['bcc'] = [{"address": a} for a in bcc_list]
        except Exception:
            logging.exception('Invalid BCC address configuration: %s', bcc_address)


    reply_to_addr = os.getenv('ACS_REPLY_TO_ADDRESS')
    if reply_to_addr:
        reply_obj = {"address": reply_to_addr}
        message["replyTo"] = [reply_obj]

    poller = email_client.begin_send(message)
    result = poller.result()
    msg_id = getattr(result, "message_id", None)
    logging.info("ACS send result: %s", msg_id)
    return msg_id


def get_user_display_name(email: str) -> str | None:
    """Try to resolve an Azure AD user display name from an email address using Microsoft Graph.

    Uses the Function App's Managed Identity to obtain a token for Microsoft Graph and
    queries the /users endpoint. Returns displayName when found, otherwise falls back
    to local-part of email address.

    Requirements:
    - The Function App's managed identity must have Microsoft Graph API permission
      'User.Read.All' (application) and an admin must grant consent.
    """
    if not email:
        return None

    try:
        credential = ManagedIdentityCredential()
        token = credential.get_token("https://graph.microsoft.com/.default")
        headers = {
            "Authorization": f"Bearer {token.token}",
            "Accept": "application/json",
        }

        # Try direct user lookup by userPrincipalName (email)
        user_url = f"https://graph.microsoft.com/v1.0/users/{email}"
        r = requests.get(user_url, headers=headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            return data.get("displayName")

        # Fallback: search by mail or userPrincipalName using $filter
        filter_q = f"mail eq '{email}' or userPrincipalName eq '{email}'"
        search_url = (
            "https://graph.microsoft.com/v1.0/users?"
            f"$filter={quote(filter_q)}&$select=displayName"
        )
        r = requests.get(search_url, headers=headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            values = data.get("value", [])
            if values:
                return values[0].get("displayName")
        # Not found
        return None
    except Exception:
        logging.exception("Failed to resolve user display name via Microsoft Graph for %s", email)
        return None


def parse_requester(requester):
    """Parse a Logic App requester field into (display_name, email, source).

    Returns (requester_name, to_address, requester_name_source)
    """
    requester_name = None
    requester_name_source = "unknown"
    to_address = None
    if isinstance(requester, str):
        if '<' in requester and '>' in requester:
            # format: Display Name <email@domain>
            try:
                requester_name = requester.split('<', 1)[0].strip()
                to_address = requester.split('<', 1)[1].split('>', 1)[0].strip()
                requester_name_source = "header"
            except Exception:
                requester_name = None
        elif '@' in requester:
            to_address = requester.strip()
            # Try to resolve display name from Microsoft Graph (preferred)
            try:
                graph_name = get_user_display_name(to_address)
                if graph_name:
                    requester_name = graph_name
                    requester_name_source = "graph"
                else:
                    requester_name = to_address.split('@', 1)[0]
                    requester_name_source = "heuristic"
            except Exception:
                requester_name = to_address
                requester_name_source = "heuristic"
    return requester_name, to_address, requester_name_source


def extract_fields_from_logic_app(payload_json):
    """Extract subject, full HTML body, preview, and requester email from Logic App payload.
    Returns (subject, body_html, body_preview, requester) where any element may be None.
    """
    subj = None
    body_html = None
    body_preview = None
    requester = None
    try:
        body_node = payload_json.get("body", {})
        subj = body_node.get("subject") or payload_json.get("subject")
        # body may contain the full HTML body; bodyPreview is often a short plaintext preview
        body_html = body_node.get("body") or payload_json.get("body")
        body_preview = body_node.get("bodyPreview") or payload_json.get("bodyPreview")
        requester = body_node.get("from")
    except Exception:
        logging.exception("Failed to extract fields from Logic App payload")
    return subj, body_html, body_preview, requester


def _extract_ids_from_text(s: str):
    """Best-effort extract internetMessageId, message-id, and conversationId tokens from a free-form text/HTML string."""
    import re
    if not s or not isinstance(s, str):
        return None, None
    # internetMessageId often appears as <...@...>
    m = re.search(r"<([^>]+@[^>]+)>", s)
    internet_msg = m.group(1) if m else None
    # Message-ID header variants
    m2 = re.search(r"Message-ID:\s*<?([^>\s]+)>?", s, flags=re.IGNORECASE)
    msgid_hdr = m2.group(1) if m2 else None
    # conversationId from Graph looks like a base64-ish token with '=' at end; try a heuristic
    m3 = re.search(r"([A-Za-z0-9_-]{10,}=+)", s)
    conv = m3.group(1) if m3 else None
    return internet_msg or msgid_hdr, conv


def _strip_quoted_reply(s: str, is_html: bool) -> str:
    """Remove common quoted/original-message blocks from an email body.

    Heuristics:
    - For HTML: remove <blockquote>, reply-forward divs (divRplyFwdMsg), and everything after a <hr> that looks like a forwarded block.
    - For plaintext: split at common separators like '-----Original Message-----', 'Begin forwarded message', 'On <date> wrote:', or a 'From:' header block.

    This is heuristic and prefers removing the quoted original content to keep only the user's reply.
    """
    import re

    if not s or not isinstance(s, str):
        return s

    try:
        if is_html:
            text = s
            # Remove blockquote blocks
            text = re.sub(r'(?is)<blockquote.*?>.*?</blockquote>', '', text)
            # Remove common reply/forward wrapper divs (from Outlook/Graph HTML)
            text = re.sub(r'(?is)<div[^>]+id=["\']?divRplyFwdMsg[^>]*>.*?</div>', '', text)
            text = re.sub(r'(?is)<div[^>]+id=["\']?x_divRplyFwdMsg[^>]*>.*?</div>', '', text)
            text = re.sub(r'(?is)<div[^>]+class=["\']?x_divRplyFwdMsg[^>]*>.*?</div>', '', text)
            # Remove everything after a horizontal rule which often precedes quoted content
            text = re.split(r'(?is)<hr[^>]*>', text)[0]
            # Also remove the From:/Sent: forwarded blocks that may be present as paragraphs
            text = re.sub(r'(?is)<p[^>]*>\s*From:.+?</p>', '', text)

            # Convert common block/line tags to newlines so structure is preserved when we strip tags
            text = re.sub(r'(?is)<br\s*/?>', '\n', text)
            text = re.sub(r'(?is)</p\s*>', '\n\n', text)
            text = re.sub(r'(?is)</div\s*>', '\n', text)
            text = re.sub(r'(?is)<li\b[^>]*>', '- ', text)

            # Strip remaining tags
            text = re.sub(r'<[^>]+>', '', text)

            # Unescape HTML entities (e.g., &nbsp;, &amp;) and normalize CRLFs
            try:
                import html as _html
                text = _html.unescape(text)
            except Exception:
                logging.exception("Failed to unescape HTML entities")        
            text = text.replace('\r\n', '\n').replace('\r', '\n')

            # Trim whitespace on each line but preserve blank lines; then collapse excessive blank lines
            lines = [ln.strip() for ln in text.splitlines()]
            text = '\n'.join(lines)
            text = re.sub(r'\n{3,}', '\n\n', text)
            return text.strip()
        else:
            text = s
            # Look for common plaintext separators and take everything before the earliest one
            separators = [
                r'(?m)^-----Original Message-----',
                r'(?m)^Begin forwarded message:',
                r'(?m)^On .+ wrote:$',
                r'(?m)^From: .+<[^>]+>$',
                r'(?m)^From:\s+.+$',
                r'(?m)^Sent:\s+.+$',
                r'(?m)^Subject:\s+.+$',
            ]
            earliest = None
            for sep in separators:
                m = re.search(sep, text)
                if m:
                    idx = m.start()
                    if earliest is None or idx < earliest:
                        earliest = idx
            if earliest is not None:
                text = text[:earliest]
            # Remove signature delimiter -- if present
            text = re.split(r'(?m)^--\s*$', text)[0]
            # Normalize whitespace
            text = re.sub(r'\n{3,}', '\n\n', text)
            return text.strip()
    except Exception:
        # On failure return original
        logging.exception('Failed to strip quoted reply')
        return s


def extract_issue_number_from_text(s: str):
    """Return an issue number if a GitHub issue URL or encoded URL is found in text/html."""
    import re
    if not s or not isinstance(s, str):
        return None
    # Search for straightforward URLs like /owner/repo/issues/123
    m = re.search(r"/issues/(?P<n>\d+)", s)
    if m:
        return m.group('n')
    # Search for urlencoded forms like issues%2F123
    m2 = re.search(r"issues%2F(?P<n>\d+)", s)
    if m2:
        return m2.group('n')
    # As a last resort search for 'issues' followed by digits anywhere
    m3 = re.search(r"issues[^0-9]{0,8}(?P<n>\d{1,6})", s)
    if m3:
        return m3.group('n')
    return None


def main(req: func.HttpRequest) -> func.HttpResponse:
    logging.info("CreateIssueFunction triggered")
    try:
        payload = req.get_json()
    except ValueError:
        return func.HttpResponse("Invalid JSON", status_code=400)

    subject, body_html, body_preview, requester = extract_fields_from_logic_app(payload)
    if not subject or not (body_html or body_preview) or not requester:
        return func.HttpResponse("Missing required email fields", status_code=400)

    # Prefer the full HTML body when available so we preserve as much content as possible.
    # Fall back to the shorter plaintext preview only if full body is not present.
    raw_body = body_html if body_html else body_preview
    # Keep an untouched copy of the original raw body for heuristics (issue URL extraction)
    original_raw_body = raw_body if isinstance(raw_body, str) else None
    # Strip common HTML tags and inline <style> blocks to keep issue body clean
    try:
        import re

        # Remove style blocks but keep other content
        STYLE_RE = r"<style[\s\S]*?>[\s\S]*?<\/style>"
        raw_body = re.sub(STYLE_RE, "", raw_body, flags=re.IGNORECASE)

        # Replace common block-level/line-break tags with newlines so text remains readable
        raw_body = re.sub(r"<br\s*/?>", "\n", raw_body, flags=re.IGNORECASE)
        raw_body = re.sub(r"<\/p\s*>", "\n\n", raw_body, flags=re.IGNORECASE)
        raw_body = re.sub(r"<\/div\s*>", "\n", raw_body, flags=re.IGNORECASE)
        raw_body = re.sub(r"<li\s*>", "- ", raw_body, flags=re.IGNORECASE)

        # Strip remaining tags
        raw_body = re.sub(r"<[^>]+>", "", raw_body)

        # Normalize consecutive newlines to at most two
        raw_body = re.sub(r"\n{2,}", "\n\n", raw_body)
        raw_body = raw_body.strip()
    except Exception:
        logging.exception("Failed to clean up raw body")

    # Strip quoted original message content (HTML or plain text) so replies don't include the full thread
    try:
        is_html = bool(body_html)
        if isinstance(raw_body, str):
            # Prefer to run the stripper against the original raw body (which may still contain HTML)
            stripper_input = original_raw_body if original_raw_body else raw_body
            cleaned = _strip_quoted_reply(stripper_input, is_html=is_html)
            # cleaned is plain text; use it as the sanitized raw_body
            raw_body = cleaned
    except Exception:
        logging.exception('Failed to strip quoted reply from body; proceeding with original body')

    # Build issue body including requester (use sanitized plain text)
    issue_body_main = raw_body if isinstance(raw_body, str) else json.dumps(raw_body)

    # Parse requester once and reuse the parsed values
    requester_name, to_address, requester_name_source = parse_requester(requester)

    # Build the From: header for the issue using the display name when available
    if to_address and requester_name:
        issue_body = f"From: {requester_name} ({to_address})\n\n" + issue_body_main
    elif to_address:
        issue_body = f"From: {to_address}\n\n" + issue_body_main
    else:
        issue_body = f"From: {requester}\n\n" + issue_body_main

    # Attach the original HTML body in a collapsible section so the full content is preserved
    # without cluttering the top of the issue. This helps when the HTML contains useful
    # structure, signatures, or inline images (as HTML). Use a fenced code block to avoid
    # accidental rendering; GitHub will still display the HTML source when expanded.
    if body_html:
        # Limit the original HTML included to a reasonable size to avoid extremely large API payloads.
        max_html_include = 200_000  # ~200 KB
        html_to_include = body_html[:max_html_include]
        if len(body_html) > max_html_include:
            html_to_include += "\n\n...original HTML truncated due to size..."

    # GitHub config from environment variables
    app_id = os.getenv("GITHUB_APP_ID")
    installation_id = os.getenv("GITHUB_INSTALLATION_ID")
    repo_owner = os.getenv("REPO_OWNER")
    repo_name = os.getenv("REPO_NAME")

    if not app_id or not installation_id or not repo_owner or not repo_name:
        return func.HttpResponse("GitHub app configuration missing", status_code=500)

    # Reply handling: if this email belongs to an existing conversation, post as a comment
    try:
        mapping_table = os.environ.get('MAPPING_TABLE', 'EmailIssueMapping')
        processed_table = os.environ.get('PROCESSED_TABLE', 'ProcessedMessageIds')
        # If ALLOW_CREATE_ON_MAPPING_FAILURE is set to 'false' (case-insensitive) then
        # do not create new GitHub issues when mapping table operations have failed.
        allow_create_on_mapping_failure = os.environ.get('ALLOW_CREATE_ON_MAPPING_FAILURE', 'true').lower() != 'false'
        partition_key = repo_owner
        # Log top-level keys and body keys to help debug where Logic App places fields
        try:
            logging.info("Payload keys: %s", list(payload.keys()))
            if isinstance(payload.get('body'), dict):
                logging.info("Payload.body keys: %s", list(payload.get('body').keys()))
        except Exception:
            logging.exception("Failed to log payload keys")

        # conversationId may be provided at different keys depending on Logic App
        conversation_id = (
            payload.get('conversationId')
            or payload.get('conversationID')
            or payload.get('headers', {}).get('conversationId')
            or (payload.get('body') or {}).get('conversationId')
            or (payload.get('body') or {}).get('conversationID')
        )

        # Try multiple fields that Logic Apps / Microsoft Graph may provide for message id
        incoming_msgid = (
            payload.get('messageId')
            or payload.get('internetMessageId')
            or payload.get('id')
            or payload.get('headers', {}).get('Message-ID')
            or payload.get('headers', {}).get('message-id')
            or (payload.get('body') or {}).get('internetMessageId')
            or (payload.get('body') or {}).get('messageId')
            or (payload.get('body') or {}).get('id')
        )
        # Normalize by stripping surrounding angle-brackets which Graph often includes
        if isinstance(incoming_msgid, str):
            raw_incoming = incoming_msgid
            incoming_msgid = incoming_msgid.strip()
            if incoming_msgid.startswith('<') and incoming_msgid.endswith('>'):
                incoming_msgid = incoming_msgid[1:-1].strip()
            logging.info("Incoming message id raw=%s normalized=%s", raw_incoming, incoming_msgid)
        logging.info("Reply handling: conversation_id=%s incoming_msgid=%s", conversation_id, incoming_msgid)

        # Extra heuristic: if this is a reply to an automated notification (notify_requester.py)
        # the issue URL is often included in the email body. Try to extract the issue number and
        # post directly to that issue if found.
        issue_number_from_body = None
        try:
            # Prefer the untouched original raw body (before stripping) when looking for the issue URL
            issue_text_for_extraction = original_raw_body or (raw_body if isinstance(raw_body, str) else issue_body_main)
            issue_number_from_body = extract_issue_number_from_text(issue_text_for_extraction)
            if issue_number_from_body:
                logging.info("Found explicit issue number in body: %s", issue_number_from_body)
                # Post directly to the issue and update mapping by conversation if available
                try:
                    private_key = load_github_app_private_key()
                    app_jwt = make_jwt(app_id, private_key)
                    inst_token = get_installation_token(app_jwt, installation_id)

                    post_comment_to_github(inst_token, repo_owner, repo_name, issue_number_from_body, issue_body_main)
                    logging.info("Posted reply as comment to %s/%s#%s (found by issue URL in body)", repo_owner, repo_name, issue_number_from_body)
                    # Persist mapping by conversationId so future replies map directly
                    if conversation_id:
                        try:
                            table_helpers.save_mapping(mapping_table, partition_key, conversation_id, repo_owner, repo_name, int(issue_number_from_body), to_address, message_id=incoming_msgid)
                        except Exception:
                            logging.exception("Failed persisting conversation->issue mapping after posting by explicit issue URL (non-fatal)")
                    return func.HttpResponse(json.dumps({"action": "commented_explicit_body", "issue_number": issue_number_from_body}), status_code=200, mimetype="application/json")
                except Exception:
                    logging.exception("Failed to post comment using explicit issue number found in body")
        except Exception:
            logging.exception("Issue number extraction from body failed")

        # Fallback: if the Logic App placed ids inside the HTML body text rather than top-level fields,
        # try a best-effort extraction from the raw_body text we parsed earlier.
        try:
            if (not conversation_id or not incoming_msgid) and isinstance(raw_body, str):
                found_msg, found_conv = _extract_ids_from_text(raw_body)
                if not incoming_msgid and found_msg:
                    incoming_msgid = found_msg
                    logging.info("Fallback extracted incoming_msgid from body: %s", incoming_msgid)
                if not conversation_id and found_conv:
                    conversation_id = found_conv
                    logging.info("Fallback extracted conversation_id from body: %s", conversation_id)
        except Exception:
            logging.exception("Fallback id extraction from body failed")

        # Idempotency: if we have an incoming message-id, insert it into processed table first.
        # If it already exists, the message was processed previously and we should skip.
        processed_inserted = False
        if incoming_msgid:
            try:
                newly = table_helpers.insert_processed_message(processed_table, partition_key, incoming_msgid)
                if not newly:
                    logging.info("Incoming message %s already processed; skipping", incoming_msgid)
                    return func.HttpResponse(json.dumps({"action": "already_processed", "message_id": incoming_msgid}), status_code=200, mimetype="application/json")
                processed_inserted = True
            except Exception:
                logging.exception("Failed to record processed message id (non-fatal)")

        # 1) Try conversationId mapping lookup
        mapping = None
        if conversation_id:
            mapping = table_helpers.lookup_mapping(mapping_table, partition_key, conversation_id)
            if mapping:
                # create installation token and post comment
                try:
                    private_key = load_github_app_private_key()
                    app_jwt = make_jwt(app_id, private_key)
                    inst_token = get_installation_token(app_jwt, installation_id)

                    owner = mapping.get('repo_owner') or repo_owner
                    repo = mapping.get('repo_name') or repo_name
                    issue_number = mapping.get('issue_number')

                    post_comment_to_github(inst_token, owner, repo, issue_number, issue_body_main)
                    logging.info("Posted reply as comment to %s/%s#%s", owner, repo, issue_number)
                    # update mapping last_activity
                    try:
                        table_helpers.save_mapping(mapping_table, partition_key, conversation_id, owner, repo, int(issue_number), to_address, message_id=incoming_msgid)
                    except Exception:
                        logging.exception("Failed updating mapping last_activity (non-fatal)")
                    return func.HttpResponse(json.dumps({"action": "commented", "issue_number": issue_number}), status_code=200, mimetype="application/json")
                except Exception:
                    logging.exception("Failed to post comment to GitHub via conversation mapping")
                    # Compensation: if we inserted a processed marker earlier, remove it so retries can reprocess
                    try:
                        if processed_inserted and incoming_msgid:
                            table_helpers.delete_processed_message(processed_table, partition_key, incoming_msgid)
                            logging.info("Deleted processed marker for %s after failed comment post", incoming_msgid)
                    except Exception:
                        logging.exception("Failed to delete processed marker during compensation")

        # 1b) If not found by conversationId, try lookup by incoming message-id (some Logic Apps provide messageId instead)
        if not mapping and incoming_msgid:
            try:
                mapping = table_helpers.lookup_mapping(mapping_table, partition_key, incoming_msgid)
                if mapping:
                    # post comment using mapping found by message-id
                    try:
                        private_key = load_github_app_private_key()
                        app_jwt = make_jwt(app_id, private_key)
                        inst_token = get_installation_token(app_jwt, installation_id)

                        owner = mapping.get('repo_owner') or repo_owner
                        repo = mapping.get('repo_name') or repo_name
                        issue_number = mapping.get('issue_number')

                        post_comment_to_github(inst_token, owner, repo, issue_number, issue_body_main)
                        logging.info("Posted reply as comment to %s/%s#%s (found by message-id)", owner, repo, issue_number)
                        # update mapping last_activity
                        try:
                            table_helpers.save_mapping(mapping_table, partition_key, incoming_msgid, owner, repo, int(issue_number), to_address, message_id=incoming_msgid)
                        except Exception:
                            logging.exception("Failed updating mapping last_activity (non-fatal)")
                        return func.HttpResponse(json.dumps({"action": "commented", "issue_number": issue_number}), status_code=200, mimetype="application/json")
                    except Exception:
                        logging.exception("Failed to post comment to GitHub via message-id mapping")
                        try:
                            if processed_inserted and incoming_msgid:
                                table_helpers.delete_processed_message(processed_table, partition_key, incoming_msgid)
                                logging.info("Deleted processed marker for %s after failed comment post", incoming_msgid)
                        except Exception:
                            logging.exception("Failed to delete processed marker during compensation")
            except Exception:
                logging.exception("Error looking up mapping by incoming message-id %s", incoming_msgid)

        # 2) Fallback: check for explicit issue URL in body and post comment
        try:
            import re

            ISSUE_URL_RE = r"https://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>\d+)"
            m = re.search(ISSUE_URL_RE, issue_body_main)
            if m:
                owner = m.group('owner')
                repo = m.group('repo')
                number = m.group('number')
                try:
                    private_key = load_github_app_private_key()
                    app_jwt = make_jwt(app_id, private_key)
                    inst_token = get_installation_token(app_jwt, installation_id)
                    post_comment_to_github(inst_token, owner, repo, number, issue_body_main)
                    logging.info("Posted reply as comment to explicit issue URL %s/%s#%s", owner, repo, number)
                    return func.HttpResponse(json.dumps({"action": "commented_explicit", "issue_number": number}), status_code=200, mimetype="application/json")
                except Exception:
                    logging.exception("Failed to post comment to explicit issue URL")
        except Exception:
            logging.exception("Issue URL parsing failed")

        # If no mapping or explicit URL matched, fall through to creating a new issue
    except Exception:
        logging.exception("Reply handling lookup failed; proceeding to create issue unless ALLOW_CREATE_ON_MAPPING_FAILURE=false")
        # If mapping failures occurred and creation is disallowed, return 503 so callers can retry
        if not allow_create_on_mapping_failure:
            return func.HttpResponse("Mapping backend failure; refusing to create new issue (ALLOW_CREATE_ON_MAPPING_FAILURE=false)", status_code=503)

    try:
        private_key = load_github_app_private_key()
        app_jwt = make_jwt(app_id, private_key)
        inst_token = get_installation_token(app_jwt, installation_id)
        issue = create_github_issue(inst_token, repo_owner, repo_name, subject, issue_body)
        issue_url = issue.get("html_url")

    # send email back to requester using a dedicated ACS sender address
        # Set environment variable ACS_SENDER_ADDRESS to the sender email (must be a validated ACS sender)
        from_address = os.getenv("ACS_SENDER_ADDRESS")

        # If we don't have a valid to_address, log and skip sending email (can't send without a recipient email)
        if not to_address:
            logging.warning("No valid requester email found (%s). Skipping sending email reply.", requester)
        else:
            # Use the original email subject in the outgoing email subject line
            send_subject = f"Your request has been logged - {subject}"
            issue_number = issue.get("number")
            message = "Your ticket has been received successfully. The details of your ticket are shown below."
            logo_url = os.getenv("EMAIL_LOGO_URL")

            email_body = f"""
<html>
  <head>
    <meta charset="utf-8">
    <style>
      body {{font-family: Arial, Helvetica, sans-serif; background-color: #A0AEB3; margin:0; padding:20px}}
      .card {{max-width:600px; margin:0 auto; background:white; border-radius:6px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.08)}}
      .header {{padding:28px 24px; text-align:center;}}
      .badge {{width:64px; height:64px; display:inline-block; background:transparent; border-radius:8px; line-height:64px;}}
      .content {{padding:24px}}
      .meta {{background:#fafafa; border-radius:6px; padding:12px; margin:16px 0}}
      .row {{display:flex; justify-content:space-between; padding:6px 0}}
      .btn {{display:inline-block; background:#06a6f2; color:white; padding:12px 20px; border-radius:6px; text-decoration:none}}
    </style>
  </head>
  <body>
    <div class="card">
      <div class="header">
        <div class="badge"><img src="{logo_url}" alt="Organization Logo" width="64" height="64" style="display:block;margin:0 auto;border:0;background:transparent;"/></div>
        <h3>Your ticket <strong>#{issue_number}</strong> has been opened</h3>
      </div>
      <div class="content">
        <p><strong>Hello {requester_name},</strong></p>
        <p>{message}</p>
                <div class="meta">
                    <table role="presentation" style="width:100%;border-collapse:collapse;border:1px solid #ddd;background:#fff;margin-top:6px;">
                        <tr>
                            <th style="width:30%;background:#f5f7f8;font-weight:600;border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;">Subject</th>
                            <td style="border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;"><b>{subject}</b></td>
                        </tr>
                        <tr>
                            <th style="width:30%;background:#f5f7f8;font-weight:600;border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;">Request #</th>
                            <td style="border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;"><b>{issue_number}</b></td>
                        </tr>
                    </table>
                </div>
        <p style=\"text-align:center;\">To add a comment, reply to this email or visit the ticket link below.</p>
        <div style="text-align:center; margin-top:12px;">
          <a class="btn" href="{issue_url}" style="display:inline-block;">View Ticket</a>
        </div>
      </div>
    </div>
  </body>
</html>
"""

            # Ensure we have an ACS sender address configured
            if not from_address:
                logging.warning("ACS_SENDER_ADDRESS not configured; skipping sending reply to %s", to_address)
            else:
                # send and log via Azure Communication Services
                    try:
                        # Read BCC address from environment if present
                        bcc_address = os.getenv('BCC_EMAIL_ADDRESS')
                        msg_id = send_email_via_acs(from_address, to_address, bcc_address, send_subject, email_body)
                        logging.info("Sent reply email to %s via ACS, message id: %s", to_address, msg_id)
                    except Exception:
                        logging.exception("Failed sending reply email via ACS to %s", to_address)

        # Persist conversationId / messageId -> issue mapping for reply-to-comment linking
        try:
            mapping_table = os.environ.get('MAPPING_TABLE', 'EmailIssueMapping')
            partition_key = os.getenv('REPO_OWNER') or repo_owner
            # Save mapping by conversation id when present
            if conversation_id:
                try:
                    table_helpers.save_mapping(mapping_table, partition_key, conversation_id, repo_owner, repo_name, issue.get('number'), to_address, message_id=None)
                except Exception:
                    logging.exception('Failed to persist mapping by conversationId (non-fatal)')
            # Also save mapping by incoming message-id when present (helps Logic Apps that provide messageId)
            if incoming_msgid:
                try:
                    table_helpers.save_mapping(mapping_table, partition_key, incoming_msgid, repo_owner, repo_name, issue.get('number'), to_address, message_id=incoming_msgid)
                except Exception:
                    logging.exception('Failed to persist mapping by message-id (non-fatal)')
            # If neither id is available, persist a table row keyed by the issue number so you can inspect the table
            if not conversation_id and not incoming_msgid:
                try:
                    artificial_key = f"issue-{issue.get('number')}"
                    table_helpers.save_mapping(mapping_table, partition_key, artificial_key, repo_owner, repo_name, issue.get('number'), to_address, message_id=None)
                    logging.info('Persisted fallback mapping row for issue %s', issue.get('number'))
                except Exception:
                    logging.exception('Failed to persist fallback issue mapping (non-fatal)')
        except Exception:
            logging.exception('Failed to persist conversation->issue mapping (non-fatal)')

        return func.HttpResponse(json.dumps({
            "issue_url": issue_url,
            "requester_name": requester_name,
            "requester_name_source": requester_name_source
        }), status_code=200, mimetype="application/json")
    except Exception as e:
        logging.exception("Error creating issue or sending email")
        return func.HttpResponse(str(e), status_code=500)
