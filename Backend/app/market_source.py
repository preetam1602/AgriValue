"""Bounded, credential-safe client for the official OGD AGMARKNET resource."""
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import random
import time

import httpx
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .clock import utcnow

PROVIDER = 'datagov_agmarknet'
RESOURCE_ID = '9ef84268-d588-465a-a308-a864a43d0070'
ENDPOINT = 'https://api.data.gov.in/resource/' + RESOURCE_ID
CATALOG = 'https://data.gov.in/catalog/current-daily-price-various-commodities-various-markets-mandi'


class CollectorSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_prefix='MARKET_', extra='ignore')
    api_key: SecretStr | None = None
    page_size: int = Field(default=100, ge=1, le=1000)
    max_requests: int = Field(default=100, ge=1, le=10000)
    max_records: int = Field(default=10000, ge=1, le=100000)
    max_attempts: int = Field(default=5, ge=1, le=10)
    min_interval_seconds: float = Field(default=1, ge=0.1, le=3600)
    timeout_seconds: float = Field(default=30, ge=1, le=120)
    max_retry_wait_seconds: float = Field(default=300, ge=1, le=3600)
    max_run_seconds: float = Field(default=1800, ge=30, le=86400)
    collect_hour_ist: int = Field(default=20, ge=0, le=23)
    collect_minute_ist: int = Field(default=30, ge=0, le=59)


class CollectionError(Exception):
    """Only stable codes: never include HTTP exception strings, URLs or bodies."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass
class FetchStats:
    requests: int = 0
    retries: int = 0
    pages: int = 0
    rows_fetched: int = 0
    expected_total: int | None = None
    page_log: list = field(default_factory=list)
    retry_not_before: object = None


def retry_delay(value, now):
    if not value:
        return None
    try:
        delay = float(value)
        return max(0, delay) if math.isfinite(delay) else None
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0, (parsed.astimezone(timezone.utc).replace(tzinfo=None) - now).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


class OGDClient:
    def __init__(self, client, config, progress=lambda stats: None, sleep=time.sleep,
                 monotonic=time.monotonic, now=utcnow):
        self.client, self.config, self.progress = client, config, progress
        self.sleep, self.monotonic, self.now = sleep, monotonic, now
        self.stats = FetchStats()
        self.started = monotonic()
        self.last_request = None

    def wait(self, delay):
        if self.monotonic() - self.started + delay >= self.config.max_run_seconds:
            raise CollectionError('run_time_budget_exceeded')
        if delay > 0:
            self.sleep(delay)

    def request(self, offset):
        cfg = self.config
        for attempt in range(cfg.max_attempts):
            if self.stats.requests >= cfg.max_requests:
                raise CollectionError('request_budget_exceeded')
            self.wait(max(0, cfg.min_interval_seconds - (self.monotonic() - self.last_request))
                      if self.last_request is not None else 0)
            self.stats.requests += 1
            if attempt:
                self.stats.retries += 1
            self.progress(self.stats)
            self.last_request = self.monotonic()
            # httpx logs full request URLs at INFO; disable its request logging only
            # during this call and restore the caller's logger state afterwards.
            logger = logging.getLogger('httpx')
            disabled = logger.disabled
            logger.disabled = True
            try:
                response = self.client.get(ENDPOINT, params={
                    'api-key': cfg.api_key.get_secret_value(), 'format': 'json',
                    'filters[state]': 'Karnataka', 'limit': cfg.page_size, 'offset': offset,
                }, headers={
                    # Explicit headers succeeded against the live OGD endpoint
                    # where httpx's default request timed out (2026-11-25).
                    'User-Agent': 'AgriValue/1.0',
                    'Accept': 'application/json',
                    'Accept-Encoding': 'identity',
                    'Connection': 'close',
                }, timeout=cfg.timeout_seconds, follow_redirects=False)
            except httpx.TransportError:
                response = None
            finally:
                logger.disabled = disabled
            if response is not None and response.status_code == 200:
                self.wait(0)
                try:
                    # Preserve decimal token text; binary float parsing could silently
                    # alter a price before the NUMERIC precision check sees it.
                    data = response.json(parse_float=str)
                except (ValueError, UnicodeError):
                    raise CollectionError('invalid_json') from None
                if not isinstance(data, dict) or data.get('error'):
                    raise CollectionError('source_payload_error')
                return data
            status = response.status_code if response is not None else None
            if status in (401, 403):
                raise CollectionError('upstream_auth_failed')
            if status is not None and status not in (408, 429, 500, 502, 503, 504):
                raise CollectionError('upstream_http_' + str(status))
            delay = retry_delay(response.headers.get('Retry-After'), self.now()) if response is not None else None
            if delay is None and status == 429:
                delay = min(2 ** attempt + random.uniform(0, 0.25), cfg.max_retry_wait_seconds)
            if delay is not None:
                self.stats.retry_not_before = self.now() + timedelta(seconds=delay)
                self.progress(self.stats)
            if attempt + 1 == cfg.max_attempts:
                raise CollectionError('rate_limited' if status == 429 else 'upstream_retries_exhausted')
            if delay is None:
                delay = min(2 ** attempt + random.uniform(0, 0.25), cfg.max_retry_wait_seconds)
            elif delay > cfg.max_retry_wait_seconds:
                raise CollectionError('retry_deferred')
            self.wait(delay)
        raise CollectionError('upstream_retries_exhausted')

    def fetch(self, output):
        """Write records to disk; commit nothing until the entire traversal validates."""
        offset, total, updated, seen_pages = 0, None, None, set()
        digest = hashlib.sha256()
        while total is None or offset < total:
            data = self.request(offset)
            try:
                current_total = int(data['total'])
                records = data['records']
                count = int(data.get('count', len(records)))
                returned_offset = int(data.get('offset', offset))
            except (ValueError, TypeError, KeyError):
                raise CollectionError('invalid_page_metadata') from None
            if not isinstance(records, list) or count != len(records) or returned_offset != offset:
                raise CollectionError('invalid_page_metadata')
            if current_total <= 0:
                raise CollectionError('empty_snapshot')
            if current_total > self.config.max_records:
                raise CollectionError('record_budget_exceeded')
            marker = data.get('updated')
            if total is None:
                total, updated = current_total, marker
                self.stats.expected_total = total
            elif current_total != total or marker != updated:
                raise CollectionError('snapshot_changed_during_pagination')
            if not records or offset + count > total:
                raise CollectionError('incomplete_pagination')
            page_hash = hashlib.sha256(json.dumps(records, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if page_hash in seen_pages:
                raise CollectionError('repeated_page')
            seen_pages.add(page_hash)
            for record in records:
                required = {'state', 'district', 'market', 'commodity', 'variety', 'arrival_date', 'min_price', 'max_price', 'modal_price'}
                if not isinstance(record, dict) or not required <= record.keys():
                    raise CollectionError('source_schema_changed')
                if any(isinstance(record[k], (dict, list)) for k in record):
                    raise CollectionError('source_schema_changed')
                if str(record['state']).strip().casefold() != 'karnataka':
                    raise CollectionError('state_filter_not_honored')
                line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n'
                output.write(line)
                digest.update(line.encode('utf-8'))
            self.stats.pages += 1
            self.stats.rows_fetched += count
            self.stats.page_log.append(dict(offset=offset, count=count, total=total, sha256=page_hash))
            self.progress(self.stats)
            self.wait(0)
            # Advance by actual count: account-specific page caps can be below limit.
            offset += count
        return digest.hexdigest()
