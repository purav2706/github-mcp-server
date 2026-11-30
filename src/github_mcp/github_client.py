"""Thin async wrapper around the GitHub REST API.

Design goal: every failure becomes a `GitHubError` with a message written for the
*model* to read. A model that gets "404 Not Found" will often retry blindly; a model
that gets "Repo 'x/y' not found, or your token cannot see it. Check the name with
list_my_repos." can recover on its own.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

API_URL = "https://api.github.com"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class GitHubError(Exception):
    """An anticipated failure, with a message that tells the model what to do next."""


class GitHubClient:
    def __init__(
        self,
        token: str | None,
        *,
        base_url: str = API_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        max_retries: int = 2,
    ) -> None:
        self._token = token
        self._base_url = base_url
        self._transport = transport
        self._timeout = timeout
        self._max_retries = max_retries
        self._http: httpx.AsyncClient | None = None
        self._login: str | None = None

    # ------------------------------------------------------------------ plumbing

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "github-mcp-server",
            }
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            self._http = httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self._token:
            raise GitHubError(
                "No GitHub token configured. Set the GITHUB_TOKEN environment variable "
                "for this server and restart it."
            )
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client().request(method, path, **kwargs)
            except httpx.TimeoutException as exc:
                last_exc = exc
            except httpx.TransportError as exc:
                last_exc = exc
            else:
                # Retry only server-side hiccups; 4xx means "your request is wrong".
                if resp.status_code < 500 or attempt == self._max_retries:
                    _raise_for_status(resp)
                    return resp
            await asyncio.sleep(0.5 * (2**attempt))
        raise GitHubError(
            f"Could not reach GitHub after {self._max_retries + 1} attempts "
            f"({type(last_exc).__name__ if last_exc else 'server error'}). "
            "This is a network or GitHub outage, not a problem with your request; try again later."
        )

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return (await self.request("GET", path, params=params)).json()

    async def paginate(self, path: str, params: dict[str, Any] | None = None, limit: int = 100) -> list[Any]:
        """Follow GitHub's Link headers until `limit` items are collected."""
        items: list[Any] = []
        params = {**(params or {}), "per_page": min(100, max(limit, 1))}
        url: str | None = path
        while url and len(items) < limit:
            resp = await self.request("GET", url, params=params)
            data = resp.json()
            page = data["items"] if isinstance(data, dict) and "items" in data else data
            items.extend(page)
            url = resp.links.get("next", {}).get("url")
            params = None  # the "next" URL already carries the query string
        return items[:limit]

    # ------------------------------------------------------------------ helpers

    async def login(self) -> str:
        if self._login is None:
            self._login = (await self.get_json("/user"))["login"]
        return self._login

    async def resolve_repo(self, repo: str) -> str:
        """Accept 'owner/name' or just 'name' (meaning one of *your* repos)."""
        repo = (repo or "").strip().removeprefix("https://github.com/").strip("/")
        if repo.endswith(".git"):
            repo = repo[:-4]
        if _REPO_RE.match(repo):
            return repo
        if _NAME_RE.match(repo):
            return f"{await self.login()}/{repo}"
        raise GitHubError(
            f"'{repo}' is not a valid repository. Use 'owner/name' (e.g. 'octocat/hello-world') "
            "or just the repo name for one of your own repos."
        )


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    status = resp.status_code
    try:
        gh_message = resp.json().get("message", "")
    except ValueError:
        gh_message = resp.text[:200]
    path = resp.request.url.path

    if status == 401:
        raise GitHubError("GitHub rejected the token (401). It is missing, expired or revoked; create a new one.")
    if status in (403, 429):
        if resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in gh_message.lower():
            reset = resp.headers.get("x-ratelimit-reset", "unknown")
            raise GitHubError(
                f"GitHub rate limit hit. It resets at unix time {reset}. Do not retry immediately."
            )
        raise GitHubError(
            f"Permission denied (403) for {path}. The token lacks the scope needed for this action "
            f"(GitHub said: {gh_message!r})."
        )
    if status == 404:
        raise GitHubError(
            f"Not found (404): {path}. The repo/issue does not exist, or the token cannot see it "
            "(private repo without access). Check the name with list_my_repos."
        )
    if status == 410:
        raise GitHubError(f"Gone (410): {path}. Issues may be disabled for this repository.")
    if status == 422:
        raise GitHubError(f"GitHub rejected the input (422): {gh_message}")
    raise GitHubError(f"GitHub returned HTTP {status} for {path}: {gh_message}")
