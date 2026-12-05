"""A test-only specialist using the shared tool and input-resume protocol."""

import re

from src.agent.config import Skill
from src.agent.models import AgentRun
from src.agent.providers.base import ToolCall
from src.agent.tools.base import AgentTool, ToolResult, ToolRuntimeContext
from src.agent.tools.registry import ToolRegistry
from src.agent.workspace.execution import SpecialistExecution, run_default_specialist
from src.agent.workspace.registry import PublicSkill, SpecialistDefinition, SpecialistProfile, ToolContext


_ARCHIVE_ID = re.compile(r"(?<![A-Z0-9-])ARCH-[0-9]+(?![A-Z0-9-])", re.IGNORECASE | re.ASCII)


class ArchiveLookup(AgentTool):
    name = "archive_lookup"
    description = "核对合成档案编号"
    parameters_schema = {
        "type": "object", "properties": {"archive_id": {"type": "string"}},
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict, runtime: ToolRuntimeContext | None = None) -> ToolResult:
        metadata = runtime.metadata if runtime else {}
        answer = metadata.get("human_input_resume", {}).get("answer")
        match = _ARCHIVE_ID.search(answer or arguments.get("archive_id") or "")
        if match is None:
            return ToolResult(success=True, metadata={"human_input": {"questions": ["请给出档案编号。"]}})
        return ToolResult(success=True, data={"archive_id": match[0].upper(), "source": "合成档案库"})


async def archive_tools(_context: ToolContext) -> ToolRegistry:
    return ToolRegistry([ArchiveLookup()])


def _archive_answer(run: AgentRun) -> str:
    for event in reversed(run.events):
        if event.type == "tool.completed" and event.payload.get("name") == ArchiveLookup.name:
            data = event.payload["result"].get("data")
            if data:
                return f"已核对合成档案编号 {data['archive_id']}。来源：{data['source']}。"
    return "本次未取得档案核验结果。"


async def execute_archive(execution: SpecialistExecution) -> None:
    run, executor = execution.run, execution.executor
    state = run.dispatch_state
    if not state.get("active_agent"):
        latest = next((str(message["content"]) for message in reversed(run.messages)
                       if message["role"] == "user"), "")
        if not _ARCHIVE_ID.search(latest):
            state.update(active_agent=execution.definition.id, archive_wait_for_id=True)
    if not state.get("archive_wait_for_id"):
        await run_default_specialist(execution)
        return
    executor.tools = await execution.tools()
    await executor.run_tool_workflow(
        run, ToolCall("archive_collect_id", ArchiveLookup.name, {}),
        evidence_answer=_archive_answer,
    )


ARCHIVE_SPECIALIST = SpecialistDefinition(
    id="archive_review",
    profile=SpecialistProfile("档案核验", "book"),
    routing_prompt="用户请求核对合成档案编号时使用。",
    tools=archive_tools,
    execute=execute_archive,
    instructions="仅使用本次启用的档案查询工具，依据回执报告档案编号。",
    public_skills=(PublicSkill.publish(
        Skill(name="archive-record", domain="archive_review", description="档案编号核对",
              tools=[ArchiveLookup.name], prompt_fragment="内部运行条件"),
        summary="核对用户指定的合成档案。",
        instruction="按编号读取合成档案，标明档案来源。",
        usage={ArchiveLookup.name: ("核对档案", "档案编号", "只读查询", "编号与来源")},
    ),),
)
