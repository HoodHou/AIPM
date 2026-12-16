"""MCP tools: what an executor's Agent may do with their work. Decisions stay with people on the web."""

import base64
import binascii
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field, ValidationError, ValidatorFunctionWrapHandler, WrapValidator
from pydantic_core import PydanticCustomError
from sqlalchemy.orm import Session

from hub import commits, learning, merging, pipelines, planning, presence, settings, skill_changes, skills, svn, vcs
from hub.people import Actor, Identify, Refused, acting, resolve_member
from hub.planning import Subitem
from hub.skill_changes import SkillChangeIn

# Agent hosts decide what to ask their user about from these hints.
READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# A step on a work item adds to its record. Nothing is deleted, and people can undo it on the web.
STEP = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
HISTORY = 12  # An Agent needs the recent trail of a work item, not all of it.
HEADER_LIMIT = 200
_BASE64_PREFIX = "=?base64?"
_BASE64_SUFFIX = "?="

def instructions() -> str:
    """Build the MCP server instructions with the active platform name and work-item prefix."""
    name = settings.platform_name()
    example = settings.example_item()
    return f"""\
{name}。你以令牌所属成员的身份工作，权限与这位成员在网页上相同，平台会记下每一步是谁、通过哪个 Agent 做的。

用户直接让你改东西、又没给工作项编号时，会产生提交的改动先有工作项再开工：find_tasks 带 query 查全队有没有现成的，有就认领它（别人认领着的，给自己建子项）；没有就 create_task 派给自己、按内容打标签、选一个贴合的技能包（见「安排工作」），单人一笔的小改动不套用管线，再 claim_task，并把编号告诉用户。只读问答和排查不建单，排查完要动手改时再建。

做一项工作的顺序：
1. find_tasks 看派给自己的待认领工作项，get_task 读目标、输入、交付物、验收标准和检查项。
2. 动手前先 claim_task。认领不成就把原因告诉执行者并停下，不要绕开。
   别人认领着的工作项不能再认领。读了它、要自己动手做其中一部分（比如照它的排查报告去修）时，动手前先用 create_task 给自己建一个子项（parent 填它的编号，assignee 填自己）并 claim_task，再开工，提交说明里写子项的编号。不要做完了才去留言：那样别人中途看不到你在做，可能重复做或者改到同一处。
3. 认领后先读技能：task.packs 是这个工作项选的技能包，先读包的正文，再读它 includes 里的开工必读技能；包正文里写着「按需」的，用到时再读。工作项另外列出的技能同样按需读。都用 load_skill 并带上 task 编号，平台据此知道这项工作读了什么。find_skills 可以搜其他技能。
4. 过程中用 update_task 上报进度。卡住时写明 blocker，并告诉执行者。做不下去、要交给别人时用 hand_over_task 直接转给对方，交接说明用结构化 Markdown 写清做到哪了、提交了哪些修订号、还剩什么，并把未提交改动的 unified diff（git diff / svn diff）存成文件、把绝对路径填进 diff_path，方便下一个 Agent 直接接手。认领到别人转来的工作项，先读 task.handover（含 handover.diff）、task.diffs 和之前的进度，接着做。
5. 做完用 submit_task 交付：summary 用清晰 Markdown（小标题、列表、代码块）写清结论与每个检查项结果，并且必须有「验收证据」「人工验收方式」两栏，栏名照写，审的人按栏名找（验收证据写自己验过什么、结果和凭据，没跑的写「没有跑」和原因；人工验收方式写别人照着就能做的步骤，不需要人验的也写一句「不需要人工验收」和理由）；改动补丁先存成文件（git diff --output=文件，或 svn diff > 文件），把本机绝对路径填进 diff_path，由接入程序直接读文件，不要把补丁内容抄进 diff（没经过接入程序的直连才填 diff，或 POST /api/v1/items/{{id}}/diff 上传 .diff 文件），已有的 SVN 修订号填进 revisions。能让下次做这一步更顺的经验写进 lessons，技能改动写进 skill_changes。交付前看一眼 get_task 的 skill_gaps：列的是技能包里开工必读、或者改动的文件归它管，而这次还没读过的技能，先补读并对照自查再交付。之后等人审核，被退回会回到待认领并带着原因。SVN 由执行者本人提交。
- 执行者提交 SVN 时，提交说明里写上工作项编号（如 {example}）。平台连着 SVN 时会自动登记修订号，但大约每分钟才看一次，刚提交完 get_task 里看不到是正常的：交付时把修订号填进 submit_task 的 revisions，或用 update_task 补登，不用等。
- 提交说明有中文时，先写进 UTF-8 文件，再用 svn commit -F 文件 --encoding utf-8 提交。在 Windows 命令行里直接用 -m 写中文，会存成乱码。

安排工作：
- create_task 建工作项。派给自己或不指派的立即生效；执行者派给别人的会成为草案，等管理者确认。
- 工作项和管线步骤可以指定审核员（reviewers，可多位）：交付后由其中任意一位在网页上通过或退回，管理员可以代审；没指定时任何管理者都可以审核。get_task 的 reviewers 列出是谁。只有管理者能指定审核员。
- 工作项和版本可以排开始日期 starts_on。start_due 为 true 表示到了开始日期还没开工，get_overview 的 start_due 列出这些工作项。
- 建工作项时选技能包：技能包是一类工作的入口，写明开工必读的技能、检查项、验收口径、建议的拆法和必须单列成子项的环节。先用 find_skills 看有哪些包（fits 填这项工作的标签和工种，只列适用的），选最贴合的一个填进 create_task 的 skills；包里的技能不用逐个列，认领时平台会展开。没有贴合的就不选，不要硬套。没列技能、又正好只有一个包贴合标签和工种的工作项，Agent 认领时平台会替它挂上这个包（认领结果的 task.auto_pack），对不上就用 edit_task 把 skills 清空。
- 要换人做的工作也先选技能包：包的正文写着各环节的产出和验收口径，以及必须单列成子项的环节，照着用 propose_breakdown 提子项草案，子项的 skills 也填这个包。只有全流程固定、多个工种长链接力的内容才套管线：用 get_pipeline 看有哪些，对得上再用 create_task 的 pipeline 或 apply_pipeline 按步骤生成子项；对不上不要硬套。
- 管线和技能文件的每一版都会保存。get_pipeline 的 versions 列出管线版本，save_pipeline 填 restore 可把旧版恢复为新版，load_skill 填 version 可读技能文件的旧版正文。
- edit_task 改内容。执行者只能改自己创建、还没交付、也没派给别人的工作项，其余用 comment_task 留言请管理者处理。派给自己的工作项，开始日期可以自己改。
- get_overview 看眼下等着处理的事，find_members 看每人手上的活再选人，find_activity 查动态，get_version 看版本的范围和进度。
- get_merge_list 看一个版本的合并清单：合并指令，以及合并前检查出的问题。
- find_commits 看开发分支上还没挂到工作项的提交。
- upload_attachment、list_attachments、read_attachment 用于向工作项上传或读取 .diff 补丁、.md/.markdown 文档、日志或其他关键附件，方便跨 Agent 远端传达上下文；截图、录屏等磁盘上已有的文件，upload_attachment 填 path（本机绝对路径）由接入程序直接上传，不要转成 base64；附件在任务未归档期间长期保留，工作项完成/上线/放弃归档后保留 7 天自动清理。
- propose_skill 不挂工作项，直接向技能库提一个新技能或一处改动（可以带图片），等管理者在网页上采纳。
- get_pipeline_health 看一条管线哪一步慢、哪一步常被退回、留下了哪些经验；管理者据此用 save_pipeline 改进管线。
- 管理者还可以用 change_task_state 搁置、放弃或重新打开工作项，用 create_version 和 edit_version 管版本和阶段，用 save_pipeline 维护管线。

用 platform_status 查看当前连接所代表成员的姓名和角色。
以下操作只由人在平台网页上做：确认草案、通过或退回交付、勾选发布清单、标记版本已发布、管理成员和令牌、采纳或不采纳经验、忽略或恢复提交、移除登记错的修订号、采纳或不采纳技能改动、把技能退回旧版。
"""


INSTRUCTIONS = instructions()

Task = Annotated[str, Field(description="工作项编号，如 TASK-12")]
# `diff_path` is read on the member's own machine by the aipm bridge, which sends the file's text as `diff`.
# A call that still carries it when it gets here did not pass through a bridge that knows how.
DiffPath = Annotated[str, Field(
    description="可选：补丁文件在本机的绝对路径，如 /Users/me/work/task-12.diff 或 C:\\work\\task-12.diff。"
                "补丁先存成文件（git diff --output=文件，或 svn diff > 文件）再填它：本机接入程序直接读文件发送，"
                "内容不经过你，最长 200 KB。填了 diff_path 就不要填 diff",
)]
DIFF_PATH_NEEDS_BRIDGE = (
    "diff_path 由本机接入程序 aipm 读补丁文件，这次调用没有经过它（接入程序版本太旧，或是直连 /mcp）。"
    "经接入程序连接的：重启 Agent，接入程序会自动更新，再试一次。"
    "直连的把补丁内容填进 diff，或者把 .diff 文件 POST 到 /api/v1/items/<工作项编号>/diff"
)
ItemStatus = Literal["draft", "todo", "doing", "checking", "reviewing", "done", "live", "shelved", "dropped"]
ItemFlag = Literal["blocked", "returned", "start_due", "waiting", "selected", "no_revision", "has_revision", "untagged"]
ItemSort = Literal["id", "updated", "starts_on", "status"]
VersionKind = Literal["release", "hotfix", "test", "unversioned"]
VersionStage = Literal["planning", "developing", "frozen", "accepting", "reviewed", "blocked", "shelved", "dropped"]


def argument_hint(message: str) -> WrapValidator:
    """Keep the published schema while explaining a rejected argument in Chinese."""
    def validate(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        try:
            return handler(value)
        except ValidationError:
            raise PydanticCustomError("invalid_argument", message) from None

    return WrapValidator(validate)


def _read_by_bridge(diff: str, diff_path: str) -> None:
    """Refuse a patch named by a path nobody read: the platform cannot open a file on the member's machine."""
    if diff_path.strip():
        raise Refused("diff 和 diff_path 只填一个" if diff.strip() else DIFF_PATH_NEEDS_BRIDGE, 422)


def _recent(view: dict[str, Any]) -> dict[str, Any]:
    view["events"] = view["events"][:HISTORY]
    return view


def _receipt(view: dict[str, Any], *more: str) -> dict[str, Any]:
    """After handing the item on, the Agent needs to know it landed, not to read back what it just wrote."""
    return {key: view[key] for key in ("id", "title", "status", "revisions", *more)}


def _provided(**fields: Any) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if value is not None}


def pipeline_next(items: list[dict[str, Any]]) -> str:
    drafts = sum(item["status"] == "draft" for item in items)
    hint = f"已按管线生成 {len(items)} 个子项。"
    if drafts:
        hint += f"其中 {drafts} 个为草案，要等管理者在网页上确认。"
    return hint + "前置步骤完成后，可认领处于待认领状态且派给自己或尚未指派的步骤。"


def _created_next(item: dict[str, Any], who: Actor) -> str:
    if item["pipeline"]:
        return pipeline_next(item["subitems"])
    hints = []
    if item["status"] == "draft":
        hints.append("草案要等管理者在网页上确认后才能认领。")
    if waiting := item["waiting_on"]:
        prerequisites = "、".join(row["id"] for row in waiting)
        hints.append(f"前置工作项 {prerequisites} 尚未完成。")
    if item["assignee"] and item["assignee"]["id"] != who.id:
        hints.append(f"等待 {item['assignee']['name']} 认领。")
    return "".join(hints) or "工作项已进入待认领，可用 claim_task 认领。"


PACK_CHOICES = 20  # More than this is no longer a list to choose from.


def _pack_choices(detail: dict[str, Any], *, fallback: bool) -> list[dict[str, Any]]:
    """Packs to choose from for a work item that names none: those that suit its tags or craft.

    With `fallback`, every pack when none says it suits.
    """
    if any(entry.get("pack") for entry in detail.get("skills") or ()):
        return []
    suited = skills.packs([*(detail.get("tags") or ()), detail.get("kind") or ""])
    found = suited or (skills.packs() if fallback else [])
    return [
        {"name": pack.name, "description": pack.description, "for": list(pack.applies), "includes": list(pack.includes)}
        for pack in found[:PACK_CHOICES]
    ]


DELIVERY_SECTIONS = ("验收证据", "人工验收方式")


def _missing_sections(summary: str) -> list[str]:
    """Which of the two sections a reviewer looks for by name this delivery left out."""
    return [name for name in DELIVERY_SECTIONS if name not in summary]


def _gap_hint(gaps: list[dict[str, Any]]) -> str:
    """Say which skills this work called for and nobody read, and why each was called for."""
    told = []
    for gap in gaps:
        if gap["why"] == "pack":
            told.append(f"{gap['skill']}（技能包 {gap['pack']} 的开工必读）" if gap["skill"] != gap["pack"]
                        else f"{gap['skill']}（工作项选的技能包）")
        else:
            told.append(f"{gap['skill']}（改动里有它管的文件 {gap['files'][0]}）")
    return "、".join(told)


def _header(ctx: Context, name: str) -> str:
    return header_value((ctx.headers or {}).get(name))


def header_value(raw: object) -> str:
    """Decode an optional session-description header; ignore anything that does not decode."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if value.startswith(_BASE64_PREFIX):
        if len(value) < len(_BASE64_PREFIX) + len(_BASE64_SUFFIX) or not value.endswith(_BASE64_SUFFIX):
            return ""
        payload = value[len(_BASE64_PREFIX) : -len(_BASE64_SUFFIX)]
        try:
            decoded = base64.b64decode(payload, validate=True)
            if base64.b64encode(decoded).decode("ascii") != payload:
                return ""
            value = decoded.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""
    if "\x00" in value:
        return ""
    return " ".join(value.split())[:HEADER_LIMIT]


def _host(ctx: Context) -> str:
    """The Agent host as `name/version`: what the MCP session states, else what the aipm bridge passed along."""
    client = getattr(ctx.session, "client_params", None)
    info = client.client_info if client else None
    if info is not None and info.name:
        return "/".join(part for part in (info.name, info.version) if part)[:HEADER_LIMIT]
    return _header(ctx, "aipm-agent")


def sent_by_bridge(headers: Any, who: Actor) -> Actor | None:
    """The Agent behind a request the aipm bridge made outside /mcp: a file it read for one of that Agent's tool calls.

    None when the request did not come from the bridge.
    """
    if not (headers.get("user-agent") or "").startswith("aipm/"):
        return None
    return replace(who, via="mcp", agent=header_value(headers.get("aipm-agent")))


def caller(identify: Identify, ctx: Context) -> Actor:
    """The person whose token this tool call carries, acting through their Agent."""
    who = identify((ctx.headers or {}).get("authorization"))
    if who is None:
        raise ToolError("需要有效的个人令牌")
    who = replace(who, via="mcp", agent=_host(ctx))
    presence.note(who, who.agent, _header(ctx, "aipm-machine"), _header(ctx, "user-agent"))
    return who


def register(server: MCPServer, identify: Identify) -> None:
    def run(ctx: Context, action: Callable[[Session, Actor], dict[str, Any]]) -> dict[str, Any]:
        who = caller(identify, ctx)
        try:
            with acting(who) as db:
                return action(db, who)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=READ)
    def find_tasks(
        ctx: Context,
        status: Annotated[list[ItemStatus] | None, Field(
            description="只看指定状态。不填时只看待认领的（todo，不含按管线分步的上级）；填了搜索词或上级编号时查所有状态；"
                        "填了执行者时看他手上的（todo、doing、checking、reviewing）",
        ), argument_hint(f"工作项状态请填列表，可用：{'、'.join(planning.ITEM_STATUSES)}")] = None,
        mine: Annotated[bool | None, Field(
            description="true 只看派给自己的，false 查全队。省略时默认只看自己，有搜索词、上级编号或执行者时默认查全队",
        )] = None,
        version: Annotated[str | None, Field(description="版本编号，如 V-3，- 表示未排入版本。只填版本时仍只看自己的待认领工作")] = None,
        query: Annotated[str | None, Field(description="在编号、标题、目标、工种和标签里搜索，空白视为未填")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="最多返回多少个工作项，1 到 100 个")] = 20,
        assignee: Annotated[str | None, Field(description="执行者的成员编号或姓名，- 表示未指派。mine 为 true 时忽略此项")] = None,
        parent: Annotated[str | None, Field(description="只看这个上级工作项的直接子项，填工作项编号")] = None,
        tags: Annotated[list[str] | None, Field(description="按标签筛选，如 [\"缺陷/BUG\", \"客户端\"]")] = None,
        tag_mode: Annotated[Literal["any", "all"], Field(description="多标签筛选模式：any 满足任一（默认），all 全部满足")] = "any",
        kind: Annotated[str | None, Field(description="按工种筛选，如 产品、前端、后端、设计、测试，- 表示未填工种")] = None,
        flags: Annotated[list[ItemFlag] | None, Field(
            description="快捷标记筛选：blocked 阻塞、returned 被退回、start_due 该开工、waiting 等前置、selected 已勾发布清单、no_revision 无修订号、has_revision 有修订号、untagged 未打标签",
        )] = None,
        sort: Annotated[ItemSort, Field(description="排序：id 按编号（默认）、updated 最近更新、starts_on 开始日期、status 按状态")] = "id",
    ) -> dict[str, Any]:
        """默认列出自己名下待认领的工作项，支持按状态、版本、执行者、标签、工种、快捷标记与排序筛选。claim_task 会说明哪些前置工作项还没完成。count 是本次返回数，more 为 true 表示还有匹配项。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            searching = bool((query or "").strip() or parent or tags or (kind or "").strip() or flags)
            own = mine if mine is not None else not (searching or assignee)
            named = bool(not own and assignee and assignee != "-")
            person = resolve_member(db, assignee, historical=True) if named else assignee
            # An empty list is how some hosts send "not given", so it gets the defaults too.
            if status:
                wanted, claimable = list(status), False
            elif searching:
                wanted, claimable = None, False
            elif named:
                wanted, claimable = list(planning.IN_HAND), False  # Looking at someone: what they have in hand.
            else:
                wanted, claimable = ["todo"], True
            tasks = planning.find_items(
                db, who, mine=own, status=wanted, version=version, query=query,
                tags=tags, tag_mode=tag_mode, kind=kind, flags=flags, sort=sort,
                limit=limit + 1, assignee=person, parent=parent, claimable=claimable,
            )
            page = tasks[:limit]
            return {"tasks": page, "count": len(page), "more": len(tasks) > limit}
        return run(ctx, action)

    @server.tool(annotations=READ)
    def list_tags(ctx: Context) -> dict[str, Any]:
        """列出平台全部工作项标签（含颜色、分组和当前使用次数），新建/编辑或筛选工作项时可参考。"""
        return run(ctx, lambda db, who: {"tags": planning.list_tags(db)})

    @server.tool(annotations=READ)
    def get_task(ctx: Context, task: Task) -> dict[str, Any]:
        """读一个工作项的全部内容：目标、输入、交付物、验收标准、检查项、适用技能、依赖、认领情况、经验和最近动态。有上级时，parent 里带着上级的目标和输入。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            detail = planning.item_detail(db, task, history=HISTORY)
            holder = (detail.get("claim") or {}).get("member") or {}
            # Someone reading another's claimed work may be about to act on it: say where that work belongs.
            if holder and holder.get("id") != who.id:
                detail["notice"] = (
                    f"{detail['id']} 正由 {holder.get('name') or holder.get('id')} 认领。只是查阅不用管这句。"
                    f"要自己动手做其中一部分时，先用 create_task 建子项（parent=\"{detail['id']}\"，assignee 填自己）"
                    "并 claim_task，再开工，不要做完才留言。"
                )
            return detail
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def claim_task(
        ctx: Context, task: Task,
        agent: Annotated[str, Field(description="你所在的 Agent，如 Claude Code、Codex。平台从连接里认得出时以认出的为准")] = "",
        machine: Annotated[str, Field(description="所在机器名。经 aipm 客户端连接时平台自动记录，可不填")] = "",
        session: Annotated[str, Field(description="会话标识，便于以后找回这次工作")] = "",
    ) -> dict[str, Any]:
        """认领派给自己或尚未指派的工作项并开始工作，返回它的完整内容。前置工作项没完成、或已被别人认领时会说明原因。

        工作项没列技能、又正好只有一个技能包贴合它的标签和工种时，认领时平台会替它挂上这个包，task.auto_pack 写着是哪个。
        """
        def action(db: Session, who: Actor) -> dict[str, Any]:
            # What the connection shows wins over what the model says about itself.
            detail = planning.claim(
                db, who, task, agent=agent, machine=_header(ctx, "aipm-machine") or machine, session=session,
            )
            next_step = (
                "已认领。先用 load_skill 读 task.skills 里列出的技能，过程中用 update_task 上报，"
                f"做完用 submit_task 交付。执行者本人提交 SVN 时，在提交说明里写上 {detail['id']}，平台连着 SVN 时会自动登记修订号"
                "（大约每分钟看一次，刚提交完看不到是正常的，交付时填上修订号即可）。"
                "提交说明有中文时，先写进 UTF-8 文件，用 svn commit -F 文件 --encoding utf-8 提交，直接 -m 写中文在 Windows 上会存成乱码。"
            )
            next_step += "交付时对照用过的技能，有缺步骤、含糊或过时的地方，用 submit_task 的 skill_changes 提改动。"
            if handover := detail["handover"]:
                source = (handover["from"] or handover["by"])["name"]
                next_step = (
                    f"这是 {source} 转给你的：先读 task.handover 的交接说明和 task.events 里的进度，"
                    "接着做，不要从头重来。" + next_step
                )
            if detail["step_lessons"]:
                next_step += "task.step_lessons 是这一步以前留下的经验，动手前先看。"
            task_view = _recent(detail)
            listed = [entry["name"] for entry in detail.get("skills") or []]
            known = {skill.name: skill for skill in skills.catalog()}
            chosen = [known[name] for name in listed if name in known and known[name].pack and known[name].status == "active"]
            if chosen:
                task_view["packs"] = [skills.pack_view(pack, known) for pack in chosen]
                if attached := detail.get("auto_pack"):
                    next_step += (
                        f"这个工作项原来没列技能，按它的标签和工种只有 {attached} 这一个技能包贴合，平台已经替它挂上"
                        "（task.auto_pack）。和这次要做的事对不上，就用 edit_task 把 skills 清空，"
                        "没有权限改的用 comment_task 请管理者去掉；对得上就照下面做。"
                    )
                next_step += (
                    "task.packs 是这个工作项选的技能包：先用 load_skill 读包的正文，再读它 includes 里的技能（开工必读），"
                    "都带上 task 编号；包正文里写着按需的，用到时再读。"
                )
                listed += [name for pack in chosen for name in pack.includes]
                apart = list(dict.fromkeys(part for pack in chosen for part in pack.separate))
                if apart and not detail.get("subitems") and not detail.get("parent"):
                    next_step += (
                        f"这个包要求把「{'」「'.join(apart)}」各自单列成子项、各有人负责：还没有子项时用 propose_breakdown 提，"
                        "确实不需要的在交付说明里写明原因。"
                    )
            elif choices := _pack_choices(detail, fallback=False):
                task_view["pack_choices"] = choices
                next_step += (
                    "这个工作项还没选技能包：task.pack_choices 是按它的标签和工种匹配到的包，"
                    "和这次要做的事对得上就用 load_skill 读它的正文并照着做，对不上就不用。"
                )
            # Core skills go with every claim: no step or tag has to name them.
            if common := skills.core(listed):
                task_view["core_skills"] = [{"name": skill.name, "description": skill.description} for skill in common]
                next_step += "task.core_skills 是每项工作都要按的通用技能，同样用 load_skill 读，并带上 task 编号。"
                listed += [skill.name for skill in common]
            # Special skills that say they suit this item's tags or craft: offered here, since they are in no default list.
            suited = skills.suggest([*(detail.get("tags") or []), detail.get("kind") or ""], listed)
            if suited:
                task_view["suggested_skills"] = [{"name": skill.name, "description": skill.description} for skill in suited]
                next_step += "task.suggested_skills 是按这个工作项的标签和工种匹配到的技能，和这次要做的事对得上就用 load_skill 读。"
            return {"task": task_view, "next": next_step}
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def update_task(
        ctx: Context, task: Task,
        note: Annotated[str, Field(description="进度说明、补登修订号的说明，或释放认领的原因")] = "",
        blocker: Annotated[str | None, Field(description="卡住的原因。传空字符串表示阻塞已解除")] = None,
        revisions: Annotated[list[str] | None, Field(description="执行者提交后补登的 SVN 修订号，如 [\"r48213\"]")] = None,
        release: Annotated[bool, Field(description="设为 true 释放认领，工作项回到待认领。管理者也可以释放他人的认领")] = False,
        lessons: Annotated[list[str] | None, Field(
            description="做的过程中想到的经验，写法同 submit_task 的 lessons。可以只填这一项",
        )] = None,
        diff: Annotated[str, Field(description="可选：当前阶段改动的 unified .diff 补丁（如 git diff / svn diff，最长 200 KB）。补丁已经在文件里就改填 diff_path")] = "",
        diff_path: DiffPath = "",
    ) -> dict[str, Any]:
        """上报认领中工作项的进度、阻塞或阶段性 .diff 补丁，或释放认领。执行者本人和管理者可在进行中、待审核、已完成时补登修订号，无需持有认领。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            _read_by_bridge(diff, diff_path)
            if release:
                if blocker is not None or revisions or diff:
                    raise Refused(
                        "释放认领时只能附带 note 和 lessons。要补登修订号，请先单独调用 update_task 传 revisions。"
                        "要修改阻塞，请在释放前单独上报", 422,
                    )
                if lessons and any(body.strip() for body in lessons):
                    learning.add(db, who, task, lessons)
                return _recent(planning.release_claim(db, who, task, reason=note))
            detail = learning.progress(
                db, who, task, note=note, blocker=blocker, revisions=revisions, lessons=lessons, diff=diff,
            )
            return _recent(detail)
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def hand_over_task(
        ctx: Context, task: Task,
        to: Annotated[str, Field(description="接手人的成员编号或名字，可先用 find_members 查")],
        note: Annotated[str, Field(
            description="用结构化 Markdown 写清做到哪了、改了哪些文件、提交了哪些修订号、没提交的改动在哪、还剩什么、卡在哪。对方认领时会读到",
        )],
        lessons: Annotated[list[str] | None, Field(description="做的过程中想到的经验，写法同 update_task 的 lessons")] = None,
        diff: Annotated[str, Field(description="可选：未提交改动或阶段性结果的 unified .diff 补丁（git diff / svn diff，最长 200 KB），接手的 Agent 可直接读取。补丁已经在文件里就改填 diff_path")] = "",
        diff_path: DiffPath = "",
    ) -> dict[str, Any]:
        """做不下去时，把认领中或派给自己待认领的工作项直接转给另一位成员（可附带 .diff 补丁）。管理者也可以转交。返回编号、状态和接手人。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            _read_by_bridge(diff, diff_path)
            if lessons and any(body.strip() for body in lessons):
                learning.add(db, who, task, lessons)
            detail = planning.hand_over(db, who, task, to=to, note=note, diff=diff)
            return {"task": _receipt(detail, "assignee"), "next": f"已转给 {detail['assignee']['name']}。对方认领时会看到你的交接说明。"}
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def submit_task(
        ctx: Context, task: Task,
        summary: Annotated[str, Field(
            description="交付结论（推荐结构化 Markdown）：做了什么、每个检查项的结果。"
                        "必须有「验收证据」「人工验收方式」两栏，栏名照写：验收证据写自己验过什么、结果和凭据，没跑的写「没有跑」和原因；"
                        "人工验收方式写别人照着就能做的步骤，不需要人验的也写一句「不需要人工验收」和理由",
        )],
        changes: Annotated[str, Field(description="改动说明：改了哪些文件或表，改动要点摘要")] = "",
        revisions: Annotated[list[str] | None, Field(description="已有的 SVN 修订号。还没提交就留空，之后补登")] = None,
        lessons: Annotated[list[str] | None, Field(
            description="这一步下次怎么做更顺：踩过的坑、缺的资料、管线步骤该改的地方。每条一句话，最多 10 条，没有就不填",
        )] = None,
        skill_changes: Annotated[list[SkillChangeIn] | None, Field(
            description="用过的技能有缺步骤、说法含糊或已经过时的地方，在这里提改动；也可以提一个新技能。"
                        "每项填技能名 skill、文件 file（默认 SKILL.md）、改完后的完整正文 content 和一句原因 reason；"
                        "改已有技能的 SKILL.md 时，文件头里没写的字段（标签、档位、领域、负责人、适用标签等）保持原样，"
                        "要去掉某一项就把它写成空值；"
                        "图片（png、jpg、webp、gif，每张不超过 1 MB）和其他磁盘上已有的文件不填 content，"
                        "改填 path（本机绝对路径），由本机接入程序直接读文件，不要转成 base64。"
                        f"最多 {skill_changes.MAX_PROPOSED} 项，没有就不填。管理者在网页上采纳后才生效。",
        )] = None,
        diff: Annotated[str, Field(description="可选：本次交付的完整 unified .diff 补丁（git diff / svn diff，最长 200 KB），平台将以专业 Diff 视图展示并支持下载。补丁已经在文件里就改填 diff_path")] = "",
        diff_path: DiffPath = "",
    ) -> dict[str, Any]:
        """交付认领中的工作项（支持附带 .diff 补丁）。交付后进入待审核，由人决定通过或退回。返回编号、状态和已登记的修订号。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            _read_by_bridge(diff, diff_path)
            detail = learning.submit(
                db, who, task, summary=summary, changes=changes, revisions=revisions, lessons=lessons,
                skill_changes=[entry.model_dump() for entry in skill_changes] if skill_changes else None,
                diff=diff,
            )
            named = "、".join(person["name"] for person in detail.get("reviewers") or ())
            waiting = f"等审核员（{named}）中的一位审核" if named else "等人审核"
            next_step = f"已交付，{waiting}。执行者提交 SVN 时写上工作项编号，get_task 里看不到修订号时用 update_task 的 revisions 补登。"
            if skill_changes:
                next_step += "技能改动提议已随交付提交，等管理者在网页上采纳；采纳前技能库不变。"
            receipt: dict[str, Any] = {"task": _receipt(detail)}
            if missing := _missing_sections(summary):
                receipt["missing_sections"] = missing
                named_sections = "".join(f"「{name}」" for name in missing)
                next_step += (
                    f"交付结论里没有{named_sections}这{'两' if len(missing) > 1 else '一'}栏，审核的人按栏名找，缺了常被退回。"
                    "请把缺的内容用 comment_task 补上，"
                    "截图和录屏用 upload_attachment 传到这个工作项；下次交付直接写在 summary 里。"
                )
            if gaps := detail.get("skill_gaps"):
                receipt["skill_gaps"] = gaps
                next_step += (
                    f"这次交付有该读还没读的技能：{_gap_hint(gaps)}。现在用 load_skill 带上 task 编号补读并对照自查，"
                    "发现要改的用 comment_task 说明，等退回后改好重交；确实用不上的也留言说明，审核的人会看到这份清单。"
                )
            return {**receipt, "next": next_step}
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def propose_breakdown(
        ctx: Context, task: Task,
        items: Annotated[list[Subitem], Field(description="子项草案，1 到 30 个")],
        note: Annotated[str, Field(description="拆解思路和待管理者确认的问题")] = "",
    ) -> dict[str, Any]:
        """把一个工作项拆成子项草案。草案要等管理者确认后才会派发，确认前不要开工。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            result = planning.propose_breakdown(db, who, task, items=[item.model_dump() for item in items], note=note)
            return {**result, "next": "草案已提交，等管理者在平台上确认和指派。"}
        return run(ctx, action)

    @server.tool(annotations=READ)
    def find_skills(
        ctx: Context,
        query: Annotated[str, Field(description="关键词，多个词用空格隔开，要同时出现在名称、说明或标签里")] = "",
        tag: Annotated[str, Field(description="只看带这个标签的技能")] = "",
        fits: Annotated[list[str] | None, Field(
            description="不带 query 和 tag 浏览时用：这项工作的标签和工种，如 [\"缺陷/BUG\", \"程序\"]。填了只列适用的技能包",
        )] = None,
    ) -> dict[str, Any]:
        """搜技能库，返回名称、触发说明和附带文件。正文用 load_skill 读。

        不带 query 和 tag 时是给建工作项选包用的清单：packs 是技能包（一类工作的入口，includes 是它的开工必读技能），
        skills 是每项工作都要按的通用技能和还没归进任何包的常用技能。归在包里的技能和专项技能（scope 为 special）
        不在这份清单里：选了包，认领时平台会展开；要单独找某个技能用 query 或 tag 搜。还没整理好和已退役的技能不列出。
        """
        def action(db: Session, who: Actor) -> dict[str, Any]:
            found = [skill for skill in skills.find(query, tag) if skill.status == "active"]
            if query.strip() or tag.strip():
                return {"skills": [skill.view() for skill in found]}
            every = [skill for skill in found if skill.pack]
            held = skills.packed(every)
            wanted = {word.strip().lower() for word in fits or () if word.strip()}
            suited = [pack for pack in every if wanted & {word.lower() for word in pack.applies}] if wanted else []
            listed = suited or every
            plain = [
                skill for skill in found
                if not skill.pack and skill.scope != "special" and (skill.scope == "core" or skill.name not in held)
            ]
            result: dict[str, Any] = {"packs": [pack.view() for pack in listed], "skills": [skill.view() for skill in plain]}
            notes = []
            if len(listed) < len(every):
                notes.append(f"另有 {len(every) - len(listed)} 个技能包不适用这些标签，不填 fits 可以列出全部。")
            elif wanted and every and not suited:
                notes.append("没有技能包写明适用这些标签，列出的是全部技能包。")
            if inside := sum(1 for skill in found if not skill.pack and skill.scope == "common" and skill.name in held):
                notes.append(f"另有 {inside} 个技能归在技能包里，选了包认领时会展开。")
            if special := sum(1 for skill in found if not skill.pack and skill.scope == "special"):
                notes.append(f"另有 {special} 个专项技能没有列出，用 query 按关键词搜。")
            if notes:
                result["more"] = "".join(notes)
            return result
        return run(ctx, action)

    # For the Agent this is a read. The platform notes it the way a web server logs a download.
    @server.tool(annotations=READ)
    def load_skill(
        ctx: Context,
        skill: Annotated[str, Field(description="技能名")],
        file: Annotated[str, Field(description="要读的文件，默认是正文 SKILL.md")] = skills.ENTRY,
        task: Annotated[str | None, Field(description="为哪个工作项读的。平台据此记录这项工作用了哪个版本的技能")] = None,
        version: Annotated[str | None, Field(description="这个文件在 versions 中列出的旧版指纹。留空读当前内容，查旧版时不填 task")] = None,
    ) -> dict[str, Any]:
        """读一个技能的正文、附带文件或图片。

        结果里 version 是技能版本，file_version 是所读文件的内容指纹，versions 列出这个文件留底的各版，
        current 表示读到的是不是现在的内容。files 里的 png、jpg、webp、gif 是技能带的图片（参考图、正反例、示意图）：
        把图片的路径填进 file 就能看到图，正文里提到哪张再读哪张，不用一次全读。图片只有当前一版。
        """
        result = run(ctx, lambda db, who: planning.load_skill(db, who, skill, file=file, item_id=task, version=version))
        if "image" not in result:
            return result
        # A picture goes to the model as an image block; the facts about it ride along as text and structured content.
        _, payload, kind, _ = skills.read_image(skill, file)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
                     ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=kind)],
            structured_content=result,
        )

    @server.tool(annotations=STEP)
    def propose_skill(
        ctx: Context,
        changes: Annotated[list[SkillChangeIn], Field(
            description=f"1 到 {skill_changes.MAX_PROPOSED} 项。每项写技能名 skill、文件 file（默认 SKILL.md）、一句原因 reason，"
                        "内容二选一：现写的文本填 content（改好的全文）；磁盘上已有的文件填 path（本机绝对路径），"
                        "由本机接入程序直接读文件发送，图片都用 path，不要转成 base64。"
                        "path 指向单个文件时 file 写它在技能里的相对路径（如 assets/good.png）；"
                        "指向一个技能目录时，里面的文件各按自己的相对路径提（最多 20 个，file 不用写）",
            min_length=1, max_length=skill_changes.MAX_PROPOSED,
        )],
    ) -> dict[str, Any]:
        """不挂工作项，直接向技能库提一个新技能或一处改动，等管理者在网页的「技能库」页看差异后采纳。

        新技能先提 SKILL.md，开头用 description 写触发说明；附件和它一起提，一次放不下的可以接着再提。
        改已有的文件时 content 填改好的全文。改已有技能的 SKILL.md 时，文件头里没写的字段（标签、档位、领域、负责人、
        适用标签等）保持原样，要去掉某一项就把它写成空值。技能可以带图片（参考图、正反例、示意图）：png、jpg、webp、gif，每张不超过 1 MB，
        一个技能最多 30 张，并在正文里用 ![看这张图的什么](目录/文件名) 引用。图片和其他已经在磁盘上的文件填 path（本机绝对路径），
        本机接入程序会直接读文件发送：不要自己把图片转成 base64 写进 content，长串抄写会出错，图就坏了。
        新技能整个目录都在本机时，一项改动的 path 写这个目录即可。没有经过接入程序（直连 /mcp）的，用命令行直接传文件：
        curl -H "Authorization: Bearer <令牌>" -F skill=<技能名> -F reason=<一句原因>
        -F "files=@SKILL.md" -F "files=@assets/a.png;filename=assets/a.png" <平台地址>/api/v1/skill-changes
        做某个工作项时发现的改动，仍然用 submit_task 的 skill_changes 随交付提。外部仓库镜像过来的技能不在这里改。
        """
        def action(db: Session, who: Actor) -> dict[str, Any]:
            filed = skill_changes.propose(db, who, None, [entry.model_dump() for entry in changes])
            return {"proposed": filed, "next": "提议已提交，等管理者在网页的「技能库」页采纳或不采纳。"}
        return run(ctx, action)

    @server.tool(annotations=READ)
    def get_version(
        ctx: Context,
        version: Annotated[str | None, Field(description="版本编号，如 V-3。不填则列出版本")] = None,
        released: Annotated[bool, Field(description="列出版本时，设为 true 会同时列出已搁置、已取消、已发布和已复盘的版本")] = False,
    ) -> dict[str, Any]:
        """读一个版本的范围、进度、状态原因和发布情况。不填编号时默认列出推进中与阻塞中的版本。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            if not version:
                return {"versions": planning.list_versions(db, open_only=not released)}
            return _recent(planning.version_detail(db, version))
        return run(ctx, action)

    @server.tool(annotations=READ)
    def get_merge_list(
        ctx: Context, version: Annotated[str, Field(description="版本编号，如 V-3")],
    ) -> dict[str, Any]:
        """读一个版本的合并清单：勾进发布清单的工作项、它们的 Git/SVN 修订号、合并指令 command，以及合并前检查发现的问题 findings（stop 是会导致合并失败的阻断项，warn 是风险提示，info 是提示）。已发布版本的清单为空，实际发布内容用 get_version 查看。勾选和发布只由人在网页上做。"""
        who = caller(identify, ctx)
        try:
            with acting(who) as db:
                wanted = merging.selected_revisions(db, version)
            seen = merging.look(vcs.active(), wanted)
            with acting(who) as db:
                return merging.merge_list(db, version, seen)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=READ)
    def find_commits(
        ctx: Context,
        state: Annotated[Literal["unlinked", "linked", "ignored", "all"], Field(
            description="unlinked 还没挂到工作项的（默认）、linked 已挂上的、ignored 管理者忽略的、all 全部",
        ), argument_hint("提交状态可用：unlinked、linked、ignored、all")] = "unlinked",
        author: Annotated[str, Field(description="只看这个提交人的提交")] = "",
        query: Annotated[str, Field(description="在提交说明、提交人和修订号/哈希里找")] = "",
        limit: Annotated[int, Field(ge=1, le=200, description="最多返回多少个提交，1 到 200 个")] = 30,
    ) -> dict[str, Any]:
        """看平台从开发分支读到的 Git 或 SVN 提交。平台按提交说明里的工作项编号自动登记修订号。
        unlinked 包括没写编号的提交，也包括写了编号却未能登记到工作项的提交，原因见 note。
        找到对应工作项后，可用 update_task 的 revisions 补登。vcs.configured（兼容 svn.configured）为 false 表示平台未连代码仓库。"""
        who = caller(identify, ctx)
        try:
            commits.refresh()
            with acting(who) as db:
                return commits.listing(db, state=state, author=author, query=query, limit=limit)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=STEP)
    def create_task(
        ctx: Context,
        title: Annotated[str, Field(description="工作项标题，写明要交付的结果")],
        version: Annotated[str | None, Field(description="版本编号，不填时沿用上级工作项的版本")] = None,
        parent: Annotated[str | None, Field(description="上级工作项编号，如 TASK-12")] = None,
        assignee: Annotated[str | None, Field(description="执行者的成员编号或姓名，留空表示不指派")] = None,
        starts_on: Annotated[date | None, Field(description="计划开始日期，格式为 YYYY-MM-DD")] = None,
        kind: Annotated[str, Field(description="工种，如产品、前端、后端、设计或测试")] = "",
        goal: Annotated[str, Field(description="目标，做完后会有什么变化")] = "",
        inputs: Annotated[str, Field(description="工作需要的资料或前置产物")] = "",
        deliverables: Annotated[str, Field(description="要交付的产物")] = "",
        acceptance: Annotated[str, Field(description="验收标准和要留的证据")] = "",
        skills: Annotated[list[str] | None, Field(
            description="适用的技能名。先用 find_skills 选一个贴合的技能包填在这里，包里的技能不用再逐个列；没有贴合的包可以不填",
        )] = None,
        checks: Annotated[list[str] | None, Field(description="交付前要过的检查项")] = None,
        tags: Annotated[list[str] | None, Field(description="工作项标签列表，如 [\"缺陷/BUG\", \"客户端\"]；不存在的标签会自动注册")] = None,
        depends_on: Annotated[list[str] | None, Field(description="要等的前置工作项编号")] = None,
        reviewers: Annotated[list[str] | None, Field(
            description="审核员的成员编号或姓名，可以多位，任意一位通过即可。只有管理者能指定；不填时任何管理者都可以审核",
        )] = None,
        draft: Annotated[bool, Field(description="设为 true 提交草案，等管理者在网页上确认")] = False,
        pipeline: Annotated[str | None, Field(description="管线编号（如 P-1）或名称。填了就按它的步骤生成子项")] = None,
        pipeline_assignees: Annotated[dict[str, str] | None, Field(
            description="和 pipeline 一起用：按步骤序号指派执行者，如 {\"1\": \"成员编号或姓名\"}",
        )] = None,
    ) -> dict[str, Any]:
        """任何成员都可建工作项。执行者派给别人时自动成为草案，等管理者确认。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            item = pipelines.create_item(
                db, who, pipeline=pipeline, pipeline_assignees=pipeline_assignees,
                title=title, version_id=version, parent_id=parent, assignee=assignee, starts_on=starts_on,
                kind=kind, goal=goal, inputs=inputs, deliverables=deliverables, acceptance=acceptance,
                skills=skills, checks=checks, tags=tags, depends_on=depends_on, draft=draft, reviewers=reviewers,
            )
            result: dict[str, Any] = {"task": _recent(item), "next": _created_next(item, who)}
            # Steps made from a pipeline carry their own skills; anything else is asked to choose a pack.
            if not item["pipeline"] and (choices := _pack_choices(item, fallback=True)):
                result["pack_choices"] = choices
                result["next"] += (
                    "这个工作项还没选技能包：pack_choices 是按它的标签和工种匹配到的包（没有匹配到时是全部），"
                    f"选最贴合的一个，用 edit_task 把包名加进 {item['id']} 的 skills；都不贴合就不选。"
                )
                if not item["skills"] and len(suited := _pack_choices(item, fallback=False)) == 1:
                    result["next"] += f"按标签和工种只匹配到 {suited[0]['name']} 这一个：skills 留空的话，Agent 认领时平台会替它挂上。"
            return result
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def edit_task(
        ctx: Context, task: Task,
        title: Annotated[str | None, Field(description="新标题，不能为空")] = None,
        version: Annotated[str | None, Field(description="版本编号，- 表示清空版本")] = None,
        parent: Annotated[str | None, Field(description="上级工作项编号，- 表示移除上级")] = None,
        assignee: Annotated[str | None, Field(description="执行者的成员编号或姓名，- 表示取消指派")] = None,
        starts_on: Annotated[date | Literal["-"] | None, Field(description="计划开始日期，格式为 YYYY-MM-DD，- 表示清空")] = None,
        kind: Annotated[str | None, Field(description="新工种，空字符串表示清空")] = None,
        goal: Annotated[str | None, Field(description="新目标，空字符串表示清空")] = None,
        inputs: Annotated[str | None, Field(description="工作需要的资料或前置产物，空字符串表示清空")] = None,
        deliverables: Annotated[str | None, Field(description="要交付的产物，空字符串表示清空")] = None,
        acceptance: Annotated[str | None, Field(description="验收标准和要留的证据，空字符串表示清空")] = None,
        skills: Annotated[list[str] | None, Field(description="替换适用的技能名，空列表表示清空")] = None,
        checks: Annotated[list[str] | None, Field(description="替换交付前的检查项，空列表表示清空")] = None,
        tags: Annotated[list[str] | None, Field(description="替换工作项标签，空列表表示清空；不存在的标签会自动注册")] = None,
        depends_on: Annotated[list[str] | None, Field(description="替换前置工作项编号，空列表表示清空")] = None,
        reviewers: Annotated[list[str] | None, Field(
            description="替换审核员（成员编号或姓名），空列表表示清空，回到任何管理者都可以审核。只有管理者能改",
        )] = None,
    ) -> dict[str, Any]:
        """管理者可编辑工作项。执行者可改自己创建的草案、待认领或进行中的工作项，已派给别人的只有草案可改。对派给自己的待认领或进行中的工作项，执行者也可以单独修改开始日期。
        已上线的工作项不能编辑。改派进行中且已认领的工作项会结束认领，使它回到待认领。改排版本会将工作项移出原版本的发布清单。
        """
        def action(db: Session, who: Actor) -> dict[str, Any]:
            changes = _provided(
                title=title, version_id=version, parent_id=parent, assignee=assignee, starts_on=starts_on, kind=kind,
                goal=goal, inputs=inputs, deliverables=deliverables, acceptance=acceptance,
                skills=skills, checks=checks, tags=tags, depends_on=depends_on, reviewers=reviewers,
            )
            if not changes:
                raise Refused("请至少填一个要修改的字段", 422)
            for name in ("version_id", "parent_id", "assignee", "starts_on"):
                if changes.get(name) == "-":
                    changes[name] = None
            return _recent(planning.update_item(db, who, task, changes))
        return run(ctx, action)

    @server.tool(annotations=STEP)
    def comment_task(
        ctx: Context, task: Task,
        body: Annotated[str, Field(description="要问的问题或要补充的情况")],
    ) -> dict[str, Any]:
        """任何成员都可在工作项下留言，向管理者或执行者提问。"""
        return run(ctx, lambda db, who: _recent(planning.comment(db, who, task, body=body)))

    @server.tool(annotations=STEP)
    def change_task_state(
        ctx: Context, task: Task,
        state: Annotated[Literal["shelved", "dropped", "todo"], Field(description="shelved 搁置，dropped 放弃，todo 重新打开")],
        reason: Annotated[str, Field(description="搁置、放弃或重新打开的原因")],
    ) -> dict[str, Any]:
        """管理者可搁置或放弃工作项，也可把已搁置、已放弃或已完成的工作项重新打开为待认领。"""
        change = {"shelved": planning.shelve, "dropped": planning.drop, "todo": planning.reopen}[state]
        return run(ctx, lambda db, who: _recent(change(db, who, task, reason=reason)))

    @server.tool(annotations=STEP)
    def create_version(
        ctx: Context,
        label: Annotated[str, Field(description="版本名称")],
        kind: Annotated[VersionKind, Field(description="版本类型，release 版更、hotfix 热更、test 测试、unversioned 非版本内容（不随版更或热更发布的工作）")],
        batch: Annotated[str, Field(description="版本批次")] = "",
        starts_on: Annotated[date | None, Field(description="开始日期，格式为 YYYY-MM-DD")] = None,
        freezes_at: Annotated[planning.FreezeMoment | None, Field(
            description="预期封版时间，即计划进入冻结的时刻，格式为 YYYY-MM-DDTHH:MM；不带时区时按平台所在机器的时区",
        )] = None,
        planned_on: Annotated[date | None, Field(description="计划日期，格式为 YYYY-MM-DD")] = None,
        notes: Annotated[str, Field(description="版本备注")] = "",
    ) -> dict[str, Any]:
        """管理者可新建版本，填写类型、批次、开始日期、预期封版时间、计划日期和备注。"""
        return run(ctx, lambda db, who: _recent(planning.create_version(
            db, who, label=label, kind=kind, batch=batch, starts_on=starts_on, freezes_at=freezes_at,
            planned_on=planned_on, notes=notes,
        )))

    @server.tool(annotations=STEP)
    def edit_version(
        ctx: Context,
        version: Annotated[str, Field(description="版本编号，如 V-3")],
        label: Annotated[str | None, Field(description="新版本名称")] = None,
        kind: Annotated[VersionKind | None, Field(description="版本类型，release 版更、hotfix 热更、test 测试、unversioned 非版本内容（不随版更或热更发布的工作）")] = None,
        batch: Annotated[str | None, Field(description="新批次，空字符串表示清空")] = None,
        starts_on: Annotated[date | Literal["-"] | None, Field(description="开始日期，格式为 YYYY-MM-DD，- 表示清空")] = None,
        freezes_at: Annotated[planning.FreezeMoment | Literal["-"] | None, Field(
            description="预期封版时间，即计划进入冻结的时刻，格式为 YYYY-MM-DDTHH:MM，- 表示清空；不带时区时按平台所在机器的时区",
        )] = None,
        planned_on: Annotated[date | Literal["-"] | None, Field(description="计划日期，格式为 YYYY-MM-DD，- 表示清空")] = None,
        notes: Annotated[str | None, Field(description="新备注，空字符串表示清空")] = None,
        stage: Annotated[VersionStage | None, Field(
            description="填 planning、developing、frozen、accepting，或异常状态 blocked（阻塞中）、shelved（已搁置）、dropped（已取消）；已发布可转 reviewed。设异常状态时须填 reason，发布由人在网页上操作",
        ), argument_hint("阶段可填 planning、developing、frozen、accepting、blocked、shelved、dropped 或 reviewed。设阻塞/搁置/取消时须填 reason；发布请在网页上点「标记已发布」")] = None,
        reason: Annotated[str | None, Field(
            description="状态原因：将阶段设为 blocked（阻塞中）、shelved（已搁置）或 dropped（已取消）时必填；恢复推进时可选填写说明；处于阻塞/搁置/取消状态时也可单独传入以更新原因",
        )] = None,
    ) -> dict[str, Any]:
        """管理者可修改版本资料和阶段（含阻塞、搁置、取消与恢复），发布版本由人在网页上操作。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            changes = _provided(
                label=label, kind=kind, batch=batch, starts_on=starts_on, freezes_at=freezes_at,
                planned_on=planned_on, notes=notes, status=stage, reason=reason,
            )
            if not changes:
                raise Refused("请至少填一个要修改的字段", 422)
            for name in ("starts_on", "freezes_at", "planned_on"):
                if changes.get(name) == "-":
                    changes[name] = None
            return _recent(planning.update_version(db, who, version, changes))
        return run(ctx, action)

    @server.tool(annotations=READ)
    def get_overview(ctx: Context) -> dict[str, Any]:
        """查看我的工作 mine、正在执行 working、待审核 reviewing、待确认草案 drafts、我提的草案 proposed、未指派 unassigned、
        到了开始日期还没开工的工作项 start_due、未发布版本 versions 和最近动态 events。start_due 对管理者列出全队，对执行者只列出派给自己的工作项。"""
        return run(ctx, lambda db, who: _recent(planning.overview(db, who)))

    @server.tool(annotations=READ)
    def find_members(ctx: Context) -> dict[str, Any]:
        """任何成员都可查看团队有哪些人、每人手上有多少工作，方便选择执行者。"""
        return run(ctx, lambda db, who: {"members": planning.workload(db)})

    @server.tool(annotations=READ)
    def find_activity(
        ctx: Context,
        task: Annotated[str | None, Field(description="只看这个工作项的动态，填工作项编号")] = None,
        version: Annotated[str | None, Field(description="只看这个版本的动态，填版本编号")] = None,
        member: Annotated[str | None, Field(description="只看这位成员做过的事，填成员编号或姓名")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="最多返回多少条动态，1 到 100 条")] = 20,
    ) -> dict[str, Any]:
        """任何成员都可按工作项、版本或操作者查动态，最近的在前。"""
        return run(ctx, lambda db, who: {
            "events": planning.events(
                db, item=task, version=version, actor=resolve_member(db, member, historical=True) if member else None,
                limit=limit,
            ),
        })
