from datetime import date, datetime, timezone
import os

from fastapi import Request
from fastapi.responses import JSONResponse
import httpx
from starlette import status


async def get_location_from_coordinates(latitude: float, longitude: float) -> str:
    print(f"Fetching location for coordinates: ({latitude}, {longitude})")
    url = "https://api.olamaps.io/places/v1/reverse-geocode"
    api_key = os.getenv("OLA_API_KEY")
    params = {
        "latlng": f"{latitude},{longitude}",
        "language": "en",
        "api_key": api_key,
    }
    
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        result = response.json()
    

    print(f"Reverse geocoding result for coordinates ({latitude}, {longitude}): {result}")
    results = result.get("results") or []
    return results[0].get("formatted_address", "Unknown Location") if results else "Unknown Location"


async def attendance(request: Request, db):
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

    required_fields = ["user_id", "date_id"]
    for field in required_fields:
        if data.get(field) is None or data.get(field) == "":
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": f"Missing required field: {field}"},
            )

    attendance_type = (request.query_params.get("attendance_type") or "").lower()
    if attendance_type not in ("login", "logout"):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"message": "Invalid or missing attendance_type. Must be 'login' or 'logout'."},
        )

    user_id = data.get("user_id")
    today = date.today().isoformat()
    date_id = data.get("date_id")
    now = datetime.now(timezone.utc)

    login_coordinates = None
    login_place = None
    logout_coordinates = None
    logout_place = None

    if attendance_type == "login":
        existing_attendance = await db.attendance.find_one({"user_id": user_id, "date": today})
        if existing_attendance:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": "User has already logged in for the day."},
            )

        login_coordinates = data.get("login_coordinates") or None
        if login_coordinates is not None:
            if not isinstance(login_coordinates, (list, tuple)) or len(login_coordinates) != 2:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"message": "login_coordinates must be a [latitude, longitude] pair."},
                )
            login_place = await get_location_from_coordinates(*login_coordinates)

        await db.attendance.insert_one({
            "user_id": user_id,
            "date": today,
            "date_id": date_id,
            "login_place": login_place,
            "login_coordinates": login_coordinates,
            "logout_place": logout_place,
            "logout_coordinates": logout_coordinates,
            "created_at": now,
        })
        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content={"message": "Attendance recorded successfully."},
        )

    logout_coordinates = data.get("logout_coordinates") or None
    if logout_coordinates is not None:
        if not isinstance(logout_coordinates, (list, tuple)) or len(logout_coordinates) != 2:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"message": "logout_coordinates must be a [latitude, longitude] pair."},
            )
        logout_place = await get_location_from_coordinates(*logout_coordinates)

    update_result = await db.attendance.update_one(
        {"user_id": user_id, "date": today},
        {
            "$set": {
                "logout_place": logout_place,
                "logout_coordinates": logout_coordinates,
                "updated_at": now,
            }
        },
    )
    if update_result.matched_count == 0:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"message": "No login record found for the day."},
        )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"message": "Logout recorded successfully."},
    )

    
