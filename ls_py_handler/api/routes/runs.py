import asyncio
import uuid
from typing import Any, Dict, List, Optional

import asyncpg
import orjson
from aiobotocore.session import get_session
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import UUID4, BaseModel, Field
from collections import OrderedDict
from ls_py_handler.config.settings import settings

router = APIRouter(prefix="/runs", tags=["runs"])

_run_cache: OrderedDict = OrderedDict()
_CACHE_MAX_SIZE = 128

class Run(BaseModel):
    id: Optional[UUID4] = Field(default_factory=uuid.uuid4)
    trace_id: UUID4
    name: str
    inputs: Dict[str, Any] = {}
    outputs: Dict[str, Any] = {}
    metadata: Dict[str, Any] = {}


async def get_db_conn(request: Request):
    """Get a database connection."""
    
    # Acquire a connection from the pool
    async with request.app.state.db_pool.acquire() as conn:
        yield conn


async def get_s3_client(request: Request):
    """Get an S3 client for MinIO."""
    
    # Acquire a client
    yield request.app.state.s3_client


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_runs(
    runs: List[Run],
    db: asyncpg.Connection = Depends(get_db_conn),
    s3: Any = Depends(get_s3_client),
):
    """
    Create new runs in batch.
 
    Takes a JSON array of Run objects, uploads them to MinIO,
    and stores references to certain fields in PostgreSQL.
    """
    if not runs:
        raise HTTPException(status_code=400, detail="No runs provided")
    
    run_dicts = [run.model_dump() for run in runs]
    
    # Upload each run as its own S3 object concurrently
    async def upload_run(run_dict, run_id):
        key = f"runs/{run_id}.json"
        await s3.put_object(
            Bucket=settings.S3_BUCKET_NAME,
            Key=key,
            Body=orjson.dumps(run_dict),
            ContentType="application/json",
        )
        return key
    
    keys = await asyncio.gather(*[upload_run(run_dicts[i], str(runs[i].id)) for i in range(len(runs))])
    
    # Build DB records — store the S3 key as the reference (no byte offsets needed)
    records = []
    for run, key in zip(runs, keys):
        s3_ref = f"s3://{settings.S3_BUCKET_NAME}/{key}"
        records.append((run.id, run.trace_id, run.name, s3_ref, s3_ref, s3_ref))
    
    await db.executemany(
        "INSERT INTO runs (id, trace_id, name, inputs, outputs, metadata) VALUES ($1, $2, $3, $4, $5, $6)",
        records,
    )
    inserted_ids = [str(r[0]) for r in records]
    
    return {"status": "created", "run_ids": inserted_ids}

@router.get("/{run_id}", status_code=status.HTTP_200_OK)
async def get_run(
    run_id: UUID4,
    db: asyncpg.Connection = Depends(get_db_conn),
    s3: Any = Depends(get_s3_client),
):
    """
    Get a run by its ID.
    """
    
    # Check cache first
    cached_run = _cache_get(str(run_id))
    if cached_run:
        return cached_run
    
    # Fetch the run from the PG
    row = await db.fetchrow(
        """
        SELECT id, trace_id, name, inputs, outputs, metadata
        FROM runs
        WHERE id = $1
        """,
        run_id,
    )

    if not row:
        raise HTTPException(status_code=404, detail=f"Run with ID {run_id} not found")

    run_data = dict(row)

    # Single S3 fetch — no range-reads, no byte offset parsing
    ref = run_data["inputs"]
    if not ref or not ref.startswith("s3://"):
        raise HTTPException(status_code=500, detail="Invalid S3 reference")
    
    parts = ref[len("s3://"):].split("/", 1)
    bucket, key = parts[0], parts[1]
    
    try:
        response = await s3.get_object(Bucket=bucket, Key=key)
        async with response["Body"] as stream:
            data = await stream.read()
        run_json = orjson.loads(data)
    except Exception as e:
        print(f"Error fetching S3 object: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch run data")
    
    result = {
        "id": str(run_data["id"]),
        "trace_id": str(run_data["trace_id"]),
        "name": run_data["name"],
        "inputs": run_json.get("inputs", {}),
        "outputs": run_json.get("outputs", {}),
        "metadata": run_json.get("metadata", {}),
    }
    
    # Cache the result
    _cache_set(str(run_id), result)
    return result

def _cache_get(run_id: str):
    if run_id in _run_cache:
        # Move to end to mark as recently used
        _run_cache.move_to_end(run_id) 
        return _run_cache[run_id]
    return None
 
def _cache_set(run_id: str, value: dict):
    _run_cache[run_id] = value
    _run_cache.move_to_end(run_id)
    if len(_run_cache) > _CACHE_MAX_SIZE:
        # Evict least recently used
        _run_cache.popitem(last=False)