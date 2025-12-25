#!/usr/bin/env python3
"""Create a GitHub App installation token and write it to GITHUB_OUTPUT.

Reads env vars: GH_APP_PVT_KEY, GH_APP_ID, GH_INSTALLATION_ID
Writes: token=<installation_token> to the file referenced by GITHUB_OUTPUT
"""
import os
import time

try:
    import jwt
    import requests
except Exception as exc:
    raise SystemExit(f"Missing dependency: {exc}")


def main():
    pk = os.environ.get('GH_APP_PVT_KEY')
    if not pk:
        raise SystemExit('GH_APP_PVT_KEY is required')

    # Normalize escaped newlines and remove stray carriage returns
    pk = pk.replace('\\r', '').replace('\\n', '\n')
    pk = pk.replace('\r', '')

    app_id = os.environ.get('GH_APP_ID')
    inst_id = os.environ.get('GH_INSTALLATION_ID')
    if not app_id or not inst_id:
        raise SystemExit('GH_APP_ID and GH_INSTALLATION_ID are required')

    now = int(time.time())
    payload = {'iat': now - 60, 'exp': now + (9 * 60), 'iss': int(app_id)}
    jwt_token = jwt.encode(payload, pk, algorithm='RS256')

    url = f'https://api.github.com/app/installations/{inst_id}/access_tokens'
    headers = {'Authorization': f'Bearer {jwt_token}', 'Accept': 'application/vnd.github+json'}
    r = requests.post(url, headers=headers, timeout=15)
    r.raise_for_status()
    out = r.json()

    token = out.get('token')
    if not token:
        raise SystemExit('Did not receive token from GitHub')

    gout = os.environ.get('GITHUB_OUTPUT')
    if gout:
        with open(gout, 'a') as f:
            f.write(f"token={token}\n")
    else:
        # Fallback for local testing
        print(f"token={token}")


if __name__ == '__main__':
    main()
