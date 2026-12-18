import asyncio
import sys
import time
import traceback
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))  # lets `python seeder/<name>.py` find project packages

from sqlalchemy import func
from sqlalchemy.orm import load_only

from apps.secret import DB_ASYNC_URL, OPENROUTER_BASE_URL, OPENROUTER_MANAGEMENT_KEY
from log import logging
from services.api_caller import APICaller
from services.mysql import engine, make_session, query
from services.mysql.model import DfEngineApiKeys, DfEngineExternalApiCalls, Employees, PositionBackups, Users
from services.redis import CacheKeys, client as redis_client, delete_pattern

PIC_POSITIONS = ["project manager", "assistant project manager", "direktur", "direktur utama"]
LOG_PREFIX = "seeder=api_key"


async def fetch_pic_employees(session) -> list:
    """Active employees in a PIC position that are linked to a user."""
    return await query(
        db=session,
        table=Employees,
        columns=(Employees.id, Employees.nickname),
        joins=((PositionBackups, Employees.position_id == PositionBackups.id),),
        filters=(
            func.lower(func.trim(PositionBackups.name)).in_(PIC_POSITIONS),
            Employees.deleted_at.is_(None),  # type: ignore
            Employees.user_id.isnot(None),  # type: ignore
        ),
    )


async def has_main_key(session, employee_id: int) -> bool:
    row = await query(
        db=session,
        table=DfEngineApiKeys,
        columns=(DfEngineApiKeys.id,),
        filters=(
            DfEngineApiKeys.employee_id == employee_id,
            DfEngineApiKeys.is_main.is_(True),  # type: ignore
            DfEngineApiKeys.created_by.isnot(None),  # type: ignore
            DfEngineApiKeys.hash.isnot(None),  # type: ignore
        ),
        fetch_one=True,
    )
    return row is not None


async def create_openrouter_key(session, employee, creator_id: int, auth_headers: dict) -> str | None:
    """Create the employee's main key on OpenRouter, store it and log the call. Returns the error, if any."""
    key_name = f"{employee.nickname} · Main"
    request_payload = {
        "expires_at": None,
        "include_byok_in_limit": True,
        "limit": None,
        "limit_reset": None,
        "name": key_name,
    }
    started_at = time.perf_counter()
    async with APICaller(base_url=OPENROUTER_BASE_URL, headers=auth_headers) as api:
        response = await api.call("POST", "/keys", raise_for_status=False, json=request_payload)
    response_body = response.json() if response.content else {}
    error = f"openrouter {response.status_code}: {response_body or response.text}" if response.is_error else None

    if not error:
        session.add(
            DfEngineApiKeys(
                name=key_name,
                key=response_body["key"],
                hash=response_body["data"]["hash"],
                employee_id=employee.id,
                employee_name=employee.nickname,
                is_main=True,
                created_by=creator_id,
            )
        )
    session.add(
        DfEngineExternalApiCalls(
            name=employee.nickname,
            type="openrouter",
            method="POST",
            endpoint=str(response.request.url),
            request_headers={**auth_headers, "Authorization": "Bearer ***"},
            request_payload=request_payload,
            response_status_code=response.status_code,
            response_headers=dict(response.headers),
            response_body=response_body or None,
            error_message=error,
            duration_ms=int((time.perf_counter() - started_at) * 1000),
        )
    )
    await session.flush()
    return error


async def seed() -> None:
    if not OPENROUTER_MANAGEMENT_KEY or not OPENROUTER_BASE_URL:
        logging.error(f"{LOG_PREFIX} aborted, OPENROUTER_MANAGEMENT_KEY / OPENROUTER_BASE_URL not set")
        return

    async with make_session(DB_ASYNC_URL)() as session:
        creator = await query(
            db=session,
            table=Users,
            options=(load_only(Users.id),),
            order_by=(Users.id,),
            fetch_one=True,  # type: ignore
        )
        if not creator:
            logging.error(f"{LOG_PREFIX} aborted, users table is empty")
            return

        auth_headers = {"Authorization": f"Bearer {OPENROUTER_MANAGEMENT_KEY}"}
        created = skipped = failed = 0
        for employee in await fetch_pic_employees(session):
            if await has_main_key(session, employee.id):
                skipped += 1
                continue
            error = await create_openrouter_key(session, employee, creator.id, auth_headers)
            if error:
                failed += 1
                logging.error(f"{LOG_PREFIX} could not create key for employee={employee.id}: {error}")
            else:
                created += 1

        await session.commit()

    await delete_pattern(redis_client(), CacheKeys().api_key_management_pattern())
    logging.info(f"{LOG_PREFIX} done, created={created} skipped={skipped} failed={failed}")


async def main() -> None:
    try:
        await seed()
    except Exception:
        logging.error(traceback.format_exc())
        raise
    finally:
        await engine(DB_ASYNC_URL).dispose()


if __name__ == "__main__":
    asyncio.run(main())
