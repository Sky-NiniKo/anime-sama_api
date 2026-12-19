"""Resilient GET helper shared by site resolution and catalogue fetches."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

_BACKOFF_DELAYS = (0.5, 1.0, 2.0)


class SiteRequestError(httpx.HTTPError):
    """Raised when a site request keeps failing after all retries."""

    def __init__(self, message: str, *, request: httpx.Request | None = None) -> None:
        super().__init__(message)
        if request is not None:
            self.request = request


def error_for_response(response: httpx.Response) -> SiteRequestError:
    """Build the clear error for a returned error status (e.g. a 4xx)."""
    return SiteRequestError(
        f"Request to {response.request.url} failed with status "
        f"{response.status_code}; please try again later.",
        request=response.request,
    )


async def get_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    timeout: float = 10.0,
    attempts: int = 3,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    follow_redirects: bool = False,
) -> httpx.Response:
    """GET ``url``, retrying transient failures (timeouts, 5xx) with backoff.

    Returns the response for any status below 500 so callers keep their
    own 4xx handling; raises :class:`SiteRequestError` once the retries
    are exhausted.
    """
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
            request=last_response.request,
        )
    raise SiteRequestError(
        f"Request to {url} failed after {attempts} attempts "
        f"({last_error}); please try again later.",
        request=last_error.request if last_error is not None else None,
    ) from last_error
