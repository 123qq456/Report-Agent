from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import ChatIn
from app.services.agent import INTENT_CATALOG, chat

router = APIRouter(prefix="/agent", tags=["智能问答"])


@router.get("/intents")
def intents_endpoint():
    return INTENT_CATALOG


@router.post("/chat")
def chat_endpoint(payload: ChatIn, db: Session = Depends(get_db)):
    return chat(
        db,
        payload.message,
        payload.biz_date,
        payload.datasource_id,
        history=payload.history,
    )
