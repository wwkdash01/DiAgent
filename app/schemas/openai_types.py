"""标准OpenAI请求/响应模型"""

from typing import Optional, List, Dict, Any, Literal, Union
from pydantic import BaseModel, Field
import time
import uuid


class FunctionCall(BaseModel):
    """函数调用"""
    name: str
    arguments: str


class ToolCall(BaseModel):
    """工具调用"""
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class ChatMessage(BaseModel):
    """聊天消息"""
    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[str] = None
    name: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None
    tool_call_id: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    """标准OpenAI Chat Completion请求"""
    model: str
    messages: List[ChatMessage]
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    max_tokens: Optional[int] = None
    stream: Optional[bool] = False
    stop: Optional[Union[str, List[str]]] = None
    presence_penalty: Optional[float] = 0
    frequency_penalty: Optional[float] = 0
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None


class Usage(BaseModel):
    """Token使用统计"""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class AssistantText(ChatMessage, extra="forbid"):
    role: Literal["assistant"]
    content: str = Field(pattern=r"\S")
    tool_calls: None = None
    tool_call_id: None = None


class Choice(BaseModel, extra="forbid"):
    """响应选项"""
    index: int = Field(0, strict=True, ge=0, le=0)
    message: AssistantText
    finish_reason: Literal["stop"]


class ChatCompletionResponse(BaseModel, extra="forbid"):
    """标准OpenAI Chat Completion响应"""
    id: str = Field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex[:12]}")
    object: Literal["chat.completion"] = "chat.completion"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[Choice] = Field(min_length=1, max_length=1)
    usage: Optional[Usage] = None


    def checked(self):
        # A nested choice may have been copied without validation.
        return ChatCompletionResponse.model_validate(self.model_dump())


class DeltaMessage(BaseModel, extra="forbid"):
    """流式响应的增量消息"""
    role: Optional[Literal["assistant"]] = None
    content: Optional[str] = None
    reasoning_content: Optional[str] = None  # 推理内容（工具调用前的思考）
    tool_calls: Optional[List[Dict[str, Any]]] = None


class ChunkChoice(BaseModel, extra="forbid"):
    """流式响应选项"""
    index: int = Field(0, strict=True, ge=0, le=0)
    delta: DeltaMessage
    finish_reason: Optional[Literal["stop"]] = None


class ChatCompletionChunk(BaseModel, extra="forbid"):
    """流式响应块"""
    id: str = Field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex[:12]}")
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[ChunkChoice] = Field(min_length=1, max_length=1)
