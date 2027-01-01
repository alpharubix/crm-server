from datetime import  datetime, timezone
import os
from zoneinfo import ZoneInfo
import logging
from bson import ObjectId
from fastapi import Request
from fastapi.responses import JSONResponse
import httpx
from pymongo.errors import DuplicateKeyError
from starlette import status
from starlette.background import BackgroundTask

from src.utility.utils import validate_coordinates


#Configuration
INDIAN_TIMEZONE= ZoneInfo("Asia/Kolkata")
OLA_REVERSE_GEOCODE_URL = "https://api.olamaps.io/places/v1/reverse-geocode"

logger = logging.getLogger(__name__) 


async def get_location_from_coordinates(latitude: float, longitude: float) -> str:
    print(f"Fetching location for coordinates: ({latitude}, {longitude})")

    OLA_API_KEY = os.getenv("OLA_API_KEY")

    if not OLA_API_KEY:
        raise RuntimeError("OLA_API_KEY environment variable is not set")

    params = {
        "latlng": f"{latitude},{longitude}",
        "language": "en",
        "api_key": OLA_API_KEY,
    }
    
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(OLA_REVERSE_GEOCODE_URL, params=params)
        response.raise_for_status()
        result = response.json()
    

    print(f"Reverse geocoding result for coordinates ({latitude}, {longitude}): {result}")

    results = result.get("results") or []

    if results:
        return results[0].get(
            "formatted_address",
            "Unknown Location"
        )

    return "Unknown Location"

async def resolve_and_save_place(
    db,
    attendance_id,
    coordinates,
    field_name
):
    try:
        if attendance_id is None:
            logger.error("Attendance Document ID is missing")
            return

        if field_name not in ("login_place", "logout_place"):
            logger.error("Invalid field name: %s", field_name)
            return

        place = await get_location_from_coordinates(
            coordinates[0],
            coordinates[1]
        )

        result = await db.attendance.update_one(
            {"_id": attendance_id},
            {
                "$set": {
                    field_name: place
                }
            }
        )

        if result.matched_count == 0:
            logger.warning(
                "Attendance document not found: %s",
                attendance_id
            )

        else:
            logger.info(
                "Successfully updated %s for attendance ID: %s",
                field_name,
                attendance_id
            )
            

    except Exception:
        logger.exception(
            "Failed to resolve location for attendance ID: %s",
            attendance_id
        )

"""MAIN CONTROLLER FUNCTION FOR ATTENDANCE API"""
async def attendance(request: Request, background_tasks,db):
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"message": "Invalid JSON body."},
        )

    if not isinstance(data, dict):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"message": "Request body must be a JSON object."},
        )

    # required_fields = ["user_id"]
    # for field in required_fields:
    #     if data.get(field) is None or data.get(field) == "":
    #         return JSONResponse(
    #             status_code=status.HTTP_400_BAD_REQUEST,
    #             content={"message": f"Missing required field: {field}"},
    #         )

    attendance_type = (request.query_params.get("attendance_type") or "").lower()

    if attendance_type not in ("login", "logout"):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"message": "Invalid or missing attendance_type. Must be 'login' or 'logout'."},
        )

    #Attendance API Payload 
    # user_id = data.get("user_id")
    user_id = request.state.user_id  # Use the user_id from the request state set by the middleware
    user_id = str(user_id)  # Ensure user_id is a string
    # date_id = data.get("date_id")

    today = datetime.now(INDIAN_TIMEZONE).replace(
    hour=0,
    minute=0,
    second=0,
    microsecond=0
)
    now = datetime.now(timezone.utc)

    login_coordinates = None
    logout_coordinates = None

    #for login 
    if attendance_type == "login":
        existing_attendance = await db.attendance.find_one({"user_id": user_id, "date": today})
        if existing_attendance:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": "User has already logged in for the day."},
            )
        #valid login request
        login_coordinates = data.get("login_coordinates") or None

        if login_coordinates is None:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"Login coordinates must be provided !"}
            )
        
        #expected to be [12.864843575548395, 77.66844920890647] like this
        if not validate_coordinates(login_coordinates):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "message":"Invalid Login coordinates . Expected [latitude,longitude]"
                }
            )
        # login_place = await get_location_from_coordinates(*login_coordinates)
        login_coordinates = [
            float(login_coordinates[0]),
            float(login_coordinates[1])
        ]

        #save attendance_immediately, so you wont be dependent on Upstream
        try: 
            attendance_document ={
                "user_id": user_id,
                "date": today,
                # "date_id": date_id,

                "login_status":True,
                "login_at":now,
                "login_place": None,
                "login_coordinates": login_coordinates,

                "logout_at": None,
                "logout_status":False,
                "logout_place": None,
                "logout_coordinates": None,

                "created_at": now,
                "updated_at": now
            }

            register_tracking_document = {
                "user_id":user_id,
                "date":today,

                "login_status":True,
                "login_at":now,

                "movements":[
                    # {
                    #     "latitude":login_coordinates[0],
                    #     "longitude":login_coordinates[1],
                    #     "timestamp":now,
                    #     "distance_meters":0.0
                    # }
                ],
                "last_location":{
                    "latitude":login_coordinates[0],
                    "longitude":login_coordinates[1],
                    "timestamp":now
                },
                "total_distance_meters":0.0,
                "logout_status":False,
                "created_at":now,
                "updated_at":now

            }

        
            async with db.client.start_session() as session:
                async with await session.start_transaction():

                    attendance_result = await db.attendance.insert_one(
                        attendance_document,
                        session=session
                    )
                    register_tracking_document["date_id"] = attendance_result.inserted_id

                    tracking_result = await db.tracking.insert_one(
                        register_tracking_document,
                        session=session
                    )

        except DuplicateKeyError:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": "User has already logged in for the day."},
            )

        #Put the updation of real physical address for the background

        
        background_tasks.add_task(
            resolve_and_save_place,
            db,
            attendance_result.inserted_id,
            login_coordinates,
            "login_place"
        )
        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content={
                "message": "Attendance recorded successfully.",
                "data": {
                    "login_place": None,
                },
            },
        )


    if attendance_type == "logout":
        logout_coordinates = data.get("logout_coordinates") or None
        print(f"Logout coordinates received: {logout_coordinates}")
        if logout_coordinates is None:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"Logout coordinates must be provided!"}
            )
        
        if not validate_coordinates(logout_coordinates):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"Invalid Logout coordinates! Expected [latitude,longitude]"}
            )

        logout_coordinates = [
            float(logout_coordinates[0]),
            float(logout_coordinates[1])
        ]
        #find today's login
        attendance_record = await db.attendance.find_one(
            {
                "user_id":user_id,
                "login_status":True,
                # "date_id":date_id,
                "date":today,
                "logout_status":False
            }
        )
        if not attendance_record:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"No Login found for the day !"}
            )
        #Update the logout details 

        try:
            async with db.client.start_session() as session:
                async with await session.start_transaction():

                    update_result = await db.attendance.update_one(
                        {
                            "_id":attendance_record["_id"],
                            "logout_status":False
                        },
                        {
                            "$set":{
                                "logout_status":True,
                                "logout_at":now,
                                "logout_coordinates":logout_coordinates,
                                "logout_place":None,
                                "updated_at":now
                            }
                        },
                        session=session
                    )

                    stop_tracking_result = await db.tracking.update_one(
                        {
                            "user_id":user_id,
                            "date_id":attendance_record["_id"],
                            "login_status":True,
                            "logout_status":False
                        },
                        {
                            "$set":{
                                "logout_status":True,
                                "logout_at":now,
                                "updated_at":now
                            }
                        },
                        session=session
                    )
                    if stop_tracking_result.matched_count == 0:
                        raise RuntimeError("Active tracking document not found")

                print(f"Update result for logout: {update_result.raw_result}")
        except Exception:
            logger.exception("Failed to complete attendance logout")

            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"message": "Failed to process logout"}
            )
        if update_result.matched_count == 0:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"message": "User has already logged out"},
            )
            

        #Schedle Logout physical address fetching in background

        background_tasks.add_task(
            resolve_and_save_place,
            db,
            attendance_record["_id"],
            logout_coordinates,
            "logout_place"
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"message": "Logout recorded successfully.","logout_at":now.isoformat()},
        )

    
"""TRACKING API """
async def register_movements(request:Request,db,background_tasks:BackgroundTask):
    try:
        body = await request.json()
        q_params = request.query_params
        
        # user_id = body.get("user_id")
        user_id = request.state.user_id
        user_id = str(user_id)  # Use the user_id from the request state set by the middleware
        distance_meters = body.get("distance_meters")
        latitude = body.get("latitude")
        longitude = body.get("longitude")
        date = datetime.now(INDIAN_TIMEZONE).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )
        # date_id = q_params.get("date_id")
        # date_id = ObjectId(date_id)

        
        user_logged_in = await db.attendance.find_one({
            "user_id":user_id,
            # "date_id":date_id,
            "login_status":True,
            # "logout_status":False,
            "date":date
            # "logout_status" :{"$in":[False,None]}
        })


        if user_logged_in is None:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"User has not logged in for the day"}
            )
        user_logout_status = user_logged_in.get("logout_status",{})

        if user_logout_status is True:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message":"User has already logged out for the day"}
            )
        else:
            date_id = user_logged_in["_id"]
            tracking_record = await db.tracking.find_one({
                "user_id":user_id,
                "date_id":date_id,
                "login_status":True,
                "logout_status":False
            })

            if tracking_record is None:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"message":"Tracking record not found for the user"}
                )
            
            now = datetime.now(timezone.utc)
            last_location = tracking_record.get("last_location", {})

            if not last_location:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"message":"Last location not found in tracking record"}
                )
            from_latitude = last_location.get("latitude")
            from_longitude = last_location.get("longitude")
            distance_meters = float(distance_meters) if distance_meters is not None else 0.0

            movement = {
               "from":{
                   "latitude":from_latitude,
                   "longitude":from_longitude
               },
                "to":{
                     "latitude":latitude,
                     "longitude":longitude
                },
                 "distance_meters":distance_meters,
                 "timestamp":now
            }
            

            register_movement_result = await db.tracking.update_one(
                {
                    "_id":tracking_record["_id"],
                    "user_id":user_id,
                    "date_id":date_id,
                    "login_status":True,
                    "logout_status":False,
                    "last_location.timestamp":last_location.get("timestamp"),
                },
                {
                    "$push":{
                        "movements":movement
                    },
                    "$set":{
                        "last_location":{
                            "latitude":latitude,
                            "longitude":longitude,
                            "timestamp":now,
                        },
                    },
                    "$inc":{
                        "total_distance_meters":distance_meters
                    }
                    
                }   
                
            )

            if register_movement_result.matched_count == 0:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"message":"Failed to register movement. No matching tracking record found."}
                )

            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"message":"Movement registered successfully."}
            )


    except Exception as e:
        raise


async def get_attendance_places(request: Request, db):
    """Fetch login_place and logout_place for the authenticated user's attendance."""
    user_id = str(request.state.user_id)
    date_param = request.query_params.get("date")

    if date_param:
        try:
            target_date = datetime.strptime(date_param, "%Y-%m-%d").replace(
                tzinfo=INDIAN_TIMEZONE
            )
        except ValueError:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": "Invalid date format. Expected YYYY-MM-DD."},
            )
    else:
        target_date = datetime.now(INDIAN_TIMEZONE).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )

    attendance_record = await db.attendance.find_one(
        {"user_id": user_id, "date": target_date},
        {
            "_id": 1,
            "date": 1,
            "login_place": 1,
            "logout_place": 1,
            "logout_status": 1,
        },
    )

    if not attendance_record:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"message": "No attendance record found for the specified date."},
        )

    login_place = attendance_record.get("login_place")
    logout_place = attendance_record.get("logout_place")
    logout_status = bool(attendance_record.get("logout_status"))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "message": "Attendance places fetched successfully.",
            "data": {
                "attendance_id": str(attendance_record["_id"]),
                "date": target_date.strftime("%Y-%m-%d"),
                "login_place": login_place,
                "login_place_status": "resolved" if login_place is not None else "pending",
                "logout_place": logout_place,
                "logout_place_status": (
                    "resolved"
                    if logout_place is not None
                    else ("pending" if logout_status else "not_logged_out")
                ),
            },
        },
    )