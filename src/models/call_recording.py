from sqlalchemy import BIGINT, Column, DateTime, ForeignKey, Integer, String

from ..database import Base


class CallRecording(Base):
    __tablename__ = "call_recordings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BIGINT, ForeignKey("users.id"), nullable=False, index=True)
    recording_path = Column(String, nullable=False)
    from_phone = Column(String, nullable=True)
    to_phone = Column(String, nullable=True)
    call_type = Column(String, nullable=False)
    call_created_time = Column(DateTime(timezone=True), nullable=False)
    call_duration = Column(String, nullable=False)
    service_provider = Column(String, nullable=False)
    account_id = Column(
        BIGINT, ForeignKey("accounts_merged.id"), nullable=True, index=True
    )
