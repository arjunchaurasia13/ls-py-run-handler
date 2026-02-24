from aiobotocore.session import get_session
from fastapi import FastAPI
from contextlib import asynccontextmanager
import asyncpg
from ls_py_handler.api.routes.runs import router as runs_router
from ls_py_handler.config.settings import settings

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events."""
    # Startup code
    print("Application is starting up...")
    
    # Create persisting S3 client 
    app.state.s3_client = await get_session().create_client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL,
        aws_access_key_id=settings.S3_ACCESS_KEY,
        aws_secret_access_key=settings.S3_SECRET_KEY,
        region_name=settings.S3_REGION,
    ).__aenter__()
    
    # Create the s3 bucket if it doesn't exist
    try:
        await app.state.s3_client.create_bucket(Bucket=settings.S3_BUCKET_NAME)
        print(f"Created S3 bucket: {settings.S3_BUCKET_NAME}")
    except Exception:
        print("Tried to create S3 bucket, but it already exists. No action taken.")
    
    # Create postgres connection pool
    app.state.db_pool = await asyncpg.create_pool(
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        database=settings.DB_NAME,
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        min_size=2,
        max_size=10,
    )
        
    yield
    # Shutdown code
    print("Application is shutting down...")
    
    # Close S3 client
    await app.state.s3_client.__aexit__(None, None, None)
    
    # Close postgres connection pool
    await app.state.db_pool.close()
    


app = FastAPI(
    title=settings.APP_TITLE,
    description=settings.APP_DESCRIPTION,
    version=settings.APP_VERSION,
    lifespan = lifespan
)

# Include routers
app.include_router(runs_router)

@app.get("/")
async def root():
    """
    Root endpoint to verify the API is running.
    """
    return {"message": settings.APP_TITLE + " API"}
