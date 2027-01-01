"""Network interception and traffic monitoring using CDP."""

import asyncio
import base64
import json
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, Set

import nodriver as uc
from nodriver import Tab

from . import cdp_raw
from .debug_logger import debug_logger
from .path_policy import JSON_SUFFIXES, read_managed_text, write_export
from .models import NetworkRequest, NetworkResponse

MAX_REQUESTS_PER_INSTANCE = 1000
MAX_CAPTURED_BODY_BYTES = 2 * 1024 * 1024
MAX_STORED_BODY_BYTES = 64 * 1024 * 1024
TEXT_RESOURCE_TYPES = {"document", "xhr", "fetch", "script", "eventsource"}
BINARY_RESOURCE_TYPES = {"image", "media", "font", "websocket", "manifest"}
INTERNAL_URL_PREFIXES = ("chrome://", "chrome-untrusted://", "chrome-extension://", "devtools://")
BROWSER_BACKGROUND_DOMAINS = (
    "assets.msn.com",
    "ntp.msn.com",
    "edge.microsoft.com",
    "activity.windows.com",
    "data.msn.com",
    "config.edge.skype.com",
    "browser.pipe.aria.microsoft.com",
    "web.vortex.data.microsoft.com",
    "clients2.google.com",
    "optimizationguide-pa.googleapis.com",
    "safebrowsing.googleapis.com",
    "update.googleapis.com",
)
NON_PAGE_TARGET_TYPES = {
    "service_worker",
    "worker",
    "shared_worker",
    "background_page",
    "browser",
    "other",
    "worklet",
}
TEXT_MIME_MARKERS = ("json", "text/", "javascript", "xml", "x-www-form-urlencoded", "graphql")


class NetworkInterceptor:
    """Intercepts and manages network traffic for browser instances."""

    def __init__(self):
        self._requests: Dict[str, NetworkRequest] = {}
        self._responses: Dict[str, NetworkResponse] = {}
        self._instance_requests: Dict[str, List[str]] = {}
        self._instance_filters: Dict[str, Dict[str, List[str]]] = {}
        self._tasks: Set[asyncio.Task] = set()
        self._body_bytes: Dict[str, int] = {}
        self._body_order: Dict[str, "OrderedDict[str, None]"] = {}
        self._lock = asyncio.Lock()

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """
        Run an event handler coroutine and keep a reference until it finishes.

        coro: Coroutine - Handler coroutine to schedule.
        """
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def setup_interception(self, tab: Tab, instance_id: str, block_resources: Optional[List[str]] = None):
        """
        Set up network interception for a tab.

        tab: Tab - The browser tab to intercept.
        instance_id: str - The browser instance identifier.
        block_resources: Optional[List[str]] - List of resource types or URL patterns to block.
        """
        try:
            await tab.send(uc.cdp.network.enable())

            if block_resources:
                # Convert resource types to URL patterns for blocking
                url_patterns = []
                for resource_type in block_resources:
                    # Map resource types to URL patterns that typically identify these resources
                    resource_patterns = {
                        'image': ['*.jpg', '*.jpeg', '*.png', '*.gif', '*.webp', '*.svg', '*.bmp', '*.ico'],
                        'stylesheet': ['*.css'],
                        'font': ['*.woff', '*.woff2', '*.ttf', '*.otf', '*.eot'],
                        'script': ['*.js', '*.mjs'],
                        'media': ['*.mp4', '*.mp3', '*.wav', '*.avi', '*.webm']
                    }

                    if resource_type.lower() in resource_patterns:
                        url_patterns.extend(resource_patterns[resource_type.lower()])
                        debug_logger.log_info(
                            "network_interceptor",
                            "setup_interception",
                            f"Added URL patterns for {resource_type}",
                            resource_patterns[resource_type.lower()],
                        )
                    else:
                        # Assume it's already a URL pattern
                        url_patterns.append(resource_type)
                        debug_logger.log_info(
                            "network_interceptor",
                            "setup_interception",
                            "Added custom URL pattern",
                            resource_type,
                        )

                # Use network.set_blocked_ur_ls to block the URL patterns
                if url_patterns:
                    await tab.send(uc.cdp.network.set_blocked_ur_ls(urls=url_patterns))
                    debug_logger.log_info(
                        "network_interceptor",
                        "setup_interception",
                        f"Blocked {len(url_patterns)} URL patterns",
                        url_patterns,
                    )

            tab.add_handler(
                uc.cdp.network.RequestWillBeSent,
                lambda event: self._spawn(self._on_request(event, instance_id)),
            )
            tab.add_handler(
                uc.cdp.network.ResponseReceived,
                lambda event: self._spawn(self._on_response(event)),
            )
            tab.add_handler(
                uc.cdp.network.LoadingFinished,
                lambda event: self._spawn(self._on_loading_finished(event, tab)),
            )

            async with self._lock:
                if instance_id not in self._instance_requests:
                    self._instance_requests[instance_id] = []
        except Exception as e:
            debug_logger.log_error("network_interceptor", "setup_interception", e)
            raise Exception(f"Failed to setup network interception: {str(e)}")

    @staticmethod
    def _is_page_target(event: Any, request: Any = None) -> bool:
        """Check if request event originates from a page target rather than browser background or worker."""
        if getattr(event, "is_page_target", None) is False:
            return False

        target_type = getattr(event, "target_type", None)
        if target_type is not None:
            tt_str = str(target_type).strip().lower()
            if tt_str in NON_PAGE_TARGET_TYPES or tt_str not in ("page", "iframe"):
                return False

        target = getattr(event, "target", None) or getattr(event, "target_info", None)
        if target is not None:
            t_type = getattr(target, "type_", getattr(target, "type", None))
            if t_type is not None:
                tt_str = str(t_type).strip().lower()
                if tt_str in NON_PAGE_TARGET_TYPES or tt_str not in ("page", "iframe"):
                    return False

        req = request or getattr(event, "request", None)
        url = getattr(req, "url", "")
        if url.startswith(INTERNAL_URL_PREFIXES):
            return False

        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
            if any(host == bg or host.endswith("." + bg) for bg in BROWSER_BACKGROUND_DOMAINS):
                return False
        except Exception:
            pass

        return True

    async def _on_request(self, event, instance_id: str):
        """
        Handle request event.

        event: Any - The event object containing request data.
        instance_id: str - The browser instance identifier.
        """
        try:
            request_id = event.request_id
            request = event.request
            if not self._is_page_target(event, request):
                return
            resource_type = event.type_.value if getattr(event, "type_", None) else None

            async with self._lock:
                filters = self._instance_filters.get(instance_id, {})
                include = filters.get("include", [])
                exclude = filters.get("exclude", [])

                if include and resource_type and resource_type.lower() not in [t.lower() for t in include]:
                    return
                if exclude and resource_type and resource_type.lower() in [t.lower() for t in exclude]:
                    return

            cookies = {}
            if hasattr(request, "headers") and "Cookie" in request.headers:
                cookie_str = request.headers["Cookie"]
                for cookie in cookie_str.split("; "):
                    if "=" in cookie:
                        key, value = cookie.split("=", 1)
                        cookies[key] = value

            network_request = NetworkRequest(
                request_id=request_id,
                instance_id=instance_id,
                url=request.url,
                method=request.method,
                headers=dict(request.headers) if hasattr(request, "headers") else {},
                cookies=cookies,
                post_data=request.post_data if hasattr(request, "post_data") else None,
                resource_type=resource_type,
            )
            async with self._lock:
                request_ids = self._instance_requests.setdefault(instance_id, [])
                self._requests[request_id] = network_request
                if request_id not in request_ids:
                    request_ids.append(request_id)
                while len(request_ids) > MAX_REQUESTS_PER_INSTANCE:
                    evicted = request_ids.pop(0)
                    self._drop_body(evicted)
                    self._requests.pop(evicted, None)
                    self._responses.pop(evicted, None)
        except Exception as e:
            debug_logger.log_warning("network_interceptor", "on_request", f"Failed to record request: {e}")

    async def _on_response(self, event):
        """
        Record response metadata for a captured request.

        event: Any - The ResponseReceived event.
        """
        try:
            request_id = event.request_id
            response = event.response
            network_response = NetworkResponse(
                request_id=request_id,
                status=response.status,
                headers=dict(response.headers) if response.headers else {},
                content_type=response.mime_type,
            )
            async with self._lock:
                if request_id in self._requests:
                    self._responses[request_id] = network_response
        except Exception as e:
            debug_logger.log_warning("network_interceptor", "on_response", f"Failed to record response: {e}")

    @staticmethod
    def _should_capture_body(request: Optional[NetworkRequest], response: NetworkResponse) -> bool:
        """
        Decide whether a response body is worth storing eagerly.

        Text-like responses (documents, XHR, fetch, scripts, and JSON, text, or
        XML mime types) are stored. Images, media, fonts, and other binary
        payloads are left in the browser and can be fetched on demand.

        Args:
            request (Optional[NetworkRequest]): Captured request, if known.
            response (NetworkResponse): Captured response metadata.

        Returns:
            bool: True when the body should be stored.
        """
        resource_type = ((request.resource_type if request else None) or "").lower()
        if resource_type in BINARY_RESOURCE_TYPES:
            return False
        if resource_type in TEXT_RESOURCE_TYPES:
            return True
        content_type = (response.content_type or "").lower()
        return any(marker in content_type for marker in TEXT_MIME_MARKERS)

    def _drop_body(self, request_id: str) -> None:
        """
        Forget a stored body and its size accounting. Call with the lock held.

        Args:
            request_id (str): Request whose body is dropped.
        """
        response = self._responses.get(request_id)
        request = self._requests.get(request_id)
        if response is None or response.body is None:
            return
        if request is not None:
            instance_id = request.instance_id
            self._body_bytes[instance_id] = max(0, self._body_bytes.get(instance_id, 0) - len(response.body))
            self._body_order.get(instance_id, {}).pop(request_id, None)
        response.body = None

    async def _on_loading_finished(self, event, tab: Tab):
        """
        Store a text-like response body once the resource has finished loading.

        Bodies above MAX_CAPTURED_BODY_BYTES are skipped, and each instance
        keeps at most MAX_STORED_BODY_BYTES of bodies, dropping the oldest
        first. Skipped bodies can still be fetched with get_response_body
        while the page holds them.

        event: Any - The LoadingFinished event.
        tab: Tab - The browser tab that loaded the resource.
        """
        request_id = event.request_id
        if (event.encoded_data_length or 0) > MAX_CAPTURED_BODY_BYTES:
            return
        async with self._lock:
            response = self._responses.get(request_id)
            request = self._requests.get(request_id)
            if response is None or not self._should_capture_body(request, response):
                return
        body = await self._fetch_body(tab, request_id)
        if body is None or len(body) > MAX_CAPTURED_BODY_BYTES:
            return
        async with self._lock:
            response = self._responses.get(request_id)
            request = self._requests.get(request_id)
            if response is None or request is None:
                return
            self._drop_body(request_id)
            instance_id = request.instance_id
            response.body = body
            self._body_bytes[instance_id] = self._body_bytes.get(instance_id, 0) + len(body)
            order = self._body_order.setdefault(instance_id, OrderedDict())
            order[request_id] = None
            while self._body_bytes[instance_id] > MAX_STORED_BODY_BYTES and order:
                self._drop_body(next(iter(order)))

    async def set_capture_filters(
        self,
        instance_id: str,
        include_types: Optional[List[str]] = None,
        exclude_types: Optional[List[str]] = None,
    ):
        """
        Set resource type filters for network capture.

        instance_id: str - The browser instance identifier.
        include_types: Optional[List[str]] - Only capture these types (Document, Stylesheet, Image, Media, Font, Script, XHR, Fetch, etc).
        exclude_types: Optional[List[str]] - Exclude these types from capture.
        """
        async with self._lock:
            self._instance_filters[instance_id] = {
                "include": include_types or [],
                "exclude": exclude_types or [],
            }

    async def get_capture_filters(self, instance_id: str) -> Dict[str, List[str]]:
        """
        Get current capture filters.

        instance_id: str - The browser instance identifier.
        Returns: Dict[str, List[str]] - Current filters.
        """
        async with self._lock:
            return self._instance_filters.get(instance_id, {"include": [], "exclude": []})

    async def search_requests(
        self,
        instance_id: str,
        url_pattern: Optional[str] = None,
        method: Optional[str] = None,
        status_code: Optional[int] = None,
        response_contains: Optional[str] = None,
        payload_contains: Optional[str] = None,
        resource_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Search requests with advanced filters and pagination.

        instance_id: str - The browser instance identifier.
        url_pattern: Optional[str] - Filter by URL pattern (substring match).
        method: Optional[str] - Filter by HTTP method.
        status_code: Optional[int] - Filter by response status code.
        response_contains: Optional[str] - Search in response body.
        payload_contains: Optional[str] - Search in request payload.
        resource_type: Optional[str] - Filter by resource type.
        limit: int - Max results per page.
        offset: int - Starting index for pagination.
        Returns: Dict[str, Any] - Paginated results with metadata.
        """
        async with self._lock:
            request_ids = self._instance_requests.get(instance_id, [])
            matches = []

            for req_id in request_ids:
                if req_id not in self._requests:
                    continue

                request = self._requests[req_id]
                response = self._responses.get(req_id)

                if url_pattern and url_pattern.lower() not in request.url.lower():
                    continue
                if method and request.method.upper() != method.upper():
                    continue
                if resource_type and (not request.resource_type or resource_type.lower() not in request.resource_type.lower()):
                    continue
                if status_code and (not response or response.status != status_code):
                    continue
                if payload_contains and (not request.post_data or payload_contains.lower() not in request.post_data.lower()):
                    continue
                if response_contains:
                    if not response or not response.body:
                        continue
                    body_str = response.body.decode('utf-8', errors='ignore')
                    if response_contains.lower() not in body_str.lower():
                        continue

                matches.append({
                    "request_id": req_id,
                    "url": request.url,
                    "method": request.method,
                    "status": response.status if response else None,
                    "resource_type": request.resource_type,
                })

            total = len(matches)
            paginated = matches[offset:offset + limit]

            return {
                "results": paginated,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + limit < total,
            }

    async def list_requests(self, instance_id: str, filter_type: Optional[str] = None) -> List[NetworkRequest]:
        """
        List all requests for an instance.

        instance_id: str - The browser instance identifier.
        filter_type: Optional[str] - Filter requests by resource type.
        Returns: List[NetworkRequest] - List of network requests.
        """
        async with self._lock:
            request_ids = self._instance_requests.get(instance_id, [])
            requests = []
            for req_id in request_ids:
                if req_id in self._requests:
                    request = self._requests[req_id]
                    if filter_type:
                        if request.resource_type and filter_type.lower() in request.resource_type.lower():
                            requests.append(request)
                    else:
                        requests.append(request)
            return requests

    async def get_request(self, request_id: str) -> Optional[NetworkRequest]:
        """
        Get specific request by ID.

        request_id: str - The request identifier.
        Returns: Optional[NetworkRequest] - The network request object or None.
        """
        async with self._lock:
            return self._requests.get(request_id)

    async def get_response(self, request_id: str) -> Optional[NetworkResponse]:
        """
        Get response for a request.

        request_id: str - The request identifier.
        Returns: Optional[NetworkResponse] - The network response object or None.
        """
        async with self._lock:
            return self._responses.get(request_id)

    def _caller_can_access_instance(self, instance_id: Optional[str]) -> bool:
        if not instance_id:
            return False
        from .mcp_sessions import mcp_session_manager
        try:
            mcp_session_manager.check_access(instance_id)
            return True
        except Exception:
            return False

    async def get_request_for_caller(self, request_id: str) -> Optional[NetworkRequest]:
        """Return a request only if the current session owns its instance."""
        request = await self.get_request(request_id)
        if request is None or not self._caller_can_access_instance(request.instance_id):
            return None
        return request

    async def get_response_for_caller(self, request_id: str) -> Optional[NetworkResponse]:
        """Return a response only if the current session owns the request's instance."""
        request = await self.get_request_for_caller(request_id)
        if request is None:
            return None
        return await self.get_response(request_id)

    async def get_response_body(self, tab: Tab, request_id: str) -> Optional[bytes]:
        """
        Get response body content, from the capture store or the browser.

        tab: Tab - The browser tab.
        request_id: str - The request identifier.
        Returns: Optional[bytes] - The response body as bytes, or None.
        """
        async with self._lock:
            response = self._responses.get(request_id)
            if response is not None and response.body is not None:
                return response.body
        return await self._fetch_body(tab, request_id)

    async def _fetch_body(self, tab: Tab, request_id: str) -> Optional[bytes]:
        """
        Read a response body from the browser.

        tab: Tab - The browser tab.
        request_id: str - The request identifier.
        Returns: Optional[bytes] - The response body as bytes, or None when the browser no longer has it.
        """
        try:
            result = await tab.send(uc.cdp.network.get_response_body(request_id=uc.cdp.network.RequestId(request_id)))
            if result:
                body, base64_encoded = result
                if base64_encoded:
                    return base64.b64decode(body)
                return body.encode("utf-8")
        except Exception:
            pass
        return None

    async def modify_headers(self, tab: Tab, headers: Dict[str, str]):
        """
        Modify request headers for future requests.

        tab: Tab - The browser tab.
        headers: Dict[str, str] - Headers to set.
        Returns: bool - True if successful.
        """
        try:
            # Convert dict to Headers object
            headers_obj = uc.cdp.network.Headers(headers)
            await tab.send(uc.cdp.network.set_extra_http_headers(headers=headers_obj))
            return True
        except Exception as e:
            raise Exception(f"Failed to modify headers: {str(e)}")

    async def set_user_agent(self, tab: Tab, user_agent: str):
        """
        Set custom user agent.

        tab: Tab - The browser tab.
        user_agent: str - The user agent string to set.
        Returns: bool - True if successful.
        """
        try:
            await tab.send(uc.cdp.network.set_user_agent_override(user_agent=user_agent))
            return True
        except Exception as e:
            raise Exception(f"Failed to set user agent: {str(e)}")

    async def export_to_json(self, instance_id: str, filepath: str) -> bool:
        """
        Export network data to JSON file.

        instance_id: str - The browser instance identifier.
        filepath: str - Path to save JSON file.
        Returns: bool - True if successful.
        """
        async with self._lock:
            request_ids = self._instance_requests.get(instance_id, [])
            data = {"requests": [], "responses": []}

            for req_id in request_ids:
                if req_id in self._requests:
                    req = self._requests[req_id]
                    data["requests"].append({
                        "request_id": req.request_id,
                        "url": req.url,
                        "method": req.method,
                        "headers": req.headers,
                        "cookies": req.cookies,
                        "post_data": req.post_data,
                        "resource_type": req.resource_type,
                        "timestamp": req.timestamp.isoformat(),
                    })

                if req_id in self._responses:
                    resp = self._responses[req_id]
                    data["responses"].append({
                        "request_id": resp.request_id,
                        "status": resp.status,
                        "headers": resp.headers,
                        "content_type": resp.content_type,
                        "body": base64.b64encode(resp.body).decode('utf-8') if resp.body else None,
                        "timestamp": resp.timestamp.isoformat(),
                    })

            write_export(filepath, json.dumps(data, indent=2).encode("utf-8"), JSON_SUFFIXES)
            return True

    async def import_from_json(self, instance_id: str, filepath: str) -> bool:
        """
        Import network data from JSON file.

        instance_id: str - The browser instance identifier.
        filepath: str - Path to JSON file.
        Returns: bool - True if successful.
        """
        data = json.loads(read_managed_text(filepath))

        async with self._lock:
            if instance_id not in self._instance_requests:
                self._instance_requests[instance_id] = []

            for req_data in data.get("requests", []):
                req = NetworkRequest(
                    request_id=req_data["request_id"],
                    instance_id=instance_id,
                    url=req_data["url"],
                    method=req_data["method"],
                    headers=req_data["headers"],
                    cookies=req_data["cookies"],
                    post_data=req_data.get("post_data"),
                    resource_type=req_data.get("resource_type"),
                    timestamp=datetime.fromisoformat(req_data["timestamp"]),
                )
                self._requests[req.request_id] = req
                if req.request_id not in self._instance_requests[instance_id]:
                    self._instance_requests[instance_id].append(req.request_id)

            for resp_data in data.get("responses", []):
                resp = NetworkResponse(
                    request_id=resp_data["request_id"],
                    status=resp_data["status"],
                    headers=resp_data["headers"],
                    content_type=resp_data.get("content_type"),
                    body=base64.b64decode(resp_data["body"]) if resp_data.get("body") else None,
                    timestamp=datetime.fromisoformat(resp_data["timestamp"]),
                )
                self._responses[resp.request_id] = resp

            return True

    async def enable_cache(self, tab: Tab, enabled: bool = True):
        """
        Enable or disable cache.

        tab: Tab - The browser tab.
        enabled: bool - True to enable cache, False to disable.
        Returns: bool - True if successful.
        """
        try:
            await tab.send(uc.cdp.network.set_cache_disabled(cache_disabled=not enabled))
            return True
        except Exception as e:
            raise Exception(f"Failed to set cache state: {str(e)}")

    async def clear_browser_cache(self, tab: Tab):
        """
        Clear browser cache.

        tab: Tab - The browser tab.
        Returns: bool - True if successful.
        """
        try:
            await tab.send(uc.cdp.network.clear_browser_cache())
            return True
        except Exception as e:
            raise Exception(f"Failed to clear cache: {str(e)}")

    async def clear_cookies(self, tab: Tab, url: Optional[str] = None):
        """
        Clear cookies.

        tab: Tab - The browser tab.
        url: Optional[str] - The URL for which to clear cookies, or None to clear all.
        Returns: bool - True if successful.
        """
        try:
            if url:
                # For specific URL, get all cookies for that URL and delete them
                for cookie in await cdp_raw.get_cookies(tab, urls=[url]):
                    await tab.send(
                        uc.cdp.network.delete_cookies(
                            name=cookie["name"],
                            url=url
                        )
                    )
            else:
                # Clear all browser cookies using the proper method
                await tab.send(uc.cdp.network.clear_browser_cookies())
            return True
        except Exception as e:
            raise Exception(f"Failed to clear cookies: {str(e)}")

    async def set_cookie(self, tab: Tab, cookie: Dict[str, Any]):
        """
        Set a cookie.

        tab: Tab - The browser tab.
        cookie: Dict[str, Any] - Cookie parameters.
        Returns: bool - True if successful.
        """
        try:
            await tab.send(uc.cdp.network.set_cookie(**cookie))
            return True
        except Exception as e:
            raise Exception(f"Failed to set cookie: {str(e)}")

    async def get_cookies(self, tab: Tab, urls: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Get cookies.

        tab: Tab - The browser tab.
        urls: Optional[List[str]] - List of URLs to get cookies for, or None for all.
        Returns: List[Dict[str, Any]] - List of cookies.
        """
        try:
            return await cdp_raw.get_cookies(tab, urls=urls, all_cookies=True)
        except Exception as e:
            raise Exception(f"Failed to get cookies: {str(e)}")

    async def emulate_network_conditions(
        self,
        tab: Tab,
        offline: bool = False,
        latency: int = 0,
        download_throughput: int = -1,
        upload_throughput: int = -1,
    ):
        """
        Emulate network conditions.

        tab: Tab - The browser tab.
        offline: bool - Whether to emulate offline mode.
        latency: int - Additional latency (ms).
        download_throughput: int - Download speed (bytes/sec).
        upload_throughput: int - Upload speed (bytes/sec).
        Returns: bool - True if successful.
        """
        try:
            await tab.send(
                uc.cdp.network.emulate_network_conditions(
                    offline=offline,
                    latency=latency,
                    download_throughput=download_throughput,
                    upload_throughput=upload_throughput,
                )
            )
            return True
        except Exception as e:
            raise Exception(f"Failed to emulate network conditions: {str(e)}")

    async def clear_instance_data(self, instance_id: str):
        """
        Clear all network data for an instance.

        instance_id: str - The browser instance identifier.
        """
        async with self._lock:
            if instance_id in self._instance_requests:
                for req_id in self._instance_requests[instance_id]:
                    self._requests.pop(req_id, None)
                    self._responses.pop(req_id, None)
                del self._instance_requests[instance_id]
            self._body_bytes.pop(instance_id, None)
            self._body_order.pop(instance_id, None)
            self._instance_filters.pop(instance_id, None)
