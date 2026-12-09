from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ChatMessage, ChatSession
from app.schemas import ChatIn, ChatSessionIn, ChatSessionPatch
from app.services.agent import INTENT_CATALOG, chat
from app.utils import json_dumps, json_loads, now

router = APIRouter(prefix="/agent", tags=["智能问答"])


def _session_out(session: ChatSession, message_count: int) -> dict:
    return {
        "id": session.id,
        "title": session.title,
        "datasource_id": session.datasource_id,
        "message_count": message_count,
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "updated_at": session.updated_at.isoformat() if session.updated_at else None,
    }


def _get_session(db: Session, session_id: int) -> ChatSession:
    session = db.get(ChatSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return session


@router.get("/intents")
def intents_endpoint():
    return INTENT_CATALOG


@router.get("/sessions")
def list_sessions(db: Session = Depends(get_db)):
    sessions = (
        db.execute(
            select(ChatSession).order_by(
                ChatSession.updated_at.desc(), ChatSession.id.desc()
            )
        )
        .scalars()
        .all()
    )
    counts = dict(
        db.execute(
            select(ChatMessage.session_id, func.count(ChatMessage.id)).group_by(
                ChatMessage.session_id
            )
        ).all()
    )
    return [_session_out(item, counts.get(item.id, 0)) for item in sessions]


@router.post("/sessions")
def create_session(payload: ChatSessionIn, db: Session = Depends(get_db)):
    session = ChatSession(
        title=(payload.title or "").strip() or "新会话",
        datasource_id=payload.datasource_id,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return _session_out(session, 0)


@router.patch("/sessions/{session_id}")
def rename_session(
    session_id: int, payload: ChatSessionPatch, db: Session = Depends(get_db)
):
    session = _get_session(db, session_id)
    session.title = payload.title.strip()
    session.updated_at = now()
    db.commit()
    db.refresh(session)
    count = db.execute(
        select(func.count(ChatMessage.id)).where(ChatMessage.session_id == session_id)
    ).scalar_one()
    return _session_out(session, count)


@router.delete("/sessions/{session_id}")
def delete_session(session_id: int, db: Session = Depends(get_db)):
    session = _get_session(db, session_id)
    db.execute(delete(ChatMessage).where(ChatMessage.session_id == session_id))
    db.delete(session)
    db.commit()
    return {"deleted": session_id}


@router.get("/sessions/{session_id}/messages")
def session_messages(session_id: int, db: Session = Depends(get_db)):
    _get_session(db, session_id)
    messages = (
        db.execute(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": item.id,
            "role": item.role,
            "content": item.content,
            "response": json_loads(item.response_json, None),
            "created_at": item.created_at.isoformat() if item.created_at else None,
        }
        for item in messages
    ]


@router.post("/chat")
def chat_endpoint(payload: ChatIn, db: Session = Depends(get_db)):
    session = None
    datasource_id = payload.datasource_id
    history = payload.history
    if payload.session_id is not None:
        session = _get_session(db, payload.session_id)
        if datasource_id is None:
            datasource_id = session.datasource_id
        rows = (
            db.execute(
                select(ChatMessage)
                .where(ChatMessage.session_id == session.id)
                .order_by(ChatMessage.id.desc())
                .limit(10)
            )
            .scalars()
            .all()
        )
        history = [
            {"role": item.role, "content": item.content} for item in reversed(rows)
        ]
    result = chat(db, payload.message, payload.biz_date, datasource_id, history=history)
    if session is not None:
        if datasource_id is not None:
            session.datasource_id = datasource_id
        db.add(ChatMessage(session_id=session.id, role="user", content=payload.message))
        db.add(
            ChatMessage(
                session_id=session.id,
                role="assistant",
                content=str(result.get("answer") or ""),
                response_json=json_dumps(result),
            )
        )
        if not session.title or session.title == "新会话":
            session.title = payload.message.strip()[:40] or "新会话"
        session.updated_at = now()
        db.commit()
        result["session"] = {"id": session.id, "title": session.title}
    return result
