from fastapi import APIRouter, BackgroundTasks, Depends, Request

from src.controllers.tracking_controller import (
    attendance,
    get_attendance_places,
    register_movements,
)
from src.database import get_tracking_db

tracking_router = APIRouter(prefix="/tracking", tags=["tracking"])


@tracking_router.post("/attendance")
async def attendance_route(request: Request,background_tasks:BackgroundTasks, db=Depends(get_tracking_db),):
    return await attendance(request, background_tasks=background_tasks,db=db)


@tracking_router.get("/attendance")
async def get_attendance_places_route(request: Request, db=Depends(get_tracking_db)):
    return await get_attendance_places(request, db=db)


@tracking_router.post("/movements")
async def register_movements_route(request: Request, background_tasks:BackgroundTasks, db=Depends(get_tracking_db),):
    return await register_movements(request,background_tasks=background_tasks,db=db)

