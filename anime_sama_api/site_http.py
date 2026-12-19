"""Resilient GET helper shared by site resolution and catalogue fetches."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from httpx._client import UseClientDefault

_BACKOFF_DELAYS = (0.5, 1.0, 2.0)


class SiteRequestError(httpx.HTTPError):
    """Raised when a site request keeps failing after all retries."""

    def __init__(self, message: str, *, request: httpx.Request | None = None) -> None:
        super().__init__(message)
        if request is not None:
            self.request = request


def _request_or_none(
    source: httpx.HTTPError | httpx.Response,
) -> httpx.Request | None:
    """Return the attached request, or None when httpx has not set one."""
    try:
        return source.request
    except RuntimeError:
        return None


def error_for_response(response: httpx.Response) -> SiteRequestError:
    """Build the clear error for a returned error or redirect status."""
    request = _request_or_none(response)
    target = f"Request to {request.url}" if request is not None else "Request"
    if response.is_redirect:
        message = (
            f"{target} was redirected (status {response.status_code}) but "
            "redirects were not followed; please try again later."
        )
    else:
        message = (
            f"{target} failed with status {response.status_code}; "
            "please try again later."
        )
    return SiteRequestError(message, request=request)


async def get_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    timeout: float = 10.0,
    attempts: int = 3,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    follow_redirects: bool | UseClientDefault = httpx.USE_CLIENT_DEFAULT,
) -> httpx.Response:
    """GET ``url``, retrying transient failures (timeouts, 5xx) with backoff.

    The backoff delays (0.5 s, 1 s, 2 s) apply between attempts, so the
    default ``attempts=3`` sleeps 0.5 s then 1 s; the 2 s delay only
    applies from the fourth attempt on. ``follow_redirects`` defaults to
    the client's own policy. Returns the response for any status below
    500 so callers keep their own 4xx handling; raises
    :class:`SiteRequestError` once the retries are exhausted.
    """
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}.")
    last_error: httpx.HTTPError | None = None
    last_response: httpx.Response | None = None
    for attempt in range(attempts):
        try:
            response = await client.get(
                url,
                params=params,
                timeout=timeout,
                follow_redirects=follow_redirects,
            )
        except httpx.HTTPError as exc:
            last_error = exc
            last_response = None
        else:
            if response.status_code < 500:
                return response
            last_response = response
            last_error = None
        if attempt < attempts - 1:
            await sleep(_BACKOFF_DELAYS[min(attempt, len(_BACKOFF_DELAYS) - 1)])
    if last_response is not None:
        raise SiteRequestError(
            f"Request to {url} failed with status {last_response.status_code} "
            f"after {attempts} attempts; please try again later.",
            request=_request_or_none(last_response),
        )
    detail = str(last_error).strip() if last_error is not None else ""
    if not detail and last_error is not None:
        # Some transport errors stringify to ""; the class name still
        # tells the user what happened (e.g. a ReadTimeout).
        detail = type(last_error).__name__
    raise SiteRequestError(
        f"Request to {url} failed after {attempts} attempts "
        f"({detail}); please try again later.",
        request=_request_or_none(last_error) if last_error is not None else None,
    ) from last_error
