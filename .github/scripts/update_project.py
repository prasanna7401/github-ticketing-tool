#!/usr/bin/env python3
"""Combined script: add issue to ProjectV2, set Priority single-select and Start date in one run.

Reads env:
 - GITHUB_TOKEN
 - PROJECT_V2_ID
 - FIELD_NAME (Priority field name)
 - URGENT_KEYWORDS (CSV)
 - PRIORITY_EMAILS (CSV)

Writes to GITHUB_OUTPUT: project_id, project_item_id, start_field_id (if found)
"""
import os
import sys
import json
import re
import time
import requests


def exit_with(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def graphql(token, query, variables):
    url = 'https://api.github.com/graphql'
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json'
    }
    resp = requests.post(url, headers=headers, json={'query': query, 'variables': variables}, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if 'errors' in data:
        raise RuntimeError(json.dumps(data['errors']))
    return data.get('data')


def main():
    token = os.environ.get('GITHUB_TOKEN')
    project_id = os.environ.get('PROJECT_V2_ID')
    field_name = os.environ.get('FIELD_NAME', 'Priority')
    critical_words = os.environ.get('CRITICAL_WORDS') or ''
    priority_email = os.environ.get('PRIORITY_EMAILS') or ''

    if not token:
        exit_with('Missing GITHUB_TOKEN')
    if not project_id:
        exit_with('Missing PROJECT_V2_ID')

    # Build regexes
    urgent_keywords = [s.strip() for s in critical_words.split(',') if s.strip()]
    if not urgent_keywords:
        exit_with('CRITICAL_WORDS must contain at least one keyword')
    escaped = [re.escape(k) for k in urgent_keywords]
    urgent_regex = re.compile(r'\b(' + '|'.join(escaped) + r')\b', re.IGNORECASE)

    # PRIORITY_EMAIL is optional; treat missing/empty as empty list (no matches)
    priority_list = [s.strip() for s in priority_email.split(',') if s.strip()]
    if priority_list:
        priority_escaped = [re.escape(e) for e in priority_list]
        priority_regex = re.compile('(' + '|'.join(priority_escaped) + ')', re.IGNORECASE)
    else:
        priority_regex = None

    event_path = os.environ.get('GITHUB_EVENT_PATH')
    if not event_path or not os.path.exists(event_path):
        exit_with('Missing GITHUB_EVENT_PATH')
    with open(event_path, 'r', encoding='utf-8') as fh:
        event = json.load(fh)

    issue = event.get('issue', {})
    title = issue.get('title', '')
    body_text = issue.get('body', '')
    issue_node_id = issue.get('node_id')

    is_urgent = bool(urgent_regex.search(title))
    from_priority_email = bool(priority_regex.search(body_text)) if priority_regex else False
    desired_option = 'P1' if (is_urgent or from_priority_email) else 'P3'

    print(f'Issue #{issue.get("number")} -> desired priority={desired_option}')

    # Query project once to get fields (single-selects & start date) and items
    query = """query($projectId: ID!) {
  node(id: $projectId) {
    __typename
    ... on ProjectV2 {
      id
      fields(first:100) {
        nodes {
          ... on ProjectV2SingleSelectField { id name options { id name } }
          ... on ProjectV2FieldCommon { id name __typename }
        }
      }
      items(first:100) { nodes { id content { __typename ... on Issue { id } } } }
    }
  }
}
"""

    res = graphql(token, query, {'projectId': project_id})
    node = res.get('node') if res else None
    if not node or node.get('__typename') != 'ProjectV2':
        exit_with(f'Project node not found or not a ProjectV2: {project_id}')
    project = node

    fields = project.get('fields', {}).get('nodes', [])

    # find priority single-select field
    single_select_field = None
    for f in fields:
        if f.get('name') == field_name and f.get('options'):
            single_select_field = f
            break
    if not single_select_field:
        exit_with(f"Single-select field '{field_name}' not found in project {project.get('id')}")

    # find option id for desired option
    option = None
    for o in single_select_field.get('options', []):
        if o.get('name') == desired_option:
            option = o
            break
    if not option:
        exit_with(f"Option '{desired_option}' not found for field '{field_name}'")

    # find start date field if present
    start_field = None
    for f in fields:
        if f.get('name') and f.get('name') == 'Start date':
            start_field = f
            break

    # find if issue already in project items
    project_item_id = None
    for item in project.get('items', {}).get('nodes', []):
        content = item.get('content')
        if content and content.get('__typename') == 'Issue' and content.get('id') == issue_node_id:
            project_item_id = item.get('id')
            print(f'Issue already in project: {project_item_id}')
            break

    # add item if missing
    if not project_item_id:
        add_mutation = """mutation($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
    item { id }
  }
}
"""
        add_res = graphql(token, add_mutation, {'projectId': project.get('id'), 'contentId': issue_node_id})
        project_item_id = add_res['addProjectV2ItemById']['item']['id']
        print(f'Added issue to project: {project_item_id}')

    # Update priority single-select
    update_priority_mutation = """mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $fieldId, value: {singleSelectOptionId: $optionId}}) {
    projectV2Item { id }
  }
}
"""
    graphql(token, update_priority_mutation, {'projectId': project.get('id'), 'itemId': project_item_id, 'fieldId': single_select_field.get('id'), 'optionId': option.get('id')})
    print(f"Set '{field_name}' to '{desired_option}' for project item {project_item_id}")

    # Update start date if field exists
    if start_field:
        issue_created_at = issue.get('created_at') or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        date_value = {'date': issue_created_at}
        update_date_mutation = """mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $value: ProjectV2FieldValue!) {
  updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $fieldId, value: $value}) {
    projectV2Item { id }
  }
}
"""
        graphql(token, update_date_mutation, {'projectId': project.get('id'), 'itemId': project_item_id, 'fieldId': start_field.get('id'), 'value': date_value})
        print(f"Set 'Start date' to '{issue_created_at}' for project item {project_item_id}")

    # write outputs
    gout = os.environ.get('GITHUB_OUTPUT')
    if gout:
        with open(gout, 'a') as f:
            f.write(f"project_id={project.get('id')}\n")
            f.write(f"project_item_id={project_item_id}\n")
            if start_field:
                f.write(f"start_field_id={start_field.get('id')}\n")
    else:
        print(f"PROJECT_ID={project.get('id')}")
        print(f"PROJECT_ITEM_ID={project_item_id}")
        if start_field:
            print(f"START_FIELD_ID={start_field.get('id')}")


if __name__ == '__main__':
    main()
