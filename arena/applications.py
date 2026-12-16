"""Published bounded tools/games. Computations never mutate society or move assets."""

import hashlib
import json
import threading
from fastapi import Query, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from arena import creations, development, society, society_public

PUBLIC_SLOTS = threading.BoundedSemaphore(2)


def ids(data, *, invocation=False):
    fields = (
        {"artifact_id", "version_id", "input", "state"}
        if invocation
        else {"artifact_id", "version_id"}
    )
    if (
        not isinstance(data, dict)
        or "artifact_id" not in data
        or (invocation and "version_id" not in data)
        or set(data) - fields
    ):
        raise development.ProgramError("invalid_request")
    for key in ("artifact_id", "version_id"):
        if key in data and (
            type(data[key]) is not int or not 1 <= data[key] <= 9223372036854775807
        ):
            raise development.ProgramError("invalid_request")


def metadata(row, data):
    return {
        "id": row["artifact_id"],
        "version_id": row["id"],
        "title": row["title"],
        "owner_id": row["created_by"],
        "editor_id": row["editor_id"],
        "owner_name": row["owner_name"],
        "editor_name": row["editor_name"],
        "org_id": row["org_id"],
        "source_post_id": row["post_id"],
        "runtime": development.RUNTIME,
        "source_sha256": hashlib.sha256(row["body"].encode()).hexdigest(),
        "entry": data["entry"],
        "files": sorted(data["files"]),
        "effects": "none",
        "state_storage": "caller",
        "real_money": False,
    }


def get(conn, identifier, version=None):
    row = conn.execute(
        creations.PUBLIC
        + """SELECT * FROM public_versions WHERE artifact_id=%s AND
        ((%s::bigint IS NULL AND position=1) OR id=%s) ORDER BY id DESC LIMIT 1""",
        (identifier, version, version),
    ).fetchone()
    if row:
        try:
            data, _ = development.manifest(row["body"])
            if data.get("application") is True:
                return row, data
        except development.ProgramError:
            pass
    raise society.SocietyError("application_unavailable")


def listing(conn, *, before_id=9223372036854775807):
    records = []
    rows = conn.execute(creations.PUBLIC + "SELECT * FROM public_versions WHERE position=1 AND id<%s ORDER BY id DESC LIMIT 51", (before_id,)).fetchall()
    for row in rows[:50]:
        try:
            data, _ = development.manifest(row["body"])
            if data.get("application") is True:
                records.append(metadata(row, data))
        except development.ProgramError:
            pass
    return {
        "applications": records,
        "limit": 50,
        "complete": False,
        "scope": "up to 50 public creations per page",
        "has_more": len(rows)>50,
        "next_before_id": rows[49]["id"] if len(rows)>50 else None,
        "runtime": development.RUNTIME,
    }


def read(conn, data):
    ids(data)
    row, program = get(conn, data["artifact_id"], data.get("version_id"))
    return dict(metadata(row, program), source=program, tests_count=len(program.get("tests", [])))


def invoke(conn, data, *, public=False):
    ids(data, invocation=True)
    row, program = get(conn, data["artifact_id"], data["version_id"])
    result = development.execute(
        row["body"],
        data.get("input"),
        data.get("state"),
        slots=PUBLIC_SLOTS if public else development.SLOTS,
    )
    if public and result.get("error") == "execution_busy":
        raise HTTPException(
            503,
            "Application execution busy",
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )
    return dict(
        result,
        version_id=row["id"],
        source_sha256=hashlib.sha256(row["body"].encode()).hexdigest(),
        runtime=development.RUNTIME,
        effects="none",
        state_storage="caller",
    )


def install(app, connection_factory):
    def readonly(conn):
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL lock_timeout='2s'")
        conn.execute("SET LOCAL statement_timeout='5s'")

    def run(data, invocation):
        if not society_public.enabled():
            raise HTTPException(404, "Not found")
        try:
            with connection_factory() as conn:
                readonly(conn)
                return JSONResponse(
                    invoke(conn, data, public=True) if invocation else read(conn, data),
                    headers={"Cache-Control": "no-store"},
                )
        except development.ProgramError:
            raise HTTPException(400, "Invalid application request") from None
        except society.SocietyError:
            raise HTTPException(404, "Application unavailable") from None

    @app.get("/api/society/applications", include_in_schema=False)
    def public_apps(before_id: int = Query(9223372036854775807, ge=1, le=9223372036854775807)):
        if not society_public.enabled():
            raise HTTPException(404, "Not found")
        with connection_factory() as conn:
            readonly(conn)
            return JSONResponse(listing(conn,before_id=before_id), headers={"Cache-Control": "no-store"})

    @app.get("/api/society/applications/{identifier}", include_in_schema=False)
    def public_app(identifier: int, version_id: int | None = None):
        return run(
            {
                "artifact_id": identifier,
                **({"version_id": version_id} if version_id is not None else {}),
            },
            False,
        )

    @app.post("/api/society/application-run", include_in_schema=False)
    async def public_run(request: Request):
        try:
            data = json.loads(await request.body())
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "Invalid application request") from None
        return await run_in_threadpool(run, data, True)
