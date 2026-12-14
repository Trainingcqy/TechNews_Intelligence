"""State of the turn graph and the runtime objects its nodes share."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Callable, TypedDict

from langchain_core.messages import BaseMessage

from agent.citations import CitationCheck
from agent.config import AgentConfig
from agent.evidence import EvidenceRegistry
from agent.llm import ModelHandle
from agent.tools.registry import ToolPayload, TurnState
from agent.tools.types import PreparedCall, ToolOutcome
from agent.trace import Span
from agent.types import Answer, ProcessItem, Progress


def merge_payloads(left: dict, right: dict) -> dict:
    return {**left, **right}


class TurnGraphState(TypedDict, total=False):
    question: str
    history: list[dict]
    context_messages: list[BaseMessage]  # 历史对话，prepare 写入，综合时复用
    messages: list[BaseMessage]  # 取证循环的消息序列
    step: int
    pending: list[PreparedCall]  # 本步通过校验、待执行的调用
    rejected: list[ToolOutcome]  # 本步在校验阶段被拒绝的调用
    payloads: Annotated[dict[tuple[int, int], ToolPayload], merge_payloads]  # 键为步数与调用序号
    tools_called: bool
    text_returned: bool  # text written after a tool call has been returned to the gather model this turn
    direct_text: str
    reply_text: str  # text of the reply_to_user call that ended the turn
    raw_answer: str
    answer: Answer


class TurnStopped(Exception):
    """The turn's stop event was set before a model call."""


@dataclass
class TurnRuntime:
    registry: EvidenceRegistry
    tool_state: TurnState
    config: AgentConfig
    models: tuple[ModelHandle, ModelHandle] | None  # run_turn 在 try 内构建
    emit: Callable[[Progress], None]
    tool_names: list[str]  # 已执行的工具名，按调用顺序
    followed_queries: list[str]
    now: datetime  # 本轮开始的时刻，在用户时区；两个模型拿到的当前时间都取它
    channel: str  # web, telegram, cli or eval; the gather prompt names where this entrance manages follows
    process_items: list[tuple[str, ProcessItem]] = field(default_factory=list)  # each with the tool that produced it
    read_ids: set[int] = field(default_factory=set)  # articles already in process_items
    found_text: str = ""  # what the last step found, shown while the gather model weighs it
    # 以下供请求记录使用。step 跨 gather、run_tool、collect 三个节点，节点之间不能经 ContextVar 传递，由这里持有。
    step_span: Span | None = None
    provenance: dict[str, dict] = field(default_factory=dict)  # 证据编号到登记与升级的位置
    route: dict | None = None
    # ids of the items left out of the synthesis brief, and of the reads whose body is left out of it
    left_out: list[str] = field(default_factory=list)
    citation_check: CitationCheck | None = None
    stop: threading.Event | None = None  # set from another thread when the page stops the turn

    def check_stop(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise TurnStopped
