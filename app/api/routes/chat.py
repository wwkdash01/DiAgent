"""OpenAI 兼容的 Chat Completions 端点"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from loguru import logger

from ...schemas.extended_request import ExtendedChatRequest
from ...schemas.openai_types import ChatMessage, ChatCompletionChunk
from ...llm.response_guard import require, strict_json
from ...core.agent import get_agent_service
from ...session.store import get_session_store

router = APIRouter(prefix="/v1", tags=["Chat"])


@router.post("/chat/completions")
async def chat_completions(request: ExtendedChatRequest, http: Request):
    """OpenAI 兼容的聊天补全 API

    支持 session_id 维护多轮对话上下文。
    """
    try:
        strict_json(await http.body())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON or duplicate key") from exc
    session_id = request.session_id

    messages = list(request.messages)

    if session_id:
        store = get_session_store(http)
        history, binding = await store.begin_turn(session_id)
        if history:
            system_msgs = [m for m in messages if m.role == "system"]
            user_msgs = [m for m in messages if m.role != "system"]
            messages = system_msgs + history + user_msgs

    agent_service = await get_agent_service()

    patched = request.model_copy(update={"messages": messages})

    try:
        result = await agent_service.chat(patched)
    except Exception as e:
        logger.error(f"chat 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    async def save(text):
        require(text.strip())
        user = next((m for m in reversed(request.messages) if m.role == "user"), None)
        if session_id and user:
            pair = [user, ChatMessage(role="assistant", content=text)]
            await store.append_messages(session_id, pair, binding=binding)

    if request.stream:
        async def _stream_and_save():
            collected: list[str] = []
            stop = None
            done = "data: [DONE]\n\n"
            async for chunk in result:
                if stop:
                    require(chunk == done)
                    async for _ in result:
                        raise ValueError("Data after DONE")
                    await save("".join(collected))
                    yield stop
                    yield done
                    return
                require(chunk.endswith("\n\n") and "\r" not in chunk)
                event, _, data = chunk[:-2].partition("data: ")
                require("\n" not in data)
                payload = strict_json(data)
                if event:
                    kinds = {
                        "event: tool_call\n": {"tool_call_start", "tool_call_end", "tool_call_error"},
                        "event: reasoning\n": {"reasoning", "reasoning_start", "reasoning_end"},
                        "event: status\n": {"status"},
                    }
                    require("choices" not in payload and payload["type"] in kinds.get(event, ()))
                else:
                    choice = ChatCompletionChunk.model_validate(payload).choices[0]
                    require(choice.delta.tool_calls is None)
                    collected.append(choice.delta.content or "")
                    if choice.finish_reason:
                        stop = chunk
                        continue
                yield chunk
            raise ValueError("Missing stop or DONE")

        return StreamingResponse(
            _stream_and_save(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    result = result.checked()
    await save(result.choices[0].message.content)
    return result
