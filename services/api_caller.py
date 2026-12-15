import asyncio
import httpx
from sqlalchemy.orm import load_only
import json
import time
from typing import Any, Literal, Optional
from httpx import AsyncBaseTransport, AsyncClient, Client, Response
from apps.secret import DB_SYNC_URL, OPENROUTER_MANAGEMENT_KEY
from services.mysql import get_db, make_sync_session, query, query_sync
from services.mysql.model import DfEngineExternalApiCalls, Employees
from services.openrouter_credits import refresh_credits, refresh_credits_sync
from log import logging


class APICaller:
    def __init__(
        self,
        verify: bool = True,
        timeout: float = 120,
        transport: Optional[AsyncBaseTransport] = None,
        base_url: str = "",
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self._custom_transport = transport is not None
        self.client = AsyncClient(
            verify=verify,
            timeout=timeout,
            transport=transport,
            base_url=base_url,
            headers=headers,
            http2=True,
        )
        self.sync_client = Client(
            verify=verify,
            timeout=timeout,
            transport=transport,
            base_url=base_url,
            headers=headers,
            http2=True,
        )

    async def call(
        self,
        method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        raise_for_status: bool = True,
        **kwargs: Any,
    ) -> Response:
        response = await self.client.request(
            method=method,
            url=url,
            **kwargs,
        )

        if raise_for_status:
            response.raise_for_status()

        return response

    def call_sync(
        self,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        raise_for_status: bool = True,
        **kwargs: Any,
    ) -> Response:
        response = self.sync_client.request(
            method=method,
            url=url,
            **kwargs,
        )

        if raise_for_status:
            response.raise_for_status()

        return response

    def stream(self, method: str, url: str, **kwargs: Any) -> Any:
        return self.client.stream(method, url, **kwargs)

    async def close(self) -> None:
        await self.client.aclose()
        if not self._custom_transport:  # a shared async transport has no sync close()
            self.sync_client.close()

    async def __aenter__(self) -> "APICaller":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def _logged_call(
        self,
        type: Literal["openrouter", "udin"],
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        raise_for_status: bool,
        user_id: int,
        **kwargs: Any,
    ) -> Response:
        started_at = time.perf_counter()
        response: Optional[Response] = None
        failure: Optional[BaseException] = None
        try:
            response = await self.call(method, url, raise_for_status=False, **kwargs)
        except BaseException as exc:
            # No response: a timeout, a connection error, or the caller cancelled the call (e.g. the PRE time limit).
            # The attempt is logged below like any other call, then the error goes on.
            failure = exc
        response_body = None
        if response is not None:
            try:
                response_body = response.json() if response.content else None
            except ValueError:
                response_body = None
        duration_ms = int((time.perf_counter() - started_at) * 1000)

        request_headers = {**self.client.headers, **kwargs.get("headers", {})}
        if "Authorization" in request_headers:
            request_headers["Authorization"] = "Bearer ***"

        status_code = response.status_code if response is not None else None
        response_headers = dict(response.headers) if response is not None else None
        if failure is not None:
            error_message = (
                "cancelled"
                if isinstance(failure, asyncio.CancelledError)
                else f"{failure.__class__.__name__}: {failure}"
            )
            status_code = (
                499
                if isinstance(failure, asyncio.CancelledError)
                else 504
                if isinstance(failure, httpx.TimeoutException)
                else 502
            )
            response_headers = {}
            response_body = {"error": {"message": error_message, "code": status_code, "synthetic": True}}
            logging.error(
                f"{type} call got no response method={method} url={url} duration_ms={duration_ms} {error_message}"
            )
        elif response is not None and response.is_error:
            error_message = json.dumps(response_body) if isinstance(response_body, (dict, list)) else response_body
            logging.error(
                f"{type} call failed method={method} url={url} status={response.status_code} duration_ms={duration_ms}"
            )
        else:
            error_message = None
            logging.info(
                f"{type} call succeeded method={method} url={url} status={response.status_code} duration_ms={duration_ms}"  # type: ignore[union-attr]
            )

        try:
            async for db in get_db():
                employee = await query(
                    db=db,
                    table=Employees,
                    options=(load_only(Employees.nickname),),
                    filters=(Employees.user_id == user_id,),
                    fetch_one=True,
                )
                db.add(
                    DfEngineExternalApiCalls(
                        name=employee.nickname if employee else None,
                        type=type,
                        method=method,
                        endpoint=str(response.request.url)
                        if response is not None
                        else str(self.client.build_request(method, url).url)[:255],
                        request_headers=request_headers or None,
                        request_payload=kwargs.get("json") or kwargs.get("data"),
                        response_status_code=status_code,
                        response_headers=response_headers,
                        response_body=response_body,
                        error_message=error_message,
                        duration_ms=duration_ms,
                    )
                )
        except BaseException:
            if failure is None:
                raise  # a normal call keeps failing loudly when its log cannot be saved, as before
            logging.exception("could not log an unanswered external call")  # never hide the original error

        if failure is not None:
            raise failure

        if type == "openrouter" and OPENROUTER_MANAGEMENT_KEY:
            try:
                async for db in get_db():
                    await refresh_credits(db)
            except Exception:
                logging.exception("openrouter credits refresh failed")

        if raise_for_status:
            response.raise_for_status()

        return response

    def _logged_call_sync(
        self,
        type: Literal["openrouter", "udin"],
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        raise_for_status: bool,
        user_id: int,
        **kwargs: Any,
    ) -> Response:
        started_at = time.perf_counter()
        response = self.call_sync(method, url, raise_for_status=False, **kwargs)
        try:
            response_body = response.json() if response.content else None
        except ValueError:
            response_body = None
        duration_ms = int((time.perf_counter() - started_at) * 1000)

        request_headers = {**self.sync_client.headers, **kwargs.get("headers", {})}
        if "Authorization" in request_headers:
            request_headers["Authorization"] = "Bearer ***"

        if response.is_error:
            error_message = json.dumps(response_body) if isinstance(response_body, (dict, list)) else response_body
            logging.error(
                f"{type} call failed method={method} url={url} status={response.status_code} duration_ms={duration_ms}"
            )
        else:
            error_message = None
            logging.info(
                f"{type} call succeeded method={method} url={url} status={response.status_code} duration_ms={duration_ms}"
            )

        db = make_sync_session(DB_SYNC_URL)()
        try:
            employee = query_sync(
                db,
                Employees,
                options=(load_only(Employees.nickname),),
                filters=(Employees.user_id == user_id,),
                fetch_one=True,
            )
            db.add(
                DfEngineExternalApiCalls(
                    name=employee.nickname if employee else None,
                    type=type,
                    method=method,
                    endpoint=str(response.request.url),
                    request_headers=request_headers or None,
                    request_payload=kwargs.get("json") or kwargs.get("data"),
                    response_status_code=response.status_code,
                    response_headers=dict(response.headers),
                    response_body=response_body,
                    error_message=error_message,
                    duration_ms=duration_ms,
                )
            )
            db.commit()
        finally:
            db.close()

        if type == "openrouter" and OPENROUTER_MANAGEMENT_KEY:
            credits_db = make_sync_session(DB_SYNC_URL)()
            try:
                refresh_credits_sync(credits_db)
            except Exception:
                logging.exception("openrouter credits refresh failed")
            finally:
                credits_db.close()

        if raise_for_status:
            response.raise_for_status()

        return response

    async def openrouter(
        self,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        user_id: int,
        raise_for_status: bool = False,
        **kwargs: Any,
    ) -> Response:
        """Call the OpenRouter API and record it as an `openrouter` row in
        `df_engine_external_api_calls` (request/response, status, duration).
        `user_id` resolves the calling employee's nickname for the log's `name`
        column. Defaults to `raise_for_status=False` so callers can inspect the
        (still-logged) error response instead of catching an exception."""
        return await self._logged_call("openrouter", method, url, raise_for_status, user_id, **kwargs)

    async def udin(
        self,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        user_id: int,
        raise_for_status: bool = False,
        **kwargs: Any,
    ) -> Response:
        """Call the Udin API and record it as a `udin` row in
        `df_engine_external_api_calls` (request/response, status, duration).
        `user_id` resolves the calling employee's nickname for the log's `name`
        column. Defaults to `raise_for_status=False` so callers can inspect the
        (still-logged) error response instead of catching an exception."""
        return await self._logged_call("udin", method, url, raise_for_status, user_id, **kwargs)

    def openrouter_sync(
        self,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        user_id: int,
        raise_for_status: bool = False,
        **kwargs: Any,
    ) -> Response:
        """Sync counterpart to `openrouter()`, for use from Celery tasks (no event loop)."""
        return self._logged_call_sync("openrouter", method, url, raise_for_status, user_id, **kwargs)

    def udin_sync(
        self,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        url: str,
        user_id: int,
        raise_for_status: bool = False,
        **kwargs: Any,
    ) -> Response:
        """Sync counterpart to `udin()`, for use from Celery tasks (no event loop)."""
        return self._logged_call_sync("udin", method, url, raise_for_status, user_id, **kwargs)
