import os
import logging
from datetime import datetime, timedelta

import azure.functions as func
from azure.identity import DefaultAzureCredential
from azure.data.tables import TableServiceClient
from azure.core.exceptions import ResourceExistsError


def _get_table_client(table_name: str):
    ticket_storage_account = os.environ.get('TICKET_STORAGE_ACCOUNT_NAME')
    if not ticket_storage_account:
        raise RuntimeError('TICKET_STORAGE_ACCOUNT_NAME must be set to use Managed Identity authentication for Table Storage')
    cred = DefaultAzureCredential()
    endpoint = f"https://{ticket_storage_account}.table.core.windows.net"
    svc = TableServiceClient(endpoint=endpoint, credential=cred)
    try:
        svc.create_table(table_name)
    except ResourceExistsError:
        logging.info("Table %s already exists", table_name) 
    return svc.get_table_client(table_name)


def main(mytimer: func.TimerRequest) -> None:
    logging.info('CleanupTimerFunction triggered')
    try:
        mapping_table = os.environ.get('MAPPING_TABLE', 'EmailIssueMapping')
        retention_days = int(os.environ.get('RETENTION_DAYS', '7'))
        processed_table = os.environ.get('PROCESSED_TABLE', 'ProcessedMessageIds')

        client = _get_table_client(mapping_table)
        cutoff = datetime.utcnow() - timedelta(days=retention_days)

        deleted = 0
        # Query all entities and delete those older than cutoff
        for ent in client.query_entities():
            created_at = ent.get('created_at')
            if not created_at:
                continue
            try:
                # created_at stored as ISO8601 with trailing Z
                ts = datetime.fromisoformat(created_at.rstrip('Z'))
            except Exception:
                logging.warning('Unable to parse created_at for entity %s/%s', ent.get('PartitionKey'), ent.get('RowKey'))
                continue
            if ts < cutoff:
                try:
                    client.delete_entity(ent['PartitionKey'], ent['RowKey'])
                    deleted += 1
                except Exception:
                    logging.exception('Failed to delete entity %s/%s', ent.get('PartitionKey'), ent.get('RowKey'))

        logging.info('CleanupTimerFunction finished. Deleted %d old mapping rows', deleted)
        # Also cleanup processed message markers from the processed table
        try:
            proc_client = _get_table_client(processed_table)
            proc_deleted = 0
            for ent in proc_client.query_entities():
                expires_at = ent.get('expires_at')
                if not expires_at:
                    continue
                try:
                    ts = datetime.fromisoformat(expires_at.rstrip('Z'))
                except Exception:
                    logging.warning('Unable to parse expires_at for processed entity %s/%s', ent.get('PartitionKey'), ent.get('RowKey'))
                    continue
                if ts < datetime.utcnow():
                    try:
                        proc_client.delete_entity(ent['PartitionKey'], ent['RowKey'])
                        proc_deleted += 1
                    except Exception:
                        logging.exception('Failed to delete processed entity %s/%s', ent.get('PartitionKey'), ent.get('RowKey'))
            logging.info('CleanupTimerFunction finished. Deleted %d old processed rows', proc_deleted)
        except Exception:
            logging.exception('Failed to cleanup processed message table')
    except Exception:
        logging.exception('CleanupTimerFunction failed')
