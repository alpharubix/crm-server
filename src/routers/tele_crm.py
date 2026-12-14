import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo.database import Database
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database import get_db, get_mongodb

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Tele CRM"])


# An account's state: the business premise address wins over the legacy column
ACCOUNT_STATE_SQL = "COALESCE(NULLIF(a.business_premise_address->>'state', ''), a.state)"


def phone10_sql(column: str) -> str:
    """SQL for the last 10 digits of a stored phone number."""
    return f"RIGHT(REGEXP_REPLACE({column}, '[^0-9]', '', 'g'), 10)"


# Each contact linked to an account, one row per number (mobile and phone)
CONTACT_PHONES_SQL = """
    contacts_merged c
    JOIN accounts_merged a ON a.id = c.account_id
    CROSS JOIN LATERAL (VALUES (c.mobile), (c.phone)) AS v(raw)
"""


def clean_text(val: Any) -> str:
    s = str(val or "").strip()
    return "" if s.lower() in ("undefined", "null", "none") else s


def parse_filter_datetime(
    dt_str: str | None, is_end_of_day: bool = False
) -> datetime | None:
    if not dt_str or not str(dt_str).strip():
        return None
    s = str(dt_str).strip()
    try:
        if "T" in s and ("+" in s or "-" in s[10:] or "Z" in s):
            clean_s = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean_s)
            return dt.astimezone(UTC).replace(tzinfo=None)

        s_clean = s.replace("T", " ")
        if len(s_clean) == 10:  # YYYY-MM-DD
            s_full = f"{s_clean} 23:59:59" if is_end_of_day else f"{s_clean} 00:00:00"
        elif len(s_clean) == 16:  # YYYY-MM-DD HH:MM
            s_full = f"{s_clean}:59" if is_end_of_day else f"{s_clean}:00"
        elif len(s_clean) >= 19:  # YYYY-MM-DD HH:MM:SS
            s_full = s_clean[:19]
        else:
            return None

        dt_local = datetime.strptime(s_full, "%Y-%m-%d %H:%M:%S")
        # Treat as IST (UTC+05:30), convert to naive UTC datetime
        return dt_local - timedelta(hours=5, minutes=30)
    except Exception as e:
        logger.warning("Error parsing filter datetime %s: %s", dt_str, e)
        return None


def normalize_call_type_str(act_type: Any) -> str:
    s = str(act_type or "").lower().strip()
    if "miss" in s:
        return "missed"
    if "incom" in s or "received" in s:
        return "incoming"
    if "out" in s or "dial" in s:
        return "outgoing"
    return "outgoing"


def normalize_whatsapp_type_str(act_type: Any) -> str:
    s = str(act_type or "").lower().strip()
    if "incom" in s or "received" in s:
        return "incoming"
    if "out" in s or "sent" in s:
        return "outgoing"
    return "outgoing"


def calculate_relative_time(raw_ts: Any) -> str:
    if not raw_ts:
        return ""
    try:
        now = datetime.now(UTC)
        if isinstance(raw_ts, datetime):
            dt = raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=UTC)
        elif isinstance(raw_ts, str):
            clean_str = raw_ts.replace("Z", "+00:00")
            try:
                dt = datetime.fromisoformat(clean_str)
            except Exception:
                dt = datetime.strptime(clean_str, "%d/%m/%Y %H:%M:%S").replace(
                    tzinfo=UTC
                )
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        else:
            return ""
        diff = now - dt
        diff_sec = int(diff.total_seconds())
        if diff_sec < 0:
            return "Just now"
        if diff_sec < 60:
            return f"{diff_sec}s"
        diff_min = diff_sec // 60
        if diff_min < 60:
            return f"{diff_min}m"
        diff_hours = diff_min // 60
        if diff_hours < 24:
            return f"{diff_hours}h"
        diff_days = diff_hours // 24
        if diff_days < 30:
            return f"{diff_days}d"
        diff_months = diff_days // 30
        if diff_months < 12:
            return f"{diff_months}mo"
        return f"{diff_months // 12}y"
    except Exception:
        return ""


# @router.post("/telecrm/sync-all")
# def sync_all_telecrm(
#     mongo_db: Database = Depends(get_mongodb),
# ):
#     try:
#         result = sync_all_telecrm_leads(mongo_db)
#         return result
#     except Exception as e:
#         raise HTTPException(
#             status_code=500,
#             detail=str(e),
#         )


# @router.post("/telecrm/sync-yesterday")
# def sync_yesterday_telecrm(
#     target_date: date | None = Query(
#         default=None,
#         description="Optional date (YYYY-MM-DD) to sync. Defaults to yesterday.",
#     ),
#     mongo_db: Database = Depends(get_mongodb),
# ):
#     try:
#         result = sync_yesterday_telecrm_leads(
#             target_date=target_date,
#             mongo_db=mongo_db,
#         )
#         return result
#     except Exception as e:
#         raise HTTPException(
#             status_code=500,
#             detail=str(e),
#         )


@router.post("/call-details")
def add_call_details(
    payload: dict[str, Any],
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        doc = payload.copy()
        doc["created_at"] = datetime.now(UTC)

        result = mongo_db["test-tele-crm"].insert_one(doc)
        doc["_id"] = str(result.inserted_id)
        doc["created_at"] = doc["created_at"].isoformat()

        return {
            "status": "success",
            "message": "Call details saved successfully",
            "inserted_id": doc["_id"],
            "data": doc,
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save call details: {e!s}",
        )


@router.get("/call-details")
def get_telecrm_activities(
    phone: str = Query(..., description="Account phone number to look up"),
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        raw_phone = str(phone or "").strip()
        clean_digits = "".join(filter(str.isdigit, raw_phone))
        phone_10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
        if not phone_10:
            return {
                "status": "success",
                "count": 0,
                "data": [],
            }

        q_filters: list[dict[str, Any]] = [
            {"lead_phone": {"$regex": f"{phone_10}$"}},
            {"phone": {"$regex": f"{phone_10}$"}},
        ]
        if phone_10.isdigit():
            q_filters.append({"lead_phone": int(phone_10)})
            q_filters.append({"phone": int(phone_10)})

        coll = mongo_db["test-tele-crm"]
        call_docs = list(
            coll.find({"$or": q_filters}).sort([("created_at", -1), ("_id", -1)])
        )

        activities = []
        for doc in call_docs:
            doc_id = str(doc.get("_id", ""))
            lead_id = clean_text(doc.get("lead_id"))
            telecrm_url = (
                f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2/overlay/l/{lead_id}"
                if lead_id
                else None
            )

            raw_type = doc.get("call_type") or doc.get("type") or "Outgoing Call"
            c_type = normalize_call_type_str(raw_type)

            raw_duration = clean_text(doc.get("duration")) or "0"
            dur_str = (
                f"{raw_duration}s" if not raw_duration.endswith("s") else raw_duration
            )

            call_recording_url = (
                clean_text(doc.get("call_recording_url")) or telecrm_url or ""
            )
            creation_timestamp = clean_text(doc.get("creation_timestamp"))
            created_at_val = doc.get("created_at")
            if isinstance(created_at_val, datetime):
                created_at_str = created_at_val.isoformat()
            else:
                created_at_str = clean_text(created_at_val)

            display_ts = creation_timestamp or created_at_str

            actor_employee_email = (
                clean_text(doc.get("actor_employee_email"))
                or clean_text(doc.get("my_name"))
                or ""
            )
            lead_name = clean_text(doc.get("lead_name"))
            lead_phone = clean_text(doc.get("lead_phone")) or clean_text(
                doc.get("phone")
            )
            call_status = clean_text(doc.get("status")) or "Yet to be Dialed"
            callback_dt = clean_text(doc.get("call_back_date_time"))
            call_note = clean_text(doc.get("call_note"))
            user_note_text = call_note or clean_text(doc.get("user_note"))
            system_note_text = clean_text(doc.get("system_note"))

            rel_time = calculate_relative_time(created_at_val or creation_timestamp)

            item = {
                "id": doc_id,
                "telecrm_url": telecrm_url,
                "relative_time": rel_time or "1d",
                "call_action": {
                    "type": c_type,
                    "duration": dur_str,
                    "creation_timestamp": display_ts,
                    "feedback": call_status,
                    "call_recording_url": call_recording_url,
                    "actor_employee_email": actor_employee_email,
                },
                "leads": {
                    "lead_id": lead_id,
                    "name": lead_name,
                    "alternate_phone": lead_phone,
                    "status": call_status,
                    "callback_date_time": callback_dt or None,
                    "lead_assignee": clean_text(doc.get("my_name")),
                    "assignee_email": actor_employee_email,
                },
                "status": call_status,
                "user_note": {
                    "text": user_note_text,
                    "actor_employee_email": actor_employee_email,
                },
                "system_note": {
                    "text": system_note_text,
                },
                # Flat properties directly from test-tele-crm
                "lead_name": lead_name,
                "lead_phone": lead_phone,
                "lead_id": lead_id,
                "call_type": raw_type,
                "status": call_status,
                "call_back_date_time": callback_dt,
                "my_name": clean_text(doc.get("my_name")),
                "creation_timestamp": display_ts,
                "call_recording_url": call_recording_url,
                "call_note": call_note,
                "duration": raw_duration,
                "actor_employee_email": actor_employee_email,
                "type": raw_type,
                "created_at": created_at_str,
            }
            activities.append(item)

        return {
            "status": "success",
            "count": len(activities),
            "data": activities,
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch call details: {e!s}",
        )


@router.get("/whatsapp-details")
@router.get("/whatsapp-activity")
def get_telecrm_whatsapp_activities(
    phone: str = Query(..., description="Account phone number to look up"),
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        raw_phone = str(phone or "").strip()
        clean_digits = "".join(filter(str.isdigit, raw_phone))
        phone_10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
        if not phone_10:
            return {
                "status": "success",
                "count": 0,
                "data": [],
            }

        q_filters: list[dict[str, Any]] = [
            {"lead_phone": {"$regex": f"{phone_10}$"}},
            {"phone": {"$regex": f"{phone_10}$"}},
        ]
        if phone_10.isdigit():
            q_filters.append({"lead_phone": int(phone_10)})
            q_filters.append({"phone": int(phone_10)})

        coll = mongo_db["telecrm-whatsapp"]
        wa_docs = list(
            coll.find({"$or": q_filters}).sort([("created_at", -1), ("_id", -1)])
        )

        activities = []
        for doc in wa_docs:
            doc_id = str(doc.get("_id", ""))
            lead_id = clean_text(doc.get("lead_id"))
            telecrm_url = (
                f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2/overlay/l/{lead_id}"
                if lead_id
                else (
                    f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2?search={doc.get('lead_phone') or ''}"
                    if doc.get("lead_phone")
                    else None
                )
            )

            raw_type = clean_text(doc.get("type")) or "OUTGOING_WHATSAPP_MSG"
            c_type = normalize_whatsapp_type_str(raw_type)

            message_text = clean_text(doc.get("messageText")) or clean_text(
                doc.get("wa_msg_txt")
            )
            msg_type_val = (
                clean_text(doc.get("msgType"))
                or clean_text(doc.get("wa_msg_type"))
                or "TEXT"
            )
            wa_msg_type_val = clean_text(doc.get("wa_msg_type")) or msg_type_val
            wa_msg_txt_val = clean_text(doc.get("wa_msg_txt")) or message_text

            created_on_val = clean_text(doc.get("created_on"))
            creation_timestamp = clean_text(doc.get("creation_timestamp"))
            created_at_val = doc.get("created_at")
            if isinstance(created_at_val, datetime):
                created_at_str = created_at_val.isoformat()
            else:
                created_at_str = clean_text(created_at_val)

            display_ts = creation_timestamp or created_on_val or created_at_str
            rel_time = calculate_relative_time(
                created_at_val or creation_timestamp or created_on_val
            )

            assignee_phone = clean_text(doc.get("assignee_phone_number"))
            assignee_email = clean_text(doc.get("assignee_email")) or clean_text(
                doc.get("actor_employee_email")
            )
            lead_assignee = clean_text(doc.get("lead_assignee")) or clean_text(
                doc.get("my_name")
            )

            item = {
                "id": doc_id,
                "_id": doc_id,
                "lead_id": lead_id,
                "lead_name": clean_text(doc.get("lead_name")),
                "lead_phone": clean_text(doc.get("lead_phone"))
                or clean_text(doc.get("phone")),
                "type": raw_type,
                "normalized_type": c_type,
                "messageText": message_text,
                "msgType": msg_type_val,
                "wa_msg_type": wa_msg_type_val,
                "wa_msg_txt": wa_msg_txt_val,
                "created_on": created_on_val,
                "creation_timestamp": display_ts,
                "created_at": created_at_str,
                "relative_time": rel_time or "1d",
                "assignee_phone_number": assignee_phone,
                "assignee_email": assignee_email,
                "lead_assignee": lead_assignee,
                "actor_employee_email": clean_text(doc.get("actor_employee_email")),
                "my_name": clean_text(doc.get("my_name")),
                "status": clean_text(doc.get("status")),
                "telecrm_url": telecrm_url,
                "url": clean_text(doc.get("url"))
                or clean_text(doc.get("wa_action_url")),
            }
            activities.append(item)

        return {
            "status": "success",
            "count": len(activities),
            "data": activities,
        }
    except Exception as e:
        logger.exception("Failed to fetch whatsapp activities")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch whatsapp activities: {e!s}",
        )


@router.get("/recordings")
@router.get("/call-recordings")
def get_call_recordings_list(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page"),
    search: str | None = Query(
        default=None,
        description="Search account name, lead name, phone number, or employee email",
    ),
    call_type: str | None = Query(
        default=None,
        description="Filter by call type: all, outgoing, incoming, missed",
    ),
    user: str | None = Query(
        default=None,
        description="Filter by user email / caller",
    ),
    from_date: str | None = Query(
        default=None,
        description="Start date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    to_date: str | None = Query(
        default=None,
        description="End date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    db: Session = Depends(get_db),
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        filter_conditions: list[dict[str, Any]] = []

        # 1. Call type filter
        if call_type and call_type.strip().lower() not in ("all", ""):
            c_lower = call_type.strip().lower()
            if "miss" in c_lower:
                filter_conditions.append(
                    {
                        "$or": [
                            {"call_type": {"$regex": "miss", "$options": "i"}},
                            {"type": {"$regex": "miss", "$options": "i"}},
                        ]
                    }
                )
            elif "incom" in c_lower or "rec" in c_lower or c_lower == "incoming":
                filter_conditions.append(
                    {
                        "$or": [
                            {
                                "call_type": {
                                    "$regex": "incom|received",
                                    "$options": "i",
                                }
                            },
                            {"type": {"$regex": "incom|received", "$options": "i"}},
                        ]
                    }
                )
            elif "out" in c_lower or "dial" in c_lower or c_lower == "outgoing":
                filter_conditions.append(
                    {
                        "$or": [
                            {"call_type": {"$regex": "out|dial", "$options": "i"}},
                            {"type": {"$regex": "out|dial", "$options": "i"}},
                        ]
                    }
                )
            else:
                filter_conditions.append(
                    {
                        "$or": [
                            {"call_type": {"$regex": c_lower, "$options": "i"}},
                            {"type": {"$regex": c_lower, "$options": "i"}},
                        ]
                    }
                )

        # 2. Search query filter
        if search and search.strip():
            s = search.strip()
            s_clean_digits = "".join(filter(str.isdigit, s))
            search_or: list[dict[str, Any]] = [
                {"lead_name": {"$regex": s, "$options": "i"}},
                {"lead_phone": {"$regex": s, "$options": "i"}},
                {"phone": {"$regex": s, "$options": "i"}},
                {"actor_employee_email": {"$regex": s, "$options": "i"}},
                {"my_name": {"$regex": s, "$options": "i"}},
            ]

            if s_clean_digits:
                search_or.append({"lead_phone": {"$regex": f"{s_clean_digits[-10:]}$"}})
                search_or.append({"phone": {"$regex": f"{s_clean_digits[-10:]}$"}})

            # Also search accounts_merged for matching account_name
            try:
                acc_query = text("""
                    SELECT RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) as phone_10
                    FROM accounts_merged
                    WHERE account_name ILIKE :search
                    LIMIT 50
                """)
                matching_acc_rows = db.execute(
                    acc_query, {"search": f"%{s}%"}
                ).fetchall()
                acc_phones = [r.phone_10 for r in matching_acc_rows if r.phone_10]
                for p10 in acc_phones:
                    search_or.append({"lead_phone": {"$regex": f"{p10}$"}})
                    search_or.append({"phone": {"$regex": f"{p10}$"}})
            except Exception as search_err:
                logger.warning(
                    "Error searching accounts in tele-crm recordings: %s", search_err
                )

            filter_conditions.append({"$or": search_or})

        # 3. User filter
        if user and user.strip().lower() not in ("all", ""):
            u_clean = user.strip()
            prefix = u_clean.split("@")[0] if "@" in u_clean else u_clean
            filter_conditions.append(
                {
                    "$or": [
                        {
                            "actor_employee_email": {
                                "$regex": f"^{prefix}",
                                "$options": "i",
                            }
                        },
                        {"my_name": {"$regex": f"^{prefix}", "$options": "i"}},
                        {"actor_employee_email": {"$regex": u_clean, "$options": "i"}},
                    ]
                }
            )

        # 4. Period / Date & Time range filter
        created_at_filter: dict[str, Any] = {}
        start_utc = parse_filter_datetime(from_date, is_end_of_day=False)
        if start_utc:
            created_at_filter["$gte"] = start_utc

        end_utc = parse_filter_datetime(to_date, is_end_of_day=True)
        if end_utc:
            created_at_filter["$lte"] = end_utc

        if created_at_filter:
            filter_conditions.append({"created_at": created_at_filter})

        mongo_query = {"$and": filter_conditions} if filter_conditions else {}

        coll = mongo_db["test-tele-crm"]
        total_count = coll.count_documents(mongo_query)
        total_pages = math.ceil(total_count / limit) if total_count > 0 else 1

        skip = (page - 1) * limit
        cursor = (
            coll.find(mongo_query)
            .sort([("created_at", -1), ("_id", -1)])
            .skip(skip)
            .limit(limit)
        )
        call_docs = list(cursor)

        # 3. Extract 10-digit phones for the current batch
        doc_phone_10_map: dict[str, str] = {}
        for doc in call_docs:
            raw_p = str(doc.get("lead_phone") or doc.get("phone") or "").strip()
            clean_digits = "".join(filter(str.isdigit, raw_p))
            p10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
            if p10:
                doc_phone_10_map[str(doc["_id"])] = p10

        distinct_10 = list(set(doc_phone_10_map.values()))
        account_map: dict[str, dict[str, Any]] = {}
        if distinct_10:
            acc_sql = text("""
                SELECT id, account_name, RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) AS phone_10
                FROM accounts_merged
                WHERE RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) IN :phones
            """)
            rows = db.execute(acc_sql, {"phones": tuple(distinct_10)}).fetchall()
            for r in rows:
                if r.phone_10 not in account_map or (
                    not account_map[r.phone_10]["account_name"] and r.account_name
                ):
                    account_map[r.phone_10] = {
                        "id": r.id,
                        "account_name": r.account_name or "",
                    }

        # 4. Build output list
        recordings = []
        for doc in call_docs:
            doc_id = str(doc.get("_id", ""))
            p10 = doc_phone_10_map.get(doc_id)
            acc_info = account_map.get(p10) if p10 else None

            lead_id = clean_text(doc.get("lead_id"))
            telecrm_url = (
                f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2/overlay/l/{lead_id}"
                if lead_id
                else (
                    f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2?search={doc.get('lead_phone') or ''}"
                    if doc.get("lead_phone")
                    else None
                )
            )

            raw_type = doc.get("call_type") or doc.get("type") or "Outgoing Call"
            c_type = normalize_call_type_str(raw_type)

            raw_duration = clean_text(doc.get("duration")) or "0"
            call_recording_url = clean_text(doc.get("call_recording_url"))
            creation_timestamp = clean_text(doc.get("creation_timestamp"))
            created_at_val = doc.get("created_at")
            if isinstance(created_at_val, datetime):
                created_at_str = created_at_val.isoformat()
            else:
                created_at_str = clean_text(created_at_val)

            display_ts = creation_timestamp or created_at_str

            actor_employee_email = (
                clean_text(doc.get("actor_employee_email"))
                or clean_text(doc.get("my_name"))
                or ""
            )
            lead_name = clean_text(doc.get("lead_name"))
            lead_phone = clean_text(doc.get("lead_phone")) or clean_text(
                doc.get("phone")
            )
            call_status = clean_text(doc.get("status")) or "Yet to be Dialed"
            callback_dt = clean_text(doc.get("call_back_date_time"))
            call_note = clean_text(doc.get("call_note"))

            recordings.append(
                {
                    "id": doc_id,
                    "account_id": str(acc_info["id"]) if acc_info else None,
                    "account_name": acc_info["account_name"] if acc_info else None,
                    "telecrm_name": lead_name,
                    "lead_id": lead_id,
                    "telecrm_url": telecrm_url,
                    "lead_phone": lead_phone,
                    "call_type": raw_type,
                    "normalized_call_type": c_type,
                    "actor_employee_email": actor_employee_email,
                    "creation_timestamp": display_ts,
                    "created_at": created_at_str,
                    "relative_time": calculate_relative_time(
                        created_at_val or creation_timestamp
                    ),
                    "duration": raw_duration,
                    "call_recording_url": call_recording_url,
                    "call_note": call_note,
                    "status": call_status,
                    "call_back_date_time": callback_dt,
                }
            )

        return {
            "status": "success",
            "data": recordings,
            "pagination": {
                "total": total_count,
                "page": page,
                "limit": limit,
                "total_pages": total_pages,
            },
        }
    except Exception as e:
        logger.exception("Failed to fetch call recordings")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch call recordings: {e!s}",
        )


@router.get("/whatsapp-records")
@router.get("/whatsapp")
@router.get("/telecrm-whatsapp")
def get_whatsapp_records_list(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page"),
    search: str | None = Query(
        default=None,
        description="Search account name, lead name, phone number, message text, or user",
    ),
    type: str | None = Query(
        default=None,
        description="Filter by message type / direction: all, outgoing, incoming",
    ),
    msg_type: str | None = Query(
        default=None,
        description="Filter by msgType / wa_msg_type: all, TEXT, IMAGE",
    ),
    user: str | None = Query(
        default=None,
        description="Filter by user email, phone or assignee",
    ),
    from_date: str | None = Query(
        default=None,
        description="Start date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    to_date: str | None = Query(
        default=None,
        description="End date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    db: Session = Depends(get_db),
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        filter_conditions: list[dict[str, Any]] = []

        # 1. Type / direction filter
        if type and type.strip().lower() not in ("all", ""):
            t_lower = type.strip().lower()
            if "out" in t_lower or "sent" in t_lower:
                filter_conditions.append(
                    {
                        "$or": [
                            {"type": {"$regex": "out|sent", "$options": "i"}},
                            {"direction": {"$regex": "out|sent", "$options": "i"}},
                        ]
                    }
                )
            elif "incom" in t_lower or "rec" in t_lower:
                filter_conditions.append(
                    {
                        "$or": [
                            {"type": {"$regex": "incom|rec", "$options": "i"}},
                            {"direction": {"$regex": "incom|rec", "$options": "i"}},
                        ]
                    }
                )
            else:
                filter_conditions.append(
                    {
                        "$or": [
                            {"type": {"$regex": t_lower, "$options": "i"}},
                            {"direction": {"$regex": t_lower, "$options": "i"}},
                        ]
                    }
                )

        # 2. Msg type filter (TEXT, IMAGE, etc.)
        if msg_type and msg_type.strip().lower() not in ("all", ""):
            mt_clean = msg_type.strip()
            filter_conditions.append(
                {
                    "$or": [
                        {"msgType": {"$regex": mt_clean, "$options": "i"}},
                        {"wa_msg_type": {"$regex": mt_clean, "$options": "i"}},
                    ]
                }
            )

        # 3. Search query filter
        if search and search.strip():
            s = search.strip()
            s_clean_digits = "".join(filter(str.isdigit, s))
            search_or: list[dict[str, Any]] = [
                {"lead_name": {"$regex": s, "$options": "i"}},
                {"lead_phone": {"$regex": s, "$options": "i"}},
                {"phone": {"$regex": s, "$options": "i"}},
                {"messageText": {"$regex": s, "$options": "i"}},
                {"wa_msg_txt": {"$regex": s, "$options": "i"}},
                {"assignee_phone_number": {"$regex": s, "$options": "i"}},
                {"assignee_email": {"$regex": s, "$options": "i"}},
                {"lead_assignee": {"$regex": s, "$options": "i"}},
                {"actor_employee_email": {"$regex": s, "$options": "i"}},
                {"my_name": {"$regex": s, "$options": "i"}},
                {"type": {"$regex": s, "$options": "i"}},
            ]

            if s_clean_digits:
                search_or.append({"lead_phone": {"$regex": f"{s_clean_digits[-10:]}$"}})
                search_or.append({"phone": {"$regex": f"{s_clean_digits[-10:]}$"}})
                search_or.append(
                    {"assignee_phone_number": {"$regex": f"{s_clean_digits[-10:]}$"}}
                )

            # Search accounts_merged for matching account_name
            try:
                acc_query = text("""
                    SELECT RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) as phone_10
                    FROM accounts_merged
                    WHERE account_name ILIKE :search
                    LIMIT 50
                """)
                matching_acc_rows = db.execute(
                    acc_query, {"search": f"%{s}%"}
                ).fetchall()
                acc_phones = [r.phone_10 for r in matching_acc_rows if r.phone_10]
                for p10 in acc_phones:
                    search_or.append({"lead_phone": {"$regex": f"{p10}$"}})
                    search_or.append({"phone": {"$regex": f"{p10}$"}})
            except Exception as search_err:
                logger.warning(
                    "Error searching accounts in tele-crm whatsapp: %s", search_err
                )

            filter_conditions.append({"$or": search_or})

        # 4. User filter
        if user and user.strip().lower() not in ("all", ""):
            u_clean = user.strip()
            prefix = u_clean.split("@")[0] if "@" in u_clean else u_clean
            u_digits = "".join(filter(str.isdigit, u_clean))
            user_or: list[dict[str, Any]] = [
                {"assignee_email": {"$regex": u_clean, "$options": "i"}},
                {"assignee_email": {"$regex": f"^{prefix}", "$options": "i"}},
                {"actor_employee_email": {"$regex": u_clean, "$options": "i"}},
                {"actor_employee_email": {"$regex": f"^{prefix}", "$options": "i"}},
                {"lead_assignee": {"$regex": prefix, "$options": "i"}},
                {"my_name": {"$regex": prefix, "$options": "i"}},
            ]
            if u_digits and len(u_digits) >= 10:
                user_or.append(
                    {"assignee_phone_number": {"$regex": f"{u_digits[-10:]}$"}}
                )
            filter_conditions.append({"$or": user_or})

        # 5. Period / Date & Time range filter
        created_at_filter: dict[str, Any] = {}
        start_utc = parse_filter_datetime(from_date, is_end_of_day=False)
        if start_utc:
            created_at_filter["$gte"] = start_utc

        end_utc = parse_filter_datetime(to_date, is_end_of_day=True)
        if end_utc:
            created_at_filter["$lte"] = end_utc

        if created_at_filter:
            filter_conditions.append({"created_at": created_at_filter})

        mongo_query = {"$and": filter_conditions} if filter_conditions else {}

        coll = mongo_db["telecrm-whatsapp"]
        total_count = coll.count_documents(mongo_query)
        total_pages = math.ceil(total_count / limit) if total_count > 0 else 1

        skip = (page - 1) * limit
        cursor = (
            coll.find(mongo_query)
            .sort([("created_at", -1), ("_id", -1)])
            .skip(skip)
            .limit(limit)
        )
        wa_docs = list(cursor)

        # 6. Extract 10-digit phones for the current batch
        doc_phone_10_map: dict[str, str] = {}
        for doc in wa_docs:
            raw_p = str(doc.get("lead_phone") or doc.get("phone") or "").strip()
            clean_digits = "".join(filter(str.isdigit, raw_p))
            p10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
            if p10:
                doc_phone_10_map[str(doc["_id"])] = p10

        distinct_10 = list(set(doc_phone_10_map.values()))
        account_map: dict[str, dict[str, Any]] = {}
        if distinct_10:
            acc_sql = text("""
                SELECT id, account_name, RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) AS phone_10
                FROM accounts_merged
                WHERE RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) IN :phones
            """)
            rows = db.execute(acc_sql, {"phones": tuple(distinct_10)}).fetchall()
            for r in rows:
                if r.phone_10 not in account_map or (
                    not account_map[r.phone_10]["account_name"] and r.account_name
                ):
                    account_map[r.phone_10] = {
                        "id": r.id,
                        "account_name": r.account_name or "",
                    }

        # 7. Build output list
        records = []
        for doc in wa_docs:
            doc_id = str(doc.get("_id", ""))
            p10 = doc_phone_10_map.get(doc_id)
            acc_info = account_map.get(p10) if p10 else None

            lead_id = clean_text(doc.get("lead_id"))
            telecrm_url = (
                f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2/overlay/l/{lead_id}"
                if lead_id
                else (
                    f"https://next.telecrm.in/6a8c537f3aeed414e38866a5/views/all-leads-v2?search={doc.get('lead_phone') or ''}"
                    if doc.get("lead_phone")
                    else None
                )
            )

            raw_type = clean_text(doc.get("type")) or "OUTGOING_WHATSAPP_MSG"
            c_type = normalize_whatsapp_type_str(raw_type)

            message_text = clean_text(doc.get("messageText")) or clean_text(
                doc.get("wa_msg_txt")
            )
            msg_type_val = (
                clean_text(doc.get("msgType"))
                or clean_text(doc.get("wa_msg_type"))
                or "TEXT"
            )
            wa_msg_type_val = clean_text(doc.get("wa_msg_type")) or msg_type_val
            wa_msg_txt_val = clean_text(doc.get("wa_msg_txt")) or message_text

            created_on_val = clean_text(doc.get("created_on"))
            creation_timestamp = clean_text(doc.get("creation_timestamp"))
            created_at_val = doc.get("created_at")
            if isinstance(created_at_val, datetime):
                created_at_str = created_at_val.isoformat()
            else:
                created_at_str = clean_text(created_at_val)

            display_ts = creation_timestamp or created_on_val or created_at_str
            rel_time = calculate_relative_time(
                created_at_val or creation_timestamp or created_on_val
            )

            assignee_phone_number = clean_text(doc.get("assignee_phone_number"))
            assignee_email = clean_text(doc.get("assignee_email")) or clean_text(
                doc.get("actor_employee_email")
            )
            lead_assignee = clean_text(doc.get("lead_assignee")) or clean_text(
                doc.get("my_name")
            )

            records.append(
                {
                    "id": doc_id,
                    "account_id": str(acc_info["id"]) if acc_info else None,
                    "account_name": acc_info["account_name"] if acc_info else None,
                    "telecrm_name": clean_text(doc.get("lead_name")),
                    "lead_name": clean_text(doc.get("lead_name")),
                    "lead_id": lead_id,
                    "telecrm_url": telecrm_url,
                    "lead_phone": clean_text(doc.get("lead_phone"))
                    or clean_text(doc.get("phone")),
                    "type": raw_type,
                    "normalized_type": c_type,
                    "messageText": message_text,
                    "msgType": msg_type_val,
                    "wa_msg_type": wa_msg_type_val,
                    "wa_msg_txt": wa_msg_txt_val,
                    "created_on": created_on_val,
                    "creation_timestamp": display_ts,
                    "created_at": created_at_str,
                    "relative_time": rel_time,
                    "assignee_phone_number": assignee_phone_number,
                    "assignee_email": assignee_email,
                    "lead_assignee": lead_assignee,
                    "actor_employee_email": clean_text(doc.get("actor_employee_email")),
                    "my_name": clean_text(doc.get("my_name")),
                    "status": clean_text(doc.get("status")),
                    "url": clean_text(doc.get("url"))
                    or clean_text(doc.get("wa_action_url")),
                }
            )

        return {
            "status": "success",
            "data": records,
            "pagination": {
                "total": total_count,
                "page": page,
                "limit": limit,
                "total_pages": total_pages,
            },
        }
    except Exception as e:
        logger.exception("Failed to fetch whatsapp records")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch whatsapp records: {e!s}",
        )


@router.post("/whatsapp-details")
def add_whatsapp_details(
    payload: dict[str, Any],
    mongo_db: Database = Depends(get_mongodb),
):
    try:
        doc = payload.copy()
        doc["created_at"] = datetime.now(UTC)

        result = mongo_db["telecrm-whatsapp"].insert_one(doc)
        doc["_id"] = str(result.inserted_id)
        doc["created_at"] = doc["created_at"].isoformat()

        return {
            "status": "success",
            "message": "Whatsapp details saved successfully",
            "inserted_id": doc["_id"],
            "data": doc,
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save whatsapp details: {e!s}",
        )


@router.get("/broadcast-templates")
def get_broadcast_templates_list(
    db: Session = Depends(get_db),
    mongo_db: Database = Depends(get_mongodb),
):
    """
    Fetch all distinct template names available across:
    1. PostgreSQL whatsapp_template_responses
    2. MongoDB messages content.template_name
    3. MongoDB templates collection
    """
    try:
        template_set = set()

        # 1. Postgres responses
        try:
            resp_sql = text("SELECT DISTINCT template_name FROM whatsapp_template_responses WHERE template_name IS NOT NULL")
            resp_rows = db.execute(resp_sql).fetchall()
            for r in resp_rows:
                t = clean_text(r[0])
                if t and t != "unknown_template":
                    template_set.add(t)
        except Exception as e:
            logger.warning("Error getting templates from whatsapp_template_responses: %s", e)

        # 2. MongoDB messages
        try:
            msg_templates = mongo_db["messages"].distinct("content.template_name")
            for mt in msg_templates:
                t = clean_text(mt)
                if t:
                    template_set.add(t)
        except Exception as e:
            logger.warning("Error getting templates from messages: %s", e)

        # 3. MongoDB templates collection
        try:
            tmpl_docs = mongo_db["templates"].find({}, {"name": 1})
            for td in tmpl_docs:
                t = clean_text(td.get("name"))
                if t:
                    template_set.add(t)
        except Exception as e:
            logger.warning("Error getting templates from templates collection: %s", e)

        sorted_templates = sorted(list(template_set), key=lambda x: x.lower())
        return {
            "status": "success",
            "data": sorted_templates,
        }
    except Exception as e:
        logger.exception("Failed to fetch broadcast templates")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch broadcast templates: {e!s}",
        )


@router.get("/broadcast-messages")
@router.get("/broadcast-whatsapp")
def get_broadcast_messages_list(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page"),
    search: str | None = Query(
        default=None,
        description="Search account name, customer name, phone number, template name, or message text",
    ),
    type: str | None = Query(
        default=None,
        description="Filter by message direction: all, outgoing/outbound, incoming/inbound",
    ),
    msg_type: str | None = Query(
        default=None,
        description="Filter by msg format/type: all, template, text, image, audio, interactive_reply",
    ),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        description="Filter by message delivery status: all, sent, delivered, read, failed, received, sent_to_meta",
    ),
    template_filter: str | None = Query(
        default=None,
        alias="template_name",
        description="Filter messages for customers who responded to this specific template",
    ),
    interested_status: str | None = Query(
        default=None,
        alias="interested_status",
        description="Filter by response intent: 'interested', 'not_interested', 'responded'",
    ),
    response_scope: str | None = Query(
        default="all",
        description="When template_name or interested_status is selected: 'all' (all messages of responded customers) or 'replies_only' (only inbound replies)",
    ),
    from_date: str | None = Query(
        default=None,
        description="Start date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    to_date: str | None = Query(
        default=None,
        description="End date or datetime (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)",
    ),
    failure_reason: str | None = Query(
        default=None,
        description="Filter failed messages by reason: 'ecosystem_engagement' (Meta error 131049)",
    ),
    state: str | None = Query(
        default=None,
        description="Only messages whose phone matches a CRM account in this state",
    ),
    include_account_details: bool = Query(
        default=False,
        description="Add the matched CRM account's details to each record (used by export)",
    ),
    db: Session = Depends(get_db),
    mongo_db: Database = Depends(get_mongodb),
):
    """
    Fetch broadcast and WhatsApp messages from the MongoDB 'messages' collection.
    Enriches with customer names from 'conversations', template content from 'templates',
    and matching CRM accounts from postgres 'accounts_merged'.
    Supports filtering by responded template name, interested accounts ('interested' vs 'not_interested'),
    and response scope ('all' vs 'replies_only').
    """
    try:
        filter_conditions: list[dict[str, Any]] = []

        # 1. Direction / Type Filter
        if type and type.strip().lower() not in ("all", ""):
            t_lower = type.strip().lower()
            if "out" in t_lower or "sent" in t_lower:
                filter_conditions.append({"direction": "outbound"})
            elif "in" in t_lower or "rec" in t_lower:
                filter_conditions.append({"direction": "inbound"})
            else:
                filter_conditions.append({"direction": t_lower})

        # 2. Message Format / Type Filter (template, text, image, audio, etc.)
        if msg_type and msg_type.strip().lower() not in ("all", ""):
            mt_clean = msg_type.strip().lower()
            filter_conditions.append({"type": {"$regex": f"^{mt_clean}$", "$options": "i"}})

        # 3. Status Filter
        if status_filter and status_filter.strip().lower() not in ("all", ""):
            st_clean = status_filter.strip().lower()
            filter_conditions.append({"status": {"$regex": f"^{st_clean}$", "$options": "i"}})

        # 3b. Failure reason filter
        if (failure_reason or "").strip().lower() == "ecosystem_engagement":
            from src.whatsapp.router import ECOSYSTEM_ENGAGEMENT_ERROR_FILTER

            filter_conditions.append({"status": {"$regex": "^failed$", "$options": "i"}})
            filter_conditions.append(ECOSYSTEM_ENGAGEMENT_ERROR_FILTER)

        # 4. Template & Interested Accounts / Responded Customers Filter
        active_template = template_filter.strip() if template_filter and template_filter.strip() not in ("all", "") else None
        active_interested = (interested_status or "").strip().lower()
        if active_interested in ("all", ""):
            active_interested = None
        active_scope = (response_scope or "all").strip().lower()

        if active_template or active_interested:
            try:
                all_resp_sql = text("""
                    SELECT id, customer_phone, inbound_wamid, outbound_wamid, template_name, response_status, button_text, responded_at,
                           RIGHT(REGEXP_REPLACE(customer_phone, '[^0-9]', '', 'g'), 10) AS phone_10
                    FROM whatsapp_template_responses
                    ORDER BY responded_at DESC, id DESC
                """)
                all_responses = db.execute(all_resp_sql).fetchall()
            except Exception as t_err:
                logger.warning("Error fetching template/interested responses for filter: %s", t_err)
                all_responses = []

            try:
                acc_rows = db.execute(text("SELECT RIGHT(REGEXP_REPLACE(phone, '[^0-9]', '', 'g'), 10) AS phone_10 FROM accounts_merged WHERE waba_interested = true")).fetchall()
                waba_interested_phones = set(r.phone_10 for r in acc_rows if r.phone_10)
            except Exception as acc_err:
                logger.warning("Error querying waba_interested accounts: %s", acc_err)
                waba_interested_phones = set()

            phone_latest_resp: dict[str, dict[str, Any]] = {}
            phone_template_resp: dict[tuple[str, str], dict[str, Any]] = {}
            for r in all_responses:
                st = (r.response_status or "").strip().lower()
                is_int = (st == "interested" or ("interest" in st and "not" not in st))
                is_not_int = (st == "not_interested" or ("not" in st and "interest" in st))
                norm_st = "interested" if is_int else ("not_interested" if is_not_int else st)
                info = {
                    "template_name": clean_text(r.template_name),
                    "response_status": norm_st,
                    "inbound_wamid": clean_text(r.inbound_wamid),
                    "phone_10": r.phone_10,
                }
                if r.phone_10:
                    if r.phone_10 not in phone_latest_resp:
                        phone_latest_resp[r.phone_10] = info
                    t_k = (r.phone_10, clean_text(r.template_name))
                    if t_k not in phone_template_resp:
                        phone_template_resp[t_k] = info

            if active_template and active_interested:
                matching_wamids = set()
                matching_phones = set()
                for r in all_responses:
                    if clean_text(r.template_name) == active_template:
                        st = (r.response_status or "").strip().lower()
                        matches = False
                        if active_interested == "interested":
                            matches = (st == "interested" or ("interest" in st and "not" not in st))
                        elif active_interested in ("not_interested", "not-interested", "notinterested", "not interested"):
                            matches = (st == "not_interested" or ("not" in st and "interest" in st))
                        elif active_interested in ("responded", "all_responded"):
                            matches = bool(st)

                        if matches:
                            if r.inbound_wamid:
                                matching_wamids.add(clean_text(r.inbound_wamid))
                            if r.phone_10:
                                matching_phones.add(r.phone_10)

                if not matching_wamids and not matching_phones:
                    filter_conditions.append({"_id": {"$exists": False}})
                else:
                    if active_scope == "replies_only":
                        if matching_wamids:
                            filter_conditions.append({"wamid": {"$in": list(matching_wamids)}})
                        else:
                            filter_conditions.append({"_id": {"$exists": False}})
                    else:
                        ors = []
                        if matching_wamids:
                            ors.append({"wamid": {"$in": list(matching_wamids)}})
                        if matching_phones:
                            p_regex = f"({'|'.join(sorted(matching_phones))})$"
                            ors.append({
                                "content.template_name": active_template,
                                "customer_wa_id": {"$regex": p_regex}
                            })
                        if ors:
                            filter_conditions.append({"$or": ors})
                        else:
                            filter_conditions.append({"_id": {"$exists": False}})

            elif active_template:
                # User wants messages specifically for this template
                tmpl_wamids = set()
                for r in all_responses:
                    if clean_text(r.template_name) == active_template and r.inbound_wamid:
                        tmpl_wamids.add(clean_text(r.inbound_wamid))

                if active_scope == "replies_only":
                    if tmpl_wamids:
                        filter_conditions.append({"wamid": {"$in": list(tmpl_wamids)}})
                    else:
                        filter_conditions.append({"_id": {"$exists": False}})
                else:
                    ors = [{"content.template_name": active_template}]
                    if tmpl_wamids:
                        ors.append({"wamid": {"$in": list(tmpl_wamids)}})
                    filter_conditions.append({"$or": ors})

            elif active_interested:
                target_wamids = set()
                excluded_wamids = set()
                target_phone_templates = set()
                excluded_phone_templates = set()
                target_phones_general = set()

                for (p10, tname), info in phone_template_resp.items():
                    if info["response_status"] == active_interested:
                        target_phone_templates.add((p10, tname))
                    else:
                        excluded_phone_templates.add((p10, tname))

                for r in all_responses:
                    st = (r.response_status or "").strip().lower()
                    is_int = (st == "interested" or ("interest" in st and "not" not in st))
                    is_not_int = (st == "not_interested" or ("not" in st and "interest" in st))
                    w = clean_text(r.inbound_wamid)
                    if w:
                        if active_interested == "interested":
                            if is_int:
                                target_wamids.add(w)
                            elif is_not_int:
                                excluded_wamids.add(w)
                        elif active_interested in ("not_interested", "not-interested", "notinterested", "not interested"):
                            if is_not_int:
                                target_wamids.add(w)
                            elif is_int:
                                excluded_wamids.add(w)

                for p10, info in phone_latest_resp.items():
                    if info["response_status"] == active_interested:
                        target_phones_general.add(p10)

                if active_interested == "interested":
                    for p in waba_interested_phones:
                        latest = phone_latest_resp.get(p)
                        if not latest or latest["response_status"] != "not_interested":
                            target_phones_general.add(p)

                if not target_wamids and not target_phone_templates and not target_phones_general:
                    filter_conditions.append({"_id": {"$exists": False}})
                else:
                    if active_scope == "replies_only":
                        if target_wamids:
                            filter_conditions.append({"wamid": {"$in": list(target_wamids)}})
                        else:
                            filter_conditions.append({"_id": {"$exists": False}})
                    else:
                        ors = []
                        if target_wamids:
                            ors.append({"wamid": {"$in": list(target_wamids)}})

                        for (p10, tname) in target_phone_templates:
                            ors.append({
                                "content.template_name": tname,
                                "customer_wa_id": {"$regex": f"{p10}$"}
                            })

                        if target_phones_general:
                            p_regex = f"({'|'.join(sorted(target_phones_general))})$"
                            general_and: list[dict[str, Any]] = [{"customer_wa_id": {"$regex": p_regex}}]
                            if excluded_wamids:
                                general_and.append({"wamid": {"$nin": list(excluded_wamids)}})
                            if excluded_phone_templates:
                                general_and.append({
                                    "$nor": [
                                        {"customer_wa_id": {"$regex": f"{ep10}$"}, "content.template_name": etname}
                                        for (ep10, etname) in excluded_phone_templates
                                    ]
                                })
                            ors.append({"$and": general_and})

                        if ors:
                            filter_conditions.append({"$or": ors})
                        else:
                            filter_conditions.append({"_id": {"$exists": False}})

        # 5. Search Filter
        if search and search.strip():
            s = search.strip()
            s_clean_digits = "".join(filter(str.isdigit, s))
            s_escaped = s.replace("+", "\\+").replace("*", "\\*").replace("?", "\\?")

            search_or: list[dict[str, Any]] = [
                {"customer_wa_id": {"$regex": s_escaped, "$options": "i"}},
                {"content.text": {"$regex": s_escaped, "$options": "i"}},
                {"content.caption": {"$regex": s_escaped, "$options": "i"}},
                {"content.template_name": {"$regex": s_escaped, "$options": "i"}},
                {"content.rendered.body": {"$regex": s_escaped, "$options": "i"}},
                {"wamid": {"$regex": s_escaped, "$options": "i"}},
            ]

            if s_clean_digits and len(s_clean_digits) >= 4:
                search_or.append({"customer_wa_id": {"$regex": f"{s_clean_digits}$"}})

            # Search in conversation customer_names
            try:
                matched_convs = list(
                    mongo_db["conversations"].find(
                        {"customer_name": {"$regex": s_escaped, "$options": "i"}},
                        {"customer_wa_id": 1},
                    ).limit(50)
                )
                conv_wa_ids = [c["customer_wa_id"] for c in matched_convs if c.get("customer_wa_id")]
                if conv_wa_ids:
                    search_or.append({"customer_wa_id": {"$in": conv_wa_ids}})
            except Exception as conv_err:
                logger.warning("Error searching conversations in broadcast: %s", conv_err)

            # Search in Postgres accounts_merged
            try:
                acc_search_sql = text(f"""
                    (SELECT {phone10_sql("phone")} AS phone_10
                     FROM accounts_merged
                     WHERE account_name ILIKE :search
                     LIMIT 50)
                    UNION
                    (SELECT {phone10_sql("v.raw")} AS phone_10
                     FROM {CONTACT_PHONES_SQL}
                     WHERE (a.account_name ILIKE :search
                            OR CONCAT_WS(' ', c.first_name, c.last_name) ILIKE :search)
                       AND {phone10_sql("v.raw")} <> ''
                     LIMIT 50)
                """)
                acc_rows = db.execute(acc_search_sql, {"search": f"%{s}%"}).fetchall()
                acc_p10s = [r.phone_10 for r in acc_rows if r.phone_10]
                if acc_p10s:
                    for p10 in acc_p10s:
                        search_or.append({"customer_wa_id": {"$regex": f"{p10}$"}})
            except Exception as search_err:
                logger.warning("Error searching accounts in broadcast messages: %s", search_err)

            filter_conditions.append({"$or": search_or})

        # 6. Period / Date & Time range filter
        created_at_filter: dict[str, Any] = {}
        start_utc = parse_filter_datetime(from_date, is_end_of_day=False)
        if start_utc:
            created_at_filter["$gte"] = start_utc

        end_utc = parse_filter_datetime(to_date, is_end_of_day=True)
        if end_utc:
            created_at_filter["$lte"] = end_utc

        if created_at_filter:
            # Check timestamp or created_at; resends also match on the original
            # broadcast time, so a broadcast date shows its later resends too
            filter_conditions.append(
                {
                    "$or": [
                        {"timestamp": created_at_filter},
                        {"created_at": created_at_filter},
                        {"original_timestamp": created_at_filter},
                    ]
                }
            )

        # 6b. State filter. Messages carry no state, so match their phone numbers
        # against the CRM accounts of that state (last 10 digits)
        state_clean = (state or "").strip()
        if state_clean.lower() == "all":
            state_clean = ""
        if state_clean:
            # Contact numbers count only when no account has that number itself,
            # the same priority as the account mapping below
            state_sql = text(f"""
                SELECT {phone10_sql("a.phone")} AS phone_10
                FROM accounts_merged a
                WHERE {ACCOUNT_STATE_SQL} ILIKE :state
                UNION
                SELECT {phone10_sql("v.raw")} AS phone_10
                FROM {CONTACT_PHONES_SQL}
                WHERE {ACCOUNT_STATE_SQL} ILIKE :state
                  AND {phone10_sql("v.raw")} NOT IN (
                      SELECT {phone10_sql("phone")} FROM accounts_merged WHERE phone IS NOT NULL
                  )
            """)
            state_rows = db.execute(state_sql, {"state": f"%{state_clean}%"}).fetchall()
            state_phones = {r.phone_10 for r in state_rows if r.phone_10 and len(r.phone_10) == 10}
            state_wa_ids = [
                wa_id
                for wa_id in mongo_db["messages"].distinct("customer_wa_id")
                if "".join(filter(str.isdigit, str(wa_id)))[-10:] in state_phones
            ]
            filter_conditions.append({"customer_wa_id": {"$in": state_wa_ids}})

        mongo_query = {"$and": filter_conditions} if filter_conditions else {}

        coll = mongo_db["messages"]
        total_count = coll.count_documents(mongo_query)
        total_pages = math.ceil(total_count / limit) if total_count > 0 else 1

        skip = (page - 1) * limit
        cursor = (
            coll.find(mongo_query)
            .sort([("timestamp", -1), ("created_at", -1), ("_id", -1)])
            .skip(skip)
            .limit(limit)
        )
        msg_docs = list(cursor)

        # 7. Extract customer_wa_ids and phone_10
        wa_ids = list(set(str(d.get("customer_wa_id") or "").strip() for d in msg_docs if d.get("customer_wa_id")))
        doc_phone_10_map: dict[str, str] = {}
        msg_wamids = set()
        for doc in msg_docs:
            raw_p = str(doc.get("customer_wa_id") or "").strip()
            clean_digits = "".join(filter(str.isdigit, raw_p))
            p10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
            if p10:
                doc_phone_10_map[str(doc["_id"])] = p10
            w = clean_text(doc.get("wamid"))
            if w:
                msg_wamids.add(w)

        # Query conversations to get customer_name
        conv_name_map: dict[str, str] = {}
        if wa_ids:
            conv_docs = list(mongo_db["conversations"].find({"customer_wa_id": {"$in": wa_ids}}))
            for c in conv_docs:
                cid = c.get("customer_wa_id")
                cname = c.get("customer_name")
                if cid and cname:
                    conv_name_map[cid] = cname

        # Query templates cache for templates whose rendered body isn't saved inline
        template_cache: dict[str, str] = {}
        needed_templates = set()
        for doc in msg_docs:
            if doc.get("type") == "template":
                content = doc.get("content") or {}
                if not content.get("rendered", {}).get("body"):
                    tname = content.get("template_name")
                    if tname:
                        needed_templates.add(tname)
        if needed_templates:
            tmpl_docs = list(mongo_db["templates"].find({"name": {"$in": list(needed_templates)}}))
            for t in tmpl_docs:
                tname = t.get("name")
                comps = t.get("components") or []
                body_comp = next((c for c in comps if c.get("type") == "BODY"), None)
                if body_comp and body_comp.get("text"):
                    template_cache[tname] = body_comp.get("text")

        # Map each phone_10 to a CRM account (as in GST & CIBIL reports): by the
        # account's own phone first, then by a linked contact's mobile or phone
        distinct_10 = list(set(doc_phone_10_map.values()))
        account_map: dict[str, dict[str, Any]] = {}
        account_columns = f"""
            a.id, a.account_name, a.waba_interested,
            a.phone, a.email, {ACCOUNT_STATE_SQL} AS state,
            COALESCE(NULLIF(a.business_premise_address->>'city', ''), a.city) AS city,
            COALESCE(NULLIF(a.business_premise_address->>'pincode', ''), a.pincode) AS pincode,
            a.account_status, a.account_stage, a.business_status,
            a.distributor_code, u.full_name AS owner_name
        """

        def add_account_matches(rows, via_contact: bool) -> None:
            # Several accounts can share a phone: take one from the selected state
            # first, then one that has a name
            ranks: dict[str, tuple[bool, bool]] = {}
            for r in rows:
                rank = (
                    bool(state_clean) and state_clean.lower() in (r.state or "").lower(),
                    bool(r.account_name),
                )
                if r.phone_10 in ranks and rank <= ranks[r.phone_10]:
                    continue
                ranks[r.phone_10] = rank
                account_map[r.phone_10] = {
                    "id": r.id,
                    "account_name": r.account_name or "",
                    # The interested filter only reads account phones, so a
                    # contact match must not mark a message as interested
                    "waba_interested": not via_contact and bool(r.waba_interested),
                    "matched_via": "contact" if via_contact else "account",
                    "contact_name": r.contact_name if via_contact else None,
                    "details": {
                        "phone": r.phone,
                        "email": r.email,
                        "state": r.state,
                        "city": r.city,
                        "pincode": r.pincode,
                        "account_status": r.account_status,
                        "account_stage": r.account_stage,
                        "business_status": r.business_status,
                        "distributor_code": r.distributor_code,
                        "owner_name": r.owner_name,
                    },
                }

        if distinct_10:
            acc_sql = text(f"""
                SELECT {account_columns}, {phone10_sql("a.phone")} AS phone_10
                FROM accounts_merged a
                LEFT JOIN users u ON u.id = a.account_owner_id
                WHERE {phone10_sql("a.phone")} IN :phones
                ORDER BY a.id
            """)
            add_account_matches(
                db.execute(acc_sql, {"phones": tuple(distinct_10)}).fetchall(),
                via_contact=False,
            )

        remaining_10 = [p for p in distinct_10 if p not in account_map]
        if remaining_10:
            contact_sql = text(f"""
                SELECT {account_columns}, {phone10_sql("v.raw")} AS phone_10,
                       TRIM(CONCAT_WS(' ', c.first_name, c.last_name)) AS contact_name
                FROM {CONTACT_PHONES_SQL}
                LEFT JOIN users u ON u.id = a.account_owner_id
                WHERE {phone10_sql("v.raw")} IN :phones
                ORDER BY a.id, c.id
            """)
            add_account_matches(
                db.execute(contact_sql, {"phones": tuple(remaining_10)}).fetchall(),
                via_contact=True,
            )

        # Query whatsapp_template_responses in PostgreSQL to map template names onto customer responses
        # Match by inbound_wamid (exact) and customer_phone (clean 10-digit)
        wamid_response_map: dict[str, dict[str, Any]] = {}
        phone_response_map: dict[str, dict[str, Any]] = {}
        phone_template_response_map: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            resp_query_clauses = []
            resp_params = {}
            if msg_wamids:
                resp_query_clauses.append("inbound_wamid IN :wamids")
                resp_params["wamids"] = tuple(msg_wamids)
            if distinct_10:
                resp_query_clauses.append("RIGHT(REGEXP_REPLACE(customer_phone, '[^0-9]', '', 'g'), 10) IN :phones")
                resp_params["phones"] = tuple(distinct_10)

            if resp_query_clauses:
                r_sql = text(f"""
                    SELECT id, inbound_wamid, template_name, response_status, button_text, responded_at,
                           RIGHT(REGEXP_REPLACE(customer_phone, '[^0-9]', '', 'g'), 10) AS phone_10
                    FROM whatsapp_template_responses
                    WHERE {" OR ".join(resp_query_clauses)}
                    ORDER BY responded_at DESC
                """)
                res_rows = db.execute(r_sql, resp_params).fetchall()
                for row in res_rows:
                    raw_st = clean_text(row.response_status).lower()
                    if raw_st == "interested" or ("interest" in raw_st and "not" not in raw_st):
                        norm_status = "interested"
                    elif raw_st == "not_interested" or ("not" in raw_st and "interest" in raw_st):
                        norm_status = "not_interested"
                    else:
                        norm_status = clean_text(row.response_status)

                    info = {
                        "template_name": clean_text(row.template_name),
                        "response_status": norm_status,
                        "button_text": clean_text(row.button_text),
                        "responded_at": row.responded_at.isoformat() if row.responded_at else None,
                    }
                    if row.inbound_wamid:
                        wamid_response_map[clean_text(row.inbound_wamid)] = info
                    if row.phone_10:
                        if row.phone_10 not in phone_response_map:
                            phone_response_map[row.phone_10] = info
                        t_k = (row.phone_10, clean_text(row.template_name))
                        if t_k not in phone_template_response_map:
                            phone_template_response_map[t_k] = info
        except Exception as w_err:
            logger.warning("Error mapping template responses: %s", w_err)

        # 8. Build records response
        records = []
        for doc in msg_docs:
            doc_id = str(doc.get("_id", ""))
            p10 = doc_phone_10_map.get(doc_id)
            customer_wa_id = str(doc.get("customer_wa_id") or "").strip()
            acc_info = account_map.get(p10) if p10 else None
            customer_name = conv_name_map.get(customer_wa_id) or ""

            msg_type_val = clean_text(doc.get("type")) or "text"
            direction_val = clean_text(doc.get("direction")) or "outbound"
            normalized_type = "incoming" if direction_val == "inbound" else "outgoing"

            content = doc.get("content") or {}
            message_text = ""
            template_name = ""
            buttons = []
            response_intent = None
            response_button = None

            if msg_type_val == "template":
                template_name = content.get("template_name") or ""
                rendered = content.get("rendered") or {}
                if rendered.get("body"):
                    message_text = rendered.get("body")
                elif template_name in template_cache:
                    message_text = template_cache[template_name]
                else:
                    message_text = f"Template: {template_name}" if template_name else "Broadcast Template Message"
                buttons = rendered.get("buttons") or []
            elif msg_type_val == "text":
                message_text = clean_text(content.get("text"))
            elif msg_type_val == "image":
                message_text = clean_text(content.get("caption")) or "Image attachment"
            elif msg_type_val == "audio":
                message_text = "Audio recording message"
            elif msg_type_val == "interactive_reply":
                message_text = clean_text(content.get("text")) or clean_text(content.get("payload")) or "Interactive reply"
            # Only inbound messages received from the customer represent customer responses
            wamid_val = clean_text(doc.get("wamid"))
            matched_resp = wamid_response_map.get(wamid_val) if wamid_val else None

            if direction_val == "inbound":
                if matched_resp:
                    response_intent = matched_resp.get("response_status")
                    response_button = matched_resp.get("button_text")
                    # If this message was the customer's response to a template, enrich with the template name!
                    if not template_name and matched_resp.get("template_name"):
                        template_name = matched_resp.get("template_name")
                else:
                    # Dynamically check message_text/payload for intent
                    from src.whatsapp.services import classify_response_intent
                    classified = classify_response_intent(message_text)
                    if classified:
                        response_intent = classified
                        if p10 and p10 in phone_response_map and not template_name:
                            template_name = phone_response_map[p10].get("template_name")
                    elif p10 and p10 in phone_response_map and phone_response_map[p10].get("response_status") == "interested":
                        # If customer is marked interested, show interested context
                        response_intent = "interested"
                        response_button = phone_response_map[p10].get("button_text")
                        if not template_name and phone_response_map[p10].get("template_name"):
                            template_name = phone_response_map[p10].get("template_name")
                    elif acc_info and acc_info.get("waba_interested"):
                        response_intent = "interested"
            else:
                # Outbound messages are sent by us; they do not carry customer response status
                response_intent = None
                response_button = None

            created_at_val = doc.get("created_at") or doc.get("timestamp")
            if isinstance(created_at_val, datetime):
                created_at_str = created_at_val.isoformat()
            else:
                created_at_str = clean_text(created_at_val)

            timestamp_val = doc.get("timestamp") or doc.get("created_at")
            if isinstance(timestamp_val, datetime):
                timestamp_str = timestamp_val.isoformat()
            else:
                timestamp_str = clean_text(timestamp_val)

            rel_time = calculate_relative_time(timestamp_val or created_at_val)

            # Error details if failed
            error_details = doc.get("error")

            # Media details
            media_id = content.get("media_id")
            media_mime = content.get("mime_type")

            records.append(
                {
                    "id": doc_id,
                    "wamid": wamid_val,
                    "account_id": str(acc_info["id"]) if acc_info else None,
                    "account_name": acc_info["account_name"] if acc_info else None,
                    "matched_via": acc_info["matched_via"] if acc_info else None,
                    "contact_name": acc_info["contact_name"] if acc_info else None,
                    "account_details": acc_info["details"]
                    if acc_info and include_account_details
                    else None,
                    "customer_name": customer_name,
                    "customer_wa_id": customer_wa_id,
                    "lead_phone": customer_wa_id,
                    "direction": direction_val,
                    "type": direction_val,
                    "normalized_type": normalized_type,
                    "msg_type": msg_type_val,
                    "message_text": message_text,
                    "template_name": template_name,
                    "response_intent": response_intent,
                    "response_button": response_button,
                    "is_exact_reply": bool(matched_resp),
                    "buttons": buttons,
                    "status": clean_text(doc.get("status")) or "sent",
                    "status_history": doc.get("status_history") or [],
                    "error": error_details,
                    "retried_message_id": clean_text(doc.get("retried_message_id")) or None,
                    "retry_of": clean_text(doc.get("retry_of")) or None,
                    "retried_at": doc["retried_at"].isoformat()
                    if isinstance(doc.get("retried_at"), datetime)
                    else None,
                    "media_id": media_id,
                    "mime_type": media_mime,
                    "created_at": created_at_str,
                    "timestamp": timestamp_str,
                    "relative_time": rel_time,
                    "conversation_id": str(doc.get("conversation_id") or ""),
                }
            )

        return {
            "status": "success",
            "data": records,
            "pagination": {
                "total": total_count,
                "page": page,
                "limit": limit,
                "total_pages": total_pages,
            },
        }
    except Exception as e:
        logger.exception("Failed to fetch broadcast messages")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch broadcast messages: {e!s}",
        )

