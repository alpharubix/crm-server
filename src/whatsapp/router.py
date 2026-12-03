import logging

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import PlainTextResponse

from src.whatsapp.cloud_api import meta_client
from src.whatsapp.schemas import (
    BroadcastCampaignRequest,
    RetryFailedMessagesRequest,
    SendTemplateMessageRequest,
    SendTextMessageRequest,
)
from src.whatsapp.services import whatsapp_service
from src.whatsapp.webhook import (
    parse_meta_webhook,
    verify_signature,
    verify_webhook_token,
)

logger = logging.getLogger("whatsapp.router")


import json
from datetime import datetime, timedelta

from bson import ObjectId


def json_default_serializer(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, ObjectId):
        return str(obj)
    raise TypeError(f"Type {type(obj)} not serializable")


# Real-Time WebSocket Manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, data: dict):
        try:
            payload_str = json.dumps(data, default=json_default_serializer)
        except Exception as e:
            logger.error(f"Failed to serialize WebSocket broadcast payload: {e}")
            return

        for connection in list(self.active_connections):
            try:
                await connection.send_text(payload_str)
            except Exception as e:
                logger.warning(f"Error sending to WS client, disconnecting: {e}")
                self.disconnect(connection)


ws_manager = ConnectionManager()

# Router for Meta Webhook endpoints (at /webhooks/whatsapp)
webhook_router = APIRouter(prefix="/webhooks/whatsapp", tags=["whatsapp-webhooks"])

# Router for CRM WhatsApp Inbox APIs (at /api/v1/whatsapp)
inbox_router = APIRouter(prefix="/api/v1/whatsapp", tags=["whatsapp-inbox"])


# =========================================================================
# 1. META WEBHOOK ENDPOINTS
# =========================================================================


@webhook_router.get("", response_class=PlainTextResponse)
@webhook_router.get("/", response_class=PlainTextResponse)
async def webhook_verification(request: Request):
    """
    Handles Meta's GET verification handshake.
    Query parameters: hub.mode, hub.verify_token, hub.challenge.
    """
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    challenge_response = verify_webhook_token(mode, token, challenge)
    print("\n" + "=" * 60)
    print(" [WHATSAPP WEBHOOK GET VERIFICATION]")
    print(f" Hub Mode:      {mode}")
    print(f" Verify Token:  {token}")
    print(f" Challenge:     {challenge}")
    print(" Result:        VERIFIED & CHALLENGE RETURNED (HTTP 200)")
    print("=" * 60 + "\n", flush=True)
    return challenge_response


@webhook_router.post("")
@webhook_router.post("/")
async def webhook_receive_event(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
):
    """
    Receives incoming webhook events from Meta (messages, status updates, button clicks).
    Verifies HMAC signature, normalizes payloads, and persists documents idempotently.
    """
    raw_body = await request.body()

    # 1. Signature Verification
    if not verify_signature(raw_body, x_hub_signature_256):
        logger.warning("Rejected webhook due to invalid X-Hub-Signature-256")
        print("\n [WHATSAPP WEBHOOK] Rejected: Invalid signature header\n", flush=True)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid signature",
        )

    try:
        payload = await request.json()
    except Exception as e:
        logger.error(f"Malformed webhook JSON: {e}")
        return {"status": "ignored", "error": "malformed_json"}

    # 2. Parse & Normalize incoming messages and status events
    incoming_messages, status_updates = parse_meta_webhook(payload)

    print("\n" + "=" * 60)
    print(" [WHATSAPP WEBHOOK POST EVENT RECEIVED]")

    # 3. Process Inbound Customer Messages
    for msg_event in incoming_messages:
        print(" -> INCOMING MESSAGE:")
        print(
            f"    From:     {msg_event.get('customer_wa_id')} (Name: {msg_event.get('customer_name') or 'Unknown'})"
        )
        print(f"    Type:     {msg_event.get('type')}")
        print(f"    Content:  {msg_event.get('content')}")
        print(f"    WAMID:    {msg_event.get('wamid')}")
        try:
            saved = await whatsapp_service.process_inbound_message(msg_event)
            print(
                f"    Saved:    PostgreSQL Contact ID: {saved.get('contact_id')} | MongoDB Message ID: {saved.get('_id')}"
            )
            # Broadcast to frontend clients in real time
            await ws_manager.broadcast(
                {
                    "type": "new_message",
                    "message": saved,
                    "conversation_id": str(saved.get("conversation_id")),
                }
            )
            # If an automatic localized welcome message was dispatched, broadcast it too
            if saved.get("auto_reply"):
                await ws_manager.broadcast(
                    {
                        "type": "new_message",
                        "message": saved["auto_reply"],
                        "conversation_id": str(saved.get("conversation_id")),
                    }
                )
        except Exception as e:
            print(f"    Error:    Failed to process inbound message: {e}")
            logger.error(
                f"Failed to process inbound message wamid={msg_event.get('wamid')}: {e}"
            )

    # 4. Process Status Updates (sent, delivered, read, failed)
    for st_event in status_updates:
        print(" -> OUTBOUND STATUS UPDATE:")
        print(f"    WAMID:     {st_event.get('wamid')}")
        print(f"    Status:    {st_event.get('status', '').upper()}")
        print(f"    Recipient: {st_event.get('recipient_id')}")
        if st_event.get("error"):
            print(f"    Error:     {st_event.get('error')}")
        try:
            updated_msg = await whatsapp_service.process_status_update(st_event)
            if updated_msg:
                # Broadcast updated status checkmark to frontend
                await ws_manager.broadcast(
                    {
                        "type": "status_update",
                        "wamid": st_event.get("wamid"),
                        "status": st_event.get("status"),
                        "conversation_id": str(updated_msg.get("conversation_id")),
                    }
                )
        except Exception as e:
            print(f"    Error:     Failed to update status: {e}")
            logger.error(
                f"Failed to process status update wamid={st_event.get('wamid')}: {e}"
            )

    print("=" * 60 + "\n", flush=True)
    return {"status": "success"}


# =========================================================================
# 2. CRM INBOX & MESSAGING REST APIS
# =========================================================================


@inbox_router.get("/conversations")
async def list_conversations(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None),
    unread_only: bool = Query(default=False),
):
    """List customer conversations with pagination, unread filter, and search."""
    conversations, total = await whatsapp_service.repo.list_conversations(
        page=page, limit=limit, search=search, unread_only=unread_only
    )
    return {
        "status": "success",
        "data": conversations,
        "page_info": {
            "page": page,
            "limit": limit,
            "total_count": total,
        },
    }


@inbox_router.get("/conversations/{conversation_id}")
async def get_conversation_detail(conversation_id: str):
    """Get single conversation details."""
    conv = await whatsapp_service.repo.get_conversation_by_id(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    return {"status": "success", "data": conv}


@inbox_router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    before_timestamp: str | None = Query(default=None),
    before_id: str | None = Query(default=None),
):
    """
    Fetch chronological messages for a conversation timeline with cursor pagination.
    """
    ts = None
    if before_timestamp:
        try:
            from datetime import datetime

            ts = datetime.fromisoformat(before_timestamp)
        except Exception:
            pass

    messages = await whatsapp_service.repo.get_conversation_messages(
        conversation_id=conversation_id,
        limit=limit,
        before_timestamp=ts,
        before_id=before_id,
    )
    return {"status": "success", "data": messages}


@inbox_router.get("/messages/by-phone")
async def get_messages_by_phone(
    phone: str = Query(..., description="Customer phone number"),
    limit: int = Query(default=6, ge=1, le=100),
    skip: int = Query(default=0, ge=0),
    direction: str | None = Query(default=None),
):
    """
    Fetch broadcast/chat messages from MongoDB messages collection matching customer_wa_id.
    Supports incremental 'See More' pagination.
    """
    messages, total = await whatsapp_service.repo.get_messages_by_phone(
        phone=phone,
        limit=limit,
        skip=skip,
        direction=direction,
    )
    has_more = (skip + len(messages)) < total
    return {
        "status": "success",
        "phone": phone,
        "total": total,
        "skip": skip,
        "limit": limit,
        "has_more": has_more,
        "data": messages,
    }


@inbox_router.post("/conversations/{conversation_id}/read")
async def mark_conversation_as_read(conversation_id: str):
    """Mark a conversation as read locally and reset unread count."""
    await whatsapp_service.repo.mark_conversation_read(conversation_id)
    # Broadcast read event to all connected UI clients in real time
    await ws_manager.broadcast(
        {
            "type": "conversation_read",
            "conversation_id": str(conversation_id),
        }
    )
    return {"status": "success", "message": "Conversation marked as read"}


@inbox_router.post("/messages/text")
async def send_text_message(body: SendTextMessageRequest):
    """Send an outbound plain text message to a customer."""
    try:
        saved_msg = await whatsapp_service.send_text_message(
            recipient_phone=body.recipient_phone,
            text=body.text,
            business_phone_number_id=body.business_phone_number_id,
        )
        # Broadcast immediately to frontend clients via WebSocket
        await ws_manager.broadcast(
            {
                "type": "new_message",
                "message": saved_msg,
                "conversation_id": str(saved_msg.get("conversation_id")),
            }
        )
        return {"status": "success", "data": saved_msg}
    except Exception as e:
        logger.error(f"Failed to send text message: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


@inbox_router.post("/messages/template")
async def send_template_message(body: SendTemplateMessageRequest):
    """Send an approved WhatsApp template to a customer."""
    try:
        saved_msg = await whatsapp_service.send_template_message(
            recipient_phone=body.recipient_phone,
            template_name=body.template_name,
            language_code=body.language_code,
            components=body.components,
            business_phone_number_id=body.business_phone_number_id,
        )
        # Broadcast immediately to frontend clients via WebSocket
        await ws_manager.broadcast(
            {
                "type": "new_message",
                "message": saved_msg,
                "conversation_id": str(saved_msg.get("conversation_id")),
            }
        )
        return {"status": "success", "data": saved_msg}
    except Exception as e:
        logger.error(f"Failed to send template message: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


@inbox_router.get("/templates")
async def list_templates():
    """List synced WhatsApp templates."""
    templates = await whatsapp_service.repo.list_templates()
    return {"status": "success", "data": templates}


@inbox_router.post("/templates/sync")
async def sync_templates(waba_id: str | None = Query(default=None)):
    """Fetch and synchronize message templates from Meta WABA."""
    try:
        synced = await whatsapp_service.sync_templates_from_meta(waba_id=waba_id)
        return {"status": "success", "synced_count": len(synced), "data": synced}
    except Exception as e:
        logger.error(f"Template sync failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


DUPLICATE_SEND_WINDOW = timedelta(minutes=30)


@inbox_router.post("/broadcasts/send")
async def send_broadcast_campaign(body: BroadcastCampaignRequest):
    """
    Executes a bulk WhatsApp campaign to a list of recipients (from Excel/CSV).
    Throttles sends to respect Meta rate limits and updates CRM contacts & chat history.
    """
    import asyncio

    from pymongo.errors import DuplicateKeyError

    from src.database import utcnow

    db = whatsapp_service.repo.db

    # Idempotency: the same campaign_id is only ever executed once, even if the
    # HTTP request is retried by the browser/proxy or submitted twice.
    if body.campaign_id:
        try:
            await db.broadcast_campaigns.insert_one(
                {
                    "_id": body.campaign_id,
                    "campaign_name": body.campaign_name,
                    "status": "running",
                    "created_at": utcnow(),
                }
            )
        except DuplicateKeyError:
            existing = await db.broadcast_campaigns.find_one({"_id": body.campaign_id})
            if existing and existing.get("result"):
                return existing["result"]
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This campaign is already being sent. Duplicate request ignored.",
            )

    total = len(body.recipients)
    sent_count = 0
    failed_count = 0
    skipped_count = 0
    results: list[dict] = []
    seen_phones: set[str] = set()

    for r in body.recipients:
        phone = "".join(filter(str.isdigit, str(r.phone)))
        if not phone or len(phone) < 10:
            failed_count += 1
            results.append({"phone": r.phone, "status": "failed", "error": "Invalid phone number"})
            continue

        # Same number listed twice in the sheet
        if phone in seen_phones:
            skipped_count += 1
            results.append({"phone": phone, "status": "skipped", "error": "Duplicate number in list"})
            continue
        seen_phones.add(phone)

        # Same message already sent to this number recently (e.g. by an overlapping run)
        is_text = body.send_mode == "text" and r.custom_text
        recent_filter = {
            "customer_wa_id": phone,
            "direction": "outbound",
            "timestamp": {"$gte": utcnow() - DUPLICATE_SEND_WINDOW},
        }
        if is_text:
            recent_filter.update({"type": "text", "content.text": r.custom_text})
        else:
            recent_filter.update(
                {"type": "template", "content.template_name": body.template_name or ""}
            )
        if await db.messages.find_one(recent_filter, {"_id": 1}):
            skipped_count += 1
            results.append(
                {"phone": phone, "status": "skipped", "error": "Already sent this message recently"}
            )
            continue

        try:
            if body.send_mode == "text" and r.custom_text:
                saved_msg = await whatsapp_service.send_text_message(
                    recipient_phone=phone,
                    text=r.custom_text,
                    business_phone_number_id=body.business_phone_number_id,
                )
            else:
                # Per-recipient override > customer's saved preference > campaign default
                target_lang = r.language_code or await whatsapp_service.resolve_preferred_template_language(
                    recipient_phone=phone,
                    template_name=body.template_name or "",
                    default_language=body.language_code,
                )
                saved_msg = await whatsapp_service.send_template_message(
                    recipient_phone=phone,
                    template_name=body.template_name or "",
                    language_code=target_lang,
                    components=r.components,
                    business_phone_number_id=body.business_phone_number_id,
                )

            sent_count += 1
            results.append({"phone": phone, "status": "sent", "wamid": saved_msg.get("wamid")})

            # Broadcast new message to UI in real time
            await ws_manager.broadcast(
                {
                    "type": "new_message",
                    "message": saved_msg,
                    "conversation_id": str(saved_msg.get("conversation_id")),
                }
            )
        except Exception as e:
            failed_count += 1
            err_str = str(e)
            print(f"[BROADCAST SEND ERROR] Phone: {phone} | Error: {err_str}", flush=True)
            logger.error(f"[BROADCAST ERROR] Phone: {phone} | Error: {err_str}")
            results.append({"phone": phone, "status": "failed", "error": err_str})

        # Meta throttling: sleep 60ms between outbound sends to avoid 429
        await asyncio.sleep(0.06)

    overall_status = "success" if failed_count == 0 else ("failed" if sent_count == 0 else "partial")

    result = {
        "status": overall_status,
        "campaign_name": body.campaign_name,
        "total": total,
        "sent": sent_count,
        "failed": failed_count,
        "skipped": skipped_count,
        "details": results,
    }

    if body.campaign_id:
        await db.broadcast_campaigns.update_one(
            {"_id": body.campaign_id},
            {"$set": {"status": "done", "finished_at": utcnow(), "result": result}},
        )

    return result


_retry_links_backfilled = False


async def _backfill_retry_links() -> None:
    """
    Resends made before `retry_of` / `original_timestamp` existed are only linked
    from the original's `retried_message_id`. Give those resends `retry_of` and the
    original broadcast time, so date filters on the broadcast date still find
    resends that failed later. Runs once per server process; new resends get both
    fields at send time.
    """
    global _retry_links_backfilled
    if _retry_links_backfilled:
        return
    db = whatsapp_service.repo.db
    # Oldest first, so in a chain A -> B -> C, B gets A's time before C copies B's
    first_ts: dict[str, object] = {}
    async for orig in db.messages.find(
        {"retried_message_id": {"$exists": True}},
        {"_id": 1, "retried_message_id": 1, "original_timestamp": 1, "timestamp": 1, "created_at": 1},
    ).sort("_id", 1):
        oid_str = str(orig["_id"])
        base_ts = (
            first_ts.get(oid_str)
            or orig.get("original_timestamp")
            or orig.get("timestamp")
            or orig.get("created_at")
        )
        try:
            new_oid = ObjectId(orig["retried_message_id"])
        except Exception:
            continue
        first_ts[str(new_oid)] = base_ts
        await db.messages.update_one(
            {"_id": new_oid, "original_timestamp": {"$exists": False}},
            {"$set": {"retry_of": oid_str, "original_timestamp": base_ts}},
        )
    _retry_links_backfilled = True


async def _retry_failed_message(message_id: str) -> dict:
    """
    Resend one failed outbound message (template or text) using the content stored
    on the original document. Each failed message is resent at most once:
    - it is claimed atomically, so a double click or two users retrying at once
      can never send it twice;
    - on success it is linked to the new message via `retried_message_id` and is
      never retryable again. The new message is marked `retry_of`; if it fails too,
      it can be retried by a LATER click (e.g. the next day), but never within the
      same bulk run (see `max_id` in the bulk endpoint).
    If Meta rejects the send request outright (nothing was sent), the claim is
    released so it can be tried again later.
    """
    from src.database import utcnow

    await _backfill_retry_links()

    db = whatsapp_service.repo.db
    try:
        oid = ObjectId(message_id)
    except Exception:
        return {"id": message_id, "status": "failed", "error": "Invalid message id"}

    claimed = await db.messages.find_one_and_update(
        {
            "_id": oid,
            "direction": "outbound",
            "status": {"$regex": "^failed$", "$options": "i"},
            "retried_message_id": {"$exists": False},
            "retry_claimed_at": {"$exists": False},
        },
        {"$set": {"retry_claimed_at": utcnow()}},
    )
    if not claimed:
        existing = await db.messages.find_one(
            {"_id": oid},
            {"status": 1, "direction": 1, "retried_message_id": 1, "retry_claimed_at": 1, "retry_of": 1},
        )
        if not existing:
            reason = "Message not found"
        elif existing.get("retried_message_id"):
            reason = "Already retried"
        elif existing.get("retry_claimed_at"):
            reason = "Retry already in progress"
        else:
            reason = "Only failed outbound messages can be retried"
        return {"id": message_id, "status": "skipped", "error": reason}

    msg_type = claimed.get("type")
    content = claimed.get("content") or {}
    phone = claimed.get("customer_wa_id")
    phone_id = claimed.get("business_phone_number_id")

    try:
        if msg_type == "template" and content.get("template_name"):
            saved_msg = await whatsapp_service.send_template_message(
                recipient_phone=phone,
                template_name=content["template_name"],
                language_code=content.get("language"),
                components=content.get("components") or None,
                business_phone_number_id=phone_id,
            )
        elif msg_type == "text" and content.get("text"):
            saved_msg = await whatsapp_service.send_text_message(
                recipient_phone=phone,
                text=content["text"],
                business_phone_number_id=phone_id,
            )
        else:
            raise ValueError(f"Retry not supported for message type '{msg_type}'")
    except Exception as e:
        await db.messages.update_one({"_id": oid}, {"$unset": {"retry_claimed_at": ""}})
        logger.error(f"[RETRY ERROR] Message {message_id} | Phone: {phone} | Error: {e}")
        return {"id": message_id, "status": "failed", "error": str(e)}

    # Link the resend to its original and carry the original broadcast time, so a
    # date filter on the broadcast date still finds this resend if it fails too
    original_ts = (
        claimed.get("original_timestamp") or claimed.get("timestamp") or claimed.get("created_at")
    )
    try:
        await db.messages.update_one(
            {"_id": ObjectId(str(saved_msg.get("_id")))},
            {"$set": {"retry_of": message_id, "original_timestamp": original_ts}},
        )
    except Exception as e:
        logger.error(f"[RETRY] Could not mark {saved_msg.get('_id')} as retry_of {message_id}: {e}")
    saved_msg["retry_of"] = message_id

    await db.messages.update_one(
        {"_id": oid},
        {
            "$set": {
                "retried_message_id": str(saved_msg.get("_id")),
                "retried_at": utcnow(),
            },
            "$unset": {"retry_claimed_at": ""},
        },
    )
    await ws_manager.broadcast(
        {
            "type": "new_message",
            "message": saved_msg,
            "conversation_id": str(saved_msg.get("conversation_id")),
        }
    )
    return {
        "id": message_id,
        "status": "sent",
        "new_message_id": str(saved_msg.get("_id")),
        "wamid": saved_msg.get("wamid"),
    }


@inbox_router.post("/messages/{message_id}/retry")
async def retry_failed_message(message_id: str):
    """Resend a single failed outbound message."""
    result = await _retry_failed_message(message_id)
    if result["status"] == "skipped":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result["error"])
    if result["status"] == "failed":
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=result["error"])
    return {"status": "success", "data": result}


@inbox_router.post("/messages/retry-failed")
async def retry_failed_messages(body: RetryFailedMessagesRequest):
    """Resend several failed outbound messages, throttled like broadcast sends."""
    import asyncio

    results: list[dict] = []
    for mid in dict.fromkeys(body.message_ids):  # de-dupe, keep order
        results.append(await _retry_failed_message(mid))
        await asyncio.sleep(0.06)

    return {
        "status": "success",
        "total": len(results),
        "sent": sum(1 for r in results if r["status"] == "sent"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "details": results,
    }


# Meta error 131049: "This message was not delivered to maintain healthy ecosystem engagement."
ECOSYSTEM_ENGAGEMENT_ERROR_FILTER: dict = {
    "$or": [
        {"error.code": 131049},
        {"error.code": "131049"},
        {"error.title": {"$regex": "healthy ecosystem engagement", "$options": "i"}},
        {"error.message": {"$regex": "healthy ecosystem engagement", "$options": "i"}},
    ]
}


def _ecosystem_retry_query(
    after_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    max_id: str | None = None,
) -> dict:
    # Same IST date parsing as the Broadcast Records list, so the retry covers
    # exactly the rows the user sees for the selected timeline
    from src.routers.tele_crm import parse_filter_datetime

    conditions: list[dict] = [
        {"direction": "outbound"},
        {"status": {"$regex": "^failed$", "$options": "i"}},
        {"type": {"$in": ["template", "text"]}},
        {"retried_message_id": {"$exists": False}},
        {"retry_claimed_at": {"$exists": False}},
        ECOSYSTEM_ENGAGEMENT_ERROR_FILTER,
    ]

    range_filter: dict = {}
    start_utc = parse_filter_datetime(from_date, is_end_of_day=False)
    if start_utc:
        range_filter["$gte"] = start_utc
    end_utc = parse_filter_datetime(to_date, is_end_of_day=True)
    if end_utc:
        range_filter["$lte"] = end_utc
    if range_filter:
        conditions.append(
            {
                "$or": [
                    {"timestamp": range_filter},
                    {"created_at": range_filter},
                    {"original_timestamp": range_filter},
                ]
            }
        )

    if after_id:
        try:
            conditions.append({"_id": {"$gt": ObjectId(after_id)}})
        except Exception:
            pass
    if max_id:
        # Snapshot upper bound: messages created after the run started (including the
        # resends of this run, which may fail with 131049 again) are never picked up.
        try:
            conditions.append({"_id": {"$lte": ObjectId(max_id)}})
        except Exception:
            pass
    return {"$and": conditions}


@inbox_router.get("/messages/retry-failed/ecosystem-engagement/count")
async def count_ecosystem_engagement_failures(
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
):
    """How many failed messages (error 131049) in the date range are still waiting to be resent."""
    await _backfill_retry_links()
    db = whatsapp_service.repo.db
    total = await db.messages.count_documents(
        _ecosystem_retry_query(from_date=from_date, to_date=to_date)
    )
    return {"status": "success", "count": total}


@inbox_router.post("/messages/retry-failed/ecosystem-engagement")
async def retry_ecosystem_engagement_failures(
    limit: int = Query(default=50, ge=1, le=200),
    after_id: str | None = Query(default=None),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    max_id: str | None = Query(default=None),
):
    """
    Resend only messages that failed with Meta error 131049 (healthy ecosystem
    engagement) within the optional date range, across all pages. Processes one
    batch per call, oldest first. The first call fixes the set of messages for the
    run and returns it as `max_id`; call again with the returned `last_id` as
    `after_id`, the same `max_id` and the same dates until `remaining` is 0.
    """
    import asyncio

    await _backfill_retry_links()
    db = whatsapp_service.repo.db

    if not max_id:
        newest = await db.messages.find_one(
            _ecosystem_retry_query(None, from_date, to_date),
            {"_id": 1},
            sort=[("_id", -1)],
        )
        if not newest:
            return {
                "status": "success",
                "processed": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "last_id": after_id,
                "max_id": None,
                "remaining": 0,
                "details": [],
            }
        max_id = str(newest["_id"])

    cursor = (
        db.messages.find(
            _ecosystem_retry_query(after_id, from_date, to_date, max_id), {"_id": 1}
        )
        .sort("_id", 1)
        .limit(limit)
    )
    ids = [str(d["_id"]) async for d in cursor]

    results: list[dict] = []
    for mid in ids:
        results.append(await _retry_failed_message(mid))
        await asyncio.sleep(0.06)

    last_id = ids[-1] if ids else after_id
    remaining = (
        await db.messages.count_documents(
            _ecosystem_retry_query(last_id, from_date, to_date, max_id)
        )
        if ids
        else 0
    )
    return {
        "status": "success",
        "processed": len(results),
        "sent": sum(1 for r in results if r["status"] == "sent"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "last_id": last_id,
        "max_id": max_id,
        "remaining": remaining,
        "details": results,
    }


@inbox_router.get("/accounts/{account_id}/responses")
async def get_account_template_responses(account_id: int):
    """
    Fetch all WhatsApp template responses (Interested / Not Interested) for an Account in PostgreSQL.
    Displays responses per template and per contact linked to this account.
    """
    from src.database import SessionLocal
    from src.models.account import Account
    from src.models.contact import Contact
    from src.models.whatsapp_response import WhatsAppTemplateResponse

    with SessionLocal() as db:
        account = db.query(Account).filter(Account.id == account_id).first()
        if not account:
            raise HTTPException(status_code=404, detail="Account not found")

        # Normalize account phone to last 10 digits
        acc_digits = "".join(filter(str.isdigit, str(account.phone or "")))
        acc_phone_10 = acc_digits[-10:] if len(acc_digits) >= 10 else acc_digits

        # Find responses linked by account_id OR by the account's 10-digit phone
        query = db.query(WhatsAppTemplateResponse)
        if acc_phone_10:
            from sqlalchemy import or_
            query = query.filter(
                or_(
                    WhatsAppTemplateResponse.account_id == account_id,
                    WhatsAppTemplateResponse.customer_phone == acc_phone_10,
                    WhatsAppTemplateResponse.customer_phone.like(f"%{acc_phone_10}"),
                )
            )
        else:
            query = query.filter(WhatsAppTemplateResponse.account_id == account_id)

        responses = query.order_by(WhatsAppTemplateResponse.responded_at.desc()).all()

        # Build template-wise summary
        templates_summary: dict[str, dict] = {}
        items = []

        for r in responses:
            item = {
                "id": r.id,
                "template_name": r.template_name,
                "template_language": r.template_language,
                "response_status": r.response_status,
                "button_text": r.button_text,
                "customer_phone": r.customer_phone,
                "contact_id": r.contact_id,
                "responded_at": r.responded_at.isoformat() if r.responded_at else None,
            }
            items.append(item)

            # Aggregate per template name (takes the latest status for each template)
            if r.template_name not in templates_summary:
                templates_summary[r.template_name] = {
                    "template_name": r.template_name,
                    "latest_status": r.response_status,
                    "button_text": r.button_text,
                    "customer_phone": r.customer_phone,
                    "responded_at": r.responded_at.isoformat() if r.responded_at else None,
                    "response_count": 1,
                }
            else:
                templates_summary[r.template_name]["response_count"] += 1

        total_interested = sum(
            1 for t in templates_summary.values() if t["latest_status"] == "interested"
        )
        total_not_interested = sum(
            1 for t in templates_summary.values() if t["latest_status"] == "not_interested"
        )

        return {
            "status": "success",
            "account_id": account_id,
            "account_name": account.account_name or f"{account.first_name or ''} {account.last_name or ''}".strip(),
            "summary": {
                "total_unique_templates_responded": len(templates_summary),
                "total_interested": total_interested,
                "total_not_interested": total_not_interested,
                "templates": list(templates_summary.values()),
            },
            "history": items,
        }


@inbox_router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for live WhatsApp updates (inbound messages, status ticks, mark read).
    """
    await ws_manager.connect(websocket)
    try:
        while True:
            # Listen for client frames (keep-alive, mark_read, etc.)
            raw_text = await websocket.receive_text()
            if raw_text:
                try:
                    payload = json.loads(raw_text)
                    # Handle mark_read over WebSocket
                    if payload.get("action") == "mark_read" and payload.get("conversation_id"):
                        conv_id = str(payload["conversation_id"])
                        await whatsapp_service.repo.mark_conversation_read(conv_id)
                        # Broadcast confirmation to other tabs/clients
                        await ws_manager.broadcast({
                            "type": "conversation_read",
                            "conversation_id": conv_id,
                        })
                except Exception as parse_err:
                    logger.debug(f"Non-JSON or ignored WS message from client: {parse_err}")
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)


@inbox_router.get("/media/{media_id}")
async def get_media_proxy(media_id: str):
    """
    Secure media proxy to stream customer images, audio, video, documents
    to the frontend without exposing Meta access tokens to the browser.
    """
    try:
        meta_info = await meta_client.get_media_url(media_id)
        download_url = meta_info.get("url")
        if not download_url:
            raise HTTPException(status_code=404, detail="Media URL not found")

        content_bytes, content_type = await meta_client.download_media(download_url)
        return Response(content=content_bytes, media_type=content_type)
    except Exception as e:
        logger.error(f"Failed to proxy media {media_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
