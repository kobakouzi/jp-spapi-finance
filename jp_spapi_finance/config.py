"""Credential and path settings.

Credentials are read from environment variables first, then from a `.env`
file in the current working directory. Values are never logged or stored.
"""
import json
import os
from pathlib import Path

KEYS = ('LWA_CLIENT_ID', 'LWA_CLIENT_SECRET', 'SP_API_REFRESH_TOKEN')


def load_credentials(env_file='.env'):
    values = {}
    path = Path(env_file)
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                values[key.strip()] = value.strip().strip('"\'')
    for key in KEYS:
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def data_dir(root):
    """Private working directory for the SQLite DB, raw documents and state."""
    return Path(os.environ.get('SPAPI_FINANCE_HOME') or Path(root) / '.spapi_finance')


def db_path(root):
    return data_dir(root) / 'finance.sqlite3'


def webhook_url():
    """Optional Discord-compatible webhook for weekly alerts."""
    url = os.environ.get('SPAPI_FINANCE_WEBHOOK_URL')
    if url:
        return url.strip()
    return (Path.home() / '.config/jp-spapi-finance/webhook_url').read_text().strip()


SAMPLE_TARGET = {'asin': 'B0EXAMPLE1', 'skus': ['SAMPLE-SKU-0001', 'SAMPLE-SKU-0002'],
                 'fnskus': ['X000EXAMPL']}


def load_target(path='target.json'):
    """Optional per-ASIN focus for reconciliation; falls back to a sample."""
    p = Path(os.environ.get('SPAPI_FINANCE_TARGET') or path)
    if p.exists():
        return json.loads(p.read_text(encoding='utf-8'))
    return SAMPLE_TARGET
