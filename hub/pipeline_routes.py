"""REST routes and MCP tools for reusable production pipelines."""

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from hub import learning, pipelines
from hub.people import Actor, Identify, Refused, acting
from hub.pipelines import Step
from hub.tools import READ, STEP, argument_hint, caller, pipeline_next


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PipelineIn(Body):
    name: str
    kind: str = ""
    description: str = ""
    steps: list[Step]
    is_default: bool = False
    note: str | None = None


class PipelineChange(Body):
    name: str | None = None
    kind: str | None = None
    description: str | None = None
    steps: list[Step] | None = None
    active: bool | None = None
    is_default: bool | None = None
    note: str | None = None


class ApplyIn(Body):
    pipeline: str
    assignees: dict[str, str] = Field(default_factory=dict)


def build(identify: Identify) -> APIRouter:
    """Build the JSON API router for managing and applying pipelines."""
    def signed_in(request: Request) -> Actor:
        who = identify(request.headers.get("authorization"))
        if who is None:
            raise HTTPException(401, "需要有效的个人令牌", headers={"WWW-Authenticate": "Bearer"})
        return who

    Who = Annotated[Actor, Depends(signed_in)]
    router = APIRouter(prefix="/api/v1")

    @router.get("/pipelines")
    def list_pipelines(who: Who, archived: bool = False) -> list[dict[str, Any]]:
        with acting(who) as db:
            return pipelines.catalog(db, archived=archived)

    @router.post("/pipelines", status_code=201)
    def create_pipeline(body: PipelineIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.save(db, who, **body.model_dump())

    @router.get("/pipelines/{pipeline_id}")
    def get_pipeline(pipeline_id: str, who: Who, finished: bool = False) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.detail(db, pipeline_id, finished=finished)

    @router.get("/pipelines/{pipeline_id}/health")
    def pipeline_health(
        pipeline_id: str, who: Who, days: int = 90, dismissed: bool = False, revision: int | None = None,
    ) -> dict[str, Any]:
        with acting(who) as db:
            return learning.health(db, pipeline_id, days=days, dismissed=dismissed and who.manages, revision=revision)

    @router.patch("/pipelines/{pipeline_id}")
    def update_pipeline(pipeline_id: str, body: PipelineChange, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.save(db, who, pipeline=pipeline_id, **body.model_dump(exclude_unset=True))

    @router.post("/items/{item_id}/pipeline", status_code=201)
    def apply_pipeline(item_id: str, body: ApplyIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.apply(db, who, item_id, body.pipeline, assignees=body.assignees)

    return router


def register(server: MCPServer, identify: Identify) -> None:
    """Register the pipeline MCP tools on `server`."""
    def run(ctx: Context, action: Callable[[Session, Actor], dict[str, Any]]) -> dict[str, Any]:
        who = caller(identify, ctx)
        try:
            with acting(who) as db:
                return action(db, who)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=READ)
    def get_pipeline_health(
        ctx: Context,
        pipeline: Annotated[str, Field(description="管线编号（如 P-1）或名称")],
        days: Annotated[int, Field(ge=0, le=3650, description="只看最近多少天建的工作项，0 表示不限"),
                        argument_hint("days 填 0 到 3650，0 表示不限")] = 90,
        revision: Annotated[int | None, Field(description="只统计按这版管线生成的工作项，不填时统计所有版本")] = None,
    ) -> dict[str, Any]:
        """看一条管线每一步通常等多久、做多久、审多久，被退回和卡住的次数，实际读了哪些技能，以及留下的经验。

        时长是做完的工作项的中位数，单位秒，按实际经过的时间算。每一步的 lessons 列出已采纳的和最近几条待处理的，
        lesson_counts 是各有多少条。revisions 列出这段时间各版管线生成和完成的工作项数。
        """
        return run(ctx, lambda db, who: learning.health(db, pipeline, days=days, brief=True, revision=revision))

    @server.tool(annotations=READ)
    def get_pipeline(
        ctx: Context,
        pipeline: Annotated[str | None, Field(description="管线编号（如 P-1）或名称。同名时优先选用未归档的管线")] = None,
        archived: Annotated[bool, Field(description="列出管线时，设为 true 会同时列出已归档的管线，active 为 false")] = False,
        revision: Annotated[int | None, Field(description="要看的管线版本号，和 pipeline 一起填")] = None,
    ) -> dict[str, Any]:
        """读一条管线的步骤和正在按它生产的工作项。versions 列出已保存的版本，填 revision 可读该版内容。不填管线时列出未归档的管线（is_default 为 true 的默认管线排在首位）。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            if not pipeline:
                if revision is not None:
                    raise Refused("revision 要和 pipeline 一起填", 422)
                return {"pipelines": pipelines.catalog(db, archived=archived)}
            return pipelines.detail(db, pipeline, revision=revision)
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def save_pipeline(
        ctx: Context,
        name: Annotated[str | None, Field(description="管线名称，新建时必填")] = None,
        steps: Annotated[list[Step] | None, Field(description="步骤列表，1 到 30 步，新建时必填")] = None,
        pipeline: Annotated[str | None, Field(description="要修改的管线编号（如 P-1）或名称。同名时优先选用未归档的管线，不填是新建")] = None,
        kind: Annotated[str | None, Field(description="适用分类或工种，如 角色、道具、系统")] = None,
        description: Annotated[str | None, Field(description="管线说明和适用场景")] = None,
        active: Annotated[bool | None, Field(description="设为 false 归档管线，设为 true 恢复已归档的管线")] = None,
        is_default: Annotated[bool | None, Field(description="设为 true 标记为默认管线（同一时间最多一条默认，会自动替换原默认），设为 false 取消默认")] = None,
        note: Annotated[str | None, Field(description="用一行写明为什么保存这一版，最多 500 个字")] = None,
        restore: Annotated[int | None, Field(description="把这个版本的工种、说明和步骤恢复为新版本，沿用当前名称")] = None,
    ) -> dict[str, Any]:
        """由管理者新建或修改管线。不填 pipeline 是新建，填 restore 会把已保存的版本恢复为新版本。改动不影响已经生成的工作项。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            return pipelines.save(
                db, who,
                pipeline=pipeline,
                name=name,
                kind=kind,
                description=description,
                steps=[step.model_dump() for step in steps] if steps is not None else None,
                active=active,
                is_default=is_default,
                note=note,
                restore=restore,
            )
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def apply_pipeline(
        ctx: Context,
        task: Annotated[str, Field(description="要套用管线的工作项编号，如 TASK-12")],
        pipeline: Annotated[str, Field(description="管线编号（如 P-1）或名称")],
        assignees: Annotated[dict[str, str] | None, Field(
            description="按步骤序号指派执行者，如 {\"1\": \"成员编号或姓名\"}；不填的步骤暂不指派",
        )] = None,
    ) -> dict[str, Any]:
        """给工作项套用管线，按步骤生成带先后依赖的子项。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            result = pipelines.apply(db, who, task, pipeline, assignees=assignees)
            return {**result, "next": pipeline_next(result["items"])}
        return run(ctx, action)
