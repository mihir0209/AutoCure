"""Optional HTTP replay against a service supplied by the caller."""

import asyncio
from collections import Counter
import json
from time import monotonic
from typing import Optional

import aiohttp

from utils.models import (
    APIReplicationRequest, APIReplicationResult, DetectedError, ErrorReplicationSummary,
    ReplicationResult,
)


class ErrorReplicator:
    """Try at most five distinct requests, including the original input."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 10):
        self.base_url = base_url
        self.timeout = timeout
        self.session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()
            self.session = None

    async def replicate_error(
        self, error: DetectedError, base_url: Optional[str] = None,
    ) -> ErrorReplicationSummary:
        base_url = base_url or self.base_url
        if error.is_autocure_try or not base_url or not error.api_endpoint:
            return ErrorReplicationSummary(error=error, error_id=error.error_id)
        if not error.api_endpoint.startswith('/') or error.api_endpoint.startswith('//'):
            raise ValueError('Replay requires a service-relative endpoint')

        requests = self._generate_replication_requests(error, base_url)
        if self.session:
            results = await self._execute_requests(self.session, requests, error)
        else:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
                results = await self._execute_requests(session, requests, error)

        counts = Counter(r.result for r in results)
        matches = counts[ReplicationResult.SAME_ERROR]
        return ErrorReplicationSummary(
            error_id=error.error_id, error=error, results=results,
            total_attempts=len(results), same_error_count=matches,
            different_error_count=counts[ReplicationResult.DIFFERENT_ERROR],
            no_error_count=counts[ReplicationResult.NO_ERROR],
            timeout_count=counts[ReplicationResult.TIMEOUT],
            failed_count=counts[ReplicationResult.REQUEST_FAILED],
            is_reproducible=matches > 0, reproduction_rate=matches / len(results) if results else 0,
            error_patterns=[f'Matched {r.request.variation_type}' for r in results if r.error_reproduced],
        )

    @staticmethod
    def _variations(payload: dict):
        yield 'original', payload.copy()
        yield 'null_values', dict.fromkeys(payload)
        yield 'empty_strings', {k: '' if isinstance(v, str) else v for k, v in payload.items()}
        yield 'empty_arrays', {k: [] if isinstance(v, list) else v for k, v in payload.items()}
        yield 'type_mismatch', {k: 0 if isinstance(v, str) else json.dumps(v) for k, v in payload.items()}
        yield 'missing_fields', {k: payload[k] for k in list(payload)[1::2]}
        yield 'extra_fields', {**payload, '__unexpected_field': 'test'}
        yield 'boundary_values', {k: 0 if type(v) in (int, float) else v for k, v in payload.items()}

    def _generate_replication_requests(self, error: DetectedError, base_url: str) -> list[APIReplicationRequest]:
        original = error.payload if error.payload is not None else error.original_payload or {}
        method = (error.http_method or 'GET').upper()
        if method not in ('GET', 'DELETE', 'POST', 'PUT', 'PATCH'):
            raise ValueError('Unsupported replay method')
        requests, seen = [], set()
        for variation, payload in self._variations(original):
            payload['autocure-try'] = True
            if method in ('GET', 'DELETE'):
                payload = {k: v if isinstance(v, str) else json.dumps(v) for k, v in payload.items()}
            key = json.dumps(payload, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            requests.append(APIReplicationRequest(
                url=f"{base_url.rstrip('/')}{error.api_endpoint}", endpoint=error.api_endpoint,
                method=method, payload=payload, original_payload=original, modified_payload=payload,
                headers={'autocure-try': 'true'}, variation_type=variation,
            ))
            if len(requests) == 5 or method == 'DELETE':
                break
        return requests

    async def _execute_requests(self, session, requests, error):
        results = []
        for request in requests:
            if results:
                await asyncio.sleep(0.1)
            results.append(await self._execute_single_request(session, request, error))
        return results

    async def _execute_single_request(
        self, session: aiohttp.ClientSession, request: APIReplicationRequest, error: DetectedError,
    ) -> APIReplicationResult:
        start = monotonic()
        attempt = APIReplicationResult(request=request, result=ReplicationResult.REQUEST_FAILED)
        data = {'params' if request.method in ('GET', 'DELETE') else 'json': request.payload}
        try:
            async with session.request(request.method, request.url, headers=request.headers,
                                       allow_redirects=False, **data) as response:
                attempt.status_code = attempt.response_status = response.status
                body = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    body.extend(chunk)
                    if len(body) > 5000:
                        break
                attempt.response_body = body[:5000].decode('utf-8', errors='replace')
                if 200 <= response.status < 300:
                    attempt.success = True
                    attempt.result = ReplicationResult.NO_ERROR
                elif response.status >= 400:
                    attempt.result = ReplicationResult.DIFFERENT_ERROR
                    if len(body) <= 5000 and self._matches_error(error, attempt):
                        attempt.error_reproduced = True
                        attempt.error_message = attempt.response_body
                        attempt.result = ReplicationResult.SAME_ERROR
        except asyncio.TimeoutError:
            attempt.result = ReplicationResult.TIMEOUT
            attempt.error_message = 'Request timed out'
        except (aiohttp.ClientError, OSError, TypeError, ValueError) as exc:
            attempt.error_message = f'Request failed ({type(exc).__name__})'
        attempt.response_time_ms = (monotonic() - start) * 1000
        return attempt

    @staticmethod
    def _matches_error(error: DetectedError, response: APIReplicationResult) -> bool:
        """Require the original exception type and detail, plus status when known."""
        expected_status = error.raw_log.response_status if error.raw_log else None
        if expected_status and response.status_code != expected_status:
            return False
        if error.error_type in ('', 'UnknownError'):
            return False
        prefix = f'{error.error_type}:'
        message = error.message.strip()
        for line in reversed((error.stack_trace or '').splitlines()):
            if line.strip().startswith(prefix):
                message = line.strip()
                break
        detail = message.removeprefix(prefix).strip()
        if not detail:
            return False
        body = response.response_body.strip()
        try:
            parsed = json.loads(body)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            body = parsed.get('detail', parsed.get('message'))
            if 'error_type' in parsed:
                return parsed['error_type'] == error.error_type and body == detail
        return body == f'{prefix} {detail}'


_replicator: Optional[ErrorReplicator] = None


def get_error_replicator() -> ErrorReplicator:
    global _replicator
    if _replicator is None:
        _replicator = ErrorReplicator()
    return _replicator
