"""Small JSON API client for Tiny Tiny RSS."""

from __future__ import annotations

import json
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from agent.errors import SecurityError


class TtrssError(Exception):
    """Safe, user-facing TTRSS API error."""


class JsonFetcher(Protocol):
    async def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        headers: dict[str, str] | None = None,
    ) -> Any: ...


def normalize_base_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        raise TtrssError("TTRSS URL is empty.")
    parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
    if parsed.scheme not in {"http", "https"}:
        raise TtrssError("TTRSS URL must use http or https.")
    if not parsed.hostname:
        raise TtrssError("TTRSS URL has no host.")
    if parsed.username or parsed.password:
        raise TtrssError("Credentials must not be embedded in the TTRSS URL.")
    if parsed.query or parsed.fragment:
        raise TtrssError("TTRSS URL must not contain query or fragment.")
    path = parsed.path.rstrip("/")
    if path.endswith("/api"):
        path = path + "/"
    else:
        path = path + "/api/"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


class TtrssClient:
    def __init__(
        self,
        fetcher: JsonFetcher,
        *,
        base_url: str,
        username: str,
        password: str,
    ) -> None:
        self.fetcher = fetcher
        self.base_url = normalize_base_url(base_url)
        self.username = username
        self.password = password
        self._sid = ""
        self.api_level = 0

    async def login(self) -> None:
        payload = await self._post(
            {"op": "login", "user": self.username, "password": self.password}
        )
        content = payload.get("content", payload)
        if not isinstance(content, dict) or not content.get("session_id"):
            raise TtrssError("TTRSS login failed.")
        self._sid = str(content["session_id"])
        self.api_level = int(content.get("api_level", 0) or 0)

    async def call(self, op: str, **params: Any) -> Any:
        if not self._sid:
            await self.login()
        payload = await self._post({"op": op, "sid": self._sid, **params})
        content = payload.get("content", payload)
        if isinstance(content, dict) and content.get("error") == "NOT_LOGGED_IN":
            await self.login()
            payload = await self._post({"op": op, "sid": self._sid, **params})
            content = payload.get("content", payload)
        if isinstance(content, dict) and content.get("error"):
            raise TtrssError(_error_message(str(content["error"])))
        return content

    async def _post(self, body: dict[str, object]) -> dict[str, Any]:
        try:
            result = await self.fetcher.post_json(
                self.base_url,
                body,
                headers={"Accept": "application/json"},
            )
        except SecurityError as exc:
            raise TtrssError(f"TTRSS request blocked: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - provider/network errors
            raise TtrssError(f"TTRSS request failed: {exc}") from exc
        if result.status_code >= 400:
            raise TtrssError(f"TTRSS returned HTTP {result.status_code}.")
        try:
            payload = json.loads(result.body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise TtrssError("TTRSS returned a non-JSON response.") from exc
        if not isinstance(payload, dict):
            raise TtrssError("TTRSS returned an unexpected response.")
        status = int(str(payload.get("status", 0) or 0))
        error = payload.get("error")
        if not error and isinstance(payload.get("content"), dict):
            error = payload["content"].get("error")
        error_text = str(error or "")
        if status == 1 and error_text == "NOT_LOGGED_IN":
            return payload
        if status == 1 or error_text:
            raise TtrssError(_error_message(error_text or "TTRSS_ERROR"))
        return payload

    async def get_version(self) -> dict[str, Any]:
        content = await self.call("getVersion")
        return content if isinstance(content, dict) else {"version": content}

    async def get_feeds(self, *, cat_id: int = -3) -> list[dict[str, Any]]:
        content = await self.call("getFeeds", cat_id=cat_id)
        return content if isinstance(content, list) else []

    async def get_categories(self, *, include_empty: bool = True) -> list[dict[str, Any]]:
        content = await self.call("getCategories", include_empty=include_empty)
        return content if isinstance(content, list) else []

    async def get_headlines(
        self,
        *,
        feed_id: int | str = -4,
        limit: int = 20,
        is_cat: bool = False,
        view_mode: str = "unread",
        since_id: int = 0,
        show_content: bool = False,
        show_excerpt: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "feed_id": str(feed_id),
            "limit": limit,
            "is_cat": is_cat,
            "view_mode": view_mode,
            "show_content": show_content,
            "show_excerpt": show_excerpt,
        }
        if since_id:
            params["since_id"] = since_id
        content = await self.call("getHeadlines", **params)
        return content if isinstance(content, list) else []

    async def subscribe_feed(self, feed_url: str, *, category_id: int = 0) -> Any:
        return await self.call("subscribeToFeed", feed_url=feed_url, category_id=category_id)

    async def unsubscribe_feed(self, feed_id: int) -> Any:
        return await self.call("unsubscribeFeed", feed_id=feed_id)

    async def update_article(self, article_ids: list[int], *, field: int, mode: int) -> Any:
        return await self.call(
            "updateArticle",
            article_ids=",".join(str(item) for item in article_ids),
            field=field,
            mode=mode,
        )

    async def catchup_feed(self, feed_id: int, *, is_cat: bool = False) -> Any:
        return await self.call("catchupFeed", feed_id=feed_id, is_cat=is_cat)

    async def add_category(self, caption: str, parent_id: int = 0) -> Any:
        return await self.call("addCategory", caption=caption, parent_id=parent_id)

    async def remove_category(self, category_id: int) -> Any:
        return await self.call("removeCategory", category_id=category_id, cateogry_id=category_id)


def _error_message(code: str) -> str:
    messages = {
        "API_DISABLED": "TTRSS API access is disabled for this user in Preferences.",
        "LOGIN_ERROR": "TTRSS rejected the username or password.",
        "NOT_LOGGED_IN": "TTRSS session expired; login failed.",
        "INCORRECT_USAGE": "TTRSS rejected the request parameters.",
    }
    return messages.get(code, f"TTRSS API error: {code}")
