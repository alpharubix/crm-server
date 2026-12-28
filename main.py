import logging
import os

# from contextlib import asynccontextmanager
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

# 1. Load env vars BEFORE importing modules that rely on them
load_dotenv(override=True)

# Routers
from sqlalchemy import text

from src.database import Base, engine
from src.routers import account as account_router
from src.routers.tracking_router import tracking_router
from src.routers import account_task as account_task_router
from src.routers import audit_log as audit_log_router
from src.routers import contact as contact_router
from src.routers.call_recording_sync import call_recording_router
from src.routers import deal_task as deal_task_router
from src.routers import project as project_router
from src.routers import project_log as project_log_router
from src.routers import tele_crm as tele_crm_router
from src.routers import user as user_router
from src.routers.authentication import authentication_router
from src.routers.deal_documents import deal_docs_router
from src.routers.deals import deals_router
from src.routers.export_csv import export_csv_router
from src.routers.gst_cibil import router as gst_cibil_router
from src.routers.hiring import candidate_router, jr_router
from src.routers.invoicing_route import invoice_router
from src.routers.notes import notes_router
from src.routers.revenue import revenue_router
from src.routers.support_tickets import support_tickets_router
from src.routers.tickets import tickets_router
from src.routers.webhook import webhook_api_router
from src.whatsapp.router import inbox_router, webhook_router

from src.models.whatsapp_response import WhatsAppTemplateResponse  # noqa: F401
from src.storage import initialize_gcs_bucket,initialize_gcs_using_json_key

# from src.scheduler import shutdown_scheduler, start_scheduler

# Ensure tables exist
Base.metadata.create_all(bind=engine)
try:
    with engine.connect() as conn:
        conn.execute(
            text(
                "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS company_id INTEGER DEFAULT 1;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE support_tickets_merged ADD COLUMN IF NOT EXISTS attachment_links JSONB DEFAULT '[]'::jsonb;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE support_tickets_merged ADD COLUMN IF NOT EXISTS updated_by BIGINT;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE deals_merged ADD COLUMN IF NOT EXISTS deal_call_back_datetime TIMESTAMP WITH TIME ZONE;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE tickets_merged ADD COLUMN IF NOT EXISTS ticket_call_back_datetime TIMESTAMP WITH TIME ZONE;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE call_recordings ADD COLUMN IF NOT EXISTS from_phone VARCHAR;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE call_recordings ADD COLUMN IF NOT EXISTS to_phone VARCHAR;"
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'call_recordings'
                          AND column_name = 'call_created_time'
                          AND data_type = 'timestamp without time zone'
                    ) THEN
                        ALTER TABLE call_recordings
                        ALTER COLUMN call_created_time
                        TYPE TIMESTAMP WITH TIME ZONE
                        USING call_created_time AT TIME ZONE 'Asia/Kolkata';
                    END IF;
                END
                $$;
                """
            )
        )
        conn.commit()
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)


from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    gcs_client = None
    gcs_bucket_name = os.getenv("GCS_BUCKET_NAME")
    if gcs_bucket_name:
        gcs_client, app.state.call_recordings_bucket = initialize_gcs_bucket(gcs_bucket_name)
        logger.info("Connected to the call recordings GCS bucket.")
    else:
        app.state.call_recordings_bucket = None
        logger.warning("Call recording storage disabled: GCS_BUCKET_NAME is not set.")

    #Startup actions
    try:
        from src.database import connect_whatsapp_db
        await connect_whatsapp_db()
        logger.info("Connected to WhatsApp MongoDB and verified indexes.")
    except Exception as e:
        logger.warning(f"WhatsApp MongoDB initialization deferred: {e}")

    yield

    # Shutdown actions
    try:
        from src.database import close_whatsapp_db
        await close_whatsapp_db()
    except Exception:
        pass
    if gcs_client is not None:
        gcs_client.close()


app = FastAPI(lifespan=lifespan)

from src.middleware.auth import authorization
from src.middleware.invoice_route_protector import authorize_invoice_route_user

app.middleware("https")(authorize_invoice_route_user)
app.middleware("http")(authorization)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:5174",
        "https://r1xchange-crm.netlify.app",
        "https://r1xchange-crm.vercel.app",
        "https://sail.r1xchange.com",
        "https://r1xchange.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Include Routers
app.include_router(account_router.router)
app.include_router(account_task_router.router)
app.include_router(deal_task_router.router)
app.include_router(contact_router.router)
app.include_router(call_recording_router)
app.include_router(user_router.router)
app.include_router(authentication_router)
app.include_router(notes_router)
app.include_router(audit_log_router.router)
app.include_router(project_log_router.router)
app.include_router(deals_router)
app.include_router(export_csv_router)
app.include_router(project_router.router)
app.include_router(tickets_router)
app.include_router(deal_docs_router)
app.include_router(candidate_router)
app.include_router(jr_router)
app.include_router(revenue_router)
app.include_router(webhook_api_router)
app.include_router(support_tickets_router)
app.include_router(invoice_router)
app.include_router(tele_crm_router.router, prefix="/tele-crm")
app.include_router(webhook_router)
app.include_router(inbox_router)
app.include_router(gst_cibil_router)
app.include_router(tracking_router)  # Include the tracking router

@app.get("/")
def test():
    return {"message": "Hello World"}


# @app.websocket("/api/v1/whatsapp/ws")
# async def app_whatsapp_ws(websocket: WebSocket):
#     from src.whatsapp.router import ws_manager
#     await ws_manager.connect(websocket)
#     try:
#         while True:
#             await websocket.receive_text()
#     except WebSocketDisconnect:
#         ws_manager.disconnect(websocket)
#     except Exception:
#         ws_manager.disconnect(websocket)


if __name__ == "__main__":
    uvicorn.run(
        app="main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080")),
        reload=os.getenv("DEV", "false").lower() == "true",
        ws="websockets",
    )

