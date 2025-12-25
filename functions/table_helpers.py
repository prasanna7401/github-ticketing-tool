from datetime import datetime, timedelta, timezone
import os
import logging
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableServiceClient
from azure.identity import DefaultAzureCredential


def _normalize_id(x: str) -> str:
    if not x:
        return ''
    return x.strip().lower()


def _get_table_service():
    ticket_storage_account = os.environ.get('TICKET_STORAGE_ACCOUNT_NAME')
    if not ticket_storage_account:
        raise RuntimeError('TICKET_STORAGE_ACCOUNT_NAME must be set to use Managed Identity authentication for Table Storage')
    cred = DefaultAzureCredential()
    endpoint = f"https://{ticket_storage_account}.table.core.windows.net"
    logging.info("TableServiceClient endpoint=%s", endpoint)
    try:
        svc = TableServiceClient(endpoint=endpoint, credential=cred)
        return svc
    except Exception:
        logging.exception("Failed to create TableServiceClient for endpoint %s", endpoint)
        raise


def get_table_client(table_name: str):
    svc = _get_table_service()
    # ensure table exists; create_table is idempotent when handling ResourceExistsError
    try:
        svc.create_table(table_name)
        logging.info("Ensured table exists: %s", table_name)
    except ResourceExistsError:
        logging.info("Table %s already exists", table_name)  
    return svc.get_table_client(table_name)


def save_mapping(table_name: str, partition_key: str, conversation_id: str,
                 owner: str, repo: str, issue_number: int, requester_email: str,
                 message_id: str = None):
    client = get_table_client(table_name)
    entity = {
        'PartitionKey': partition_key,
        'RowKey': _normalize_id(conversation_id),
        'issue_number': str(issue_number),
        'repo_owner': owner,
        'repo_name': repo,
        'requester_email': requester_email,
        'message_id': message_id or '',
        'created_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'last_activity': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    }
    try:
        client.create_entity(entity=entity)
        logging.info("Saved mapping conversation=%s -> %s/%s#%s", conversation_id, owner, repo, issue_number)
        return True
    except ResourceExistsError:
        try:
            client.update_entity({'PartitionKey': partition_key, 'RowKey': _normalize_id(conversation_id), 'last_activity': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}, mode='MERGE')
            logging.info("Updated mapping last_activity for conversation=%s", conversation_id)
        except Exception:
            logging.exception("Failed to update last_activity for conversation=%s", conversation_id)
        return False


def lookup_mapping(table_name: str, partition_key: str, conversation_id: str):
    client = get_table_client(table_name)
    try:
        ent = client.get_entity(partition_key, _normalize_id(conversation_id))
        logging.info("Found mapping for conversation=%s", conversation_id)
        return ent
    except ResourceNotFoundError:
        logging.info("No mapping found for conversation=%s", conversation_id)
        return None
    except Exception:
        logging.exception("Error looking up mapping for conversation=%s", conversation_id)
        raise


def insert_processed_message(table_name: str, partition_key: str, incoming_msgid: str):
    client = get_table_client(table_name)
    retention_days = int(os.environ.get('RETENTION_DAYS', '7'))
    expires_at = (datetime.now(timezone.utc) + timedelta(days=retention_days)).isoformat().replace('+00:00', 'Z')
    entity = {
        'PartitionKey': partition_key,
        'RowKey': _normalize_id(incoming_msgid),
        'processed_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'expires_at': expires_at,
    }
    try:
        client.create_entity(entity=entity)
        logging.info("Inserted processed message id=%s", incoming_msgid)
        return True
    except ResourceExistsError:
        logging.info("Processed message id already exists=%s", incoming_msgid)
        return False
    except Exception:
        logging.exception("Error inserting processed message id=%s", incoming_msgid)
        raise


def delete_processed_message(table_name: str, partition_key: str, incoming_msgid: str):
    """Delete a processed message id row. Returns True if deleted, False if not found or error."""
    client = get_table_client(table_name)
    try:
        client.delete_entity(partition_key, _normalize_id(incoming_msgid))
        return True
    except ResourceNotFoundError:
        return False
    except Exception:
        logging.exception("Error deleting processed message id=%s", incoming_msgid)
        return False
