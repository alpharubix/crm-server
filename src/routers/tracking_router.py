from fastapi import APIRouter, BackgroundTasks, Depends, Request

from src.controllers.tracking_controller import attendance
from src.database import get_tracking_db

tracking_router = APIRouter(prefix="/tracking", tags=["tracking"])


@tracking_router.post("/attendance")
async def attendance_route(request: Request,background_tasks:BackgroundTasks, db=Depends(get_tracking_db),):
    return await attendance(request, background_tasks=background_tasks,db=db)