import uuid

from app.core.audit import log_audit_event
from app.core.deps import RequestContext, get_db, require_permission
from app.core.permissions import Permissions
from app.core.repository import TenantScopedRepository
from app.integrations import providers
from app.integrations.credentials import (
    DEFAULT_VOICE,
    get_llm_key,
    is_sarvam_voice,
)
from app.integrations.sarvam import SarvamAPIError, chat_completion
from app.schemas.agent import (
    AgentFlowRead,
    AgentFlowSave,
    AIAgentCreate,
    AIAgentRead,
    AIAgentToolRead,
    AIAgentToolUpdate,
    AIAgentUpdate,
    PhoneNumberCreate,
    PhoneNumberRead,
    PhoneNumberUpdate,
    TestChatRequest,
    TestChatResponse,
)
from app.services import exotel as exotel_service
from app.services import plans
from app.services.flow_compiler import compile_flow_to_system_prompt
from app.services.voice_clones import clone_for_voice, is_sarvam_clone_id
from app.tools.registry import STAFF_ONLY_TOOLS, TOOL_REGISTRY
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, AIAgentTool, AIAgentVersion, PhoneNumber

router = APIRouter(tags=["ai-agents"])


class AIAgentRepository(TenantScopedRepository[AIAgent]):
    model = AIAgent


class AIAgentToolRepository(TenantScopedRepository[AIAgentTool]):
    model = AIAgentTool


class PhoneNumberRepository(TenantScopedRepository[PhoneNumber]):
    model = PhoneNumber


async def _require_own_agent(db: AsyncSession, tenant_id: uuid.UUID, agent_id: uuid.UUID | None):
    """A number may only route to an agent of the SAME tenant. The FK alone
    would let one tenant point its number at another tenant's agent."""
    if agent_id is None:
        return
    await AIAgentRepository(db, tenant_id).get(agent_id)  # 404s if not this tenant's


async def _save_number(db: AsyncSession, tenant_id: uuid.UUID, **fields) -> PhoneNumber:
    """Create + commit, turning the globally-unique-number violation into a
    409 (a number can belong to only one tenant) instead of a 500."""
    try:
        number = await PhoneNumberRepository(db, tenant_id).create(**fields)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This phone number is already registered"
        ) from exc
    await db.refresh(number)
    return number


async def _check_speech_choice(db: AsyncSession, tenant_id: uuid.UUID, *, voice: str | None) -> None:
    """An agent may speak only with a Sarvam cloned voice this workspace owns. Hearing and speaking are Sarvam only
    (the request schema refuses anything else); the language is checked by the schema too (Indian languages only)."""
    if is_sarvam_clone_id(voice) and await clone_for_voice(db, tenant_id, providers.SARVAM, voice) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "That cloned voice is not available to this workspace."
        )


@router.get("/ai-agents", response_model=list[AIAgentRead])
async def list_agents(
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[AIAgent]:
    return await AIAgentRepository(db, ctx.tenant_id).list()


@router.post("/ai-agents", response_model=AIAgentRead, status_code=status.HTTP_201_CREATED)
async def create_agent(
    payload: AIAgentCreate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AIAgent:
    await plans.ensure_can_create(db, ctx.tenant_id, "agents")
    await _check_speech_choice(db, ctx.tenant_id, voice=payload.voice)
    agent = await AIAgentRepository(db, ctx.tenant_id).create(**payload.model_dump())
    await db.commit()
    await db.refresh(agent)
    return agent


@router.get("/ai-agents/{agent_id}", response_model=AIAgentRead)
async def get_agent(
    agent_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> AIAgent:
    return await AIAgentRepository(db, ctx.tenant_id).get(agent_id)


@router.patch("/ai-agents/{agent_id}", response_model=AIAgentRead)
async def update_agent(
    agent_id: uuid.UUID,
    payload: AIAgentUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AIAgent:
    repo = AIAgentRepository(db, ctx.tenant_id)
    agent = await repo.get(agent_id)
    changes = payload.model_dump(exclude_unset=True)
    if "voice" in changes:
        await _check_speech_choice(db, ctx.tenant_id, voice=changes["voice"])
    if (
        changes.get("tts_provider") == providers.SARVAM
        and agent.tts_provider != providers.SARVAM
        and "voice" not in changes
        and not is_sarvam_voice(agent.voice)
    ):
        # Moving an old ElevenLabs agent to Sarvam: its ElevenLabs voice id means nothing to Sarvam.
        changes["voice"] = DEFAULT_VOICE
    for field, value in changes.items():
        setattr(agent, field, value)
    await db.commit()
    await db.refresh(agent)
    return agent


@router.get("/ai-agents/{agent_id}/tools", response_model=list[AIAgentToolRead])
async def list_agent_tools(
    agent_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[AIAgentTool]:
    await AIAgentRepository(db, ctx.tenant_id).get(agent_id)  # 404s if not in this tenant
    return await AIAgentToolRepository(db, ctx.tenant_id).list(limit=len(TOOL_REGISTRY) or 50)


@router.put("/ai-agents/{agent_id}/tools", response_model=AIAgentToolRead)
async def enable_agent_tool(
    agent_id: uuid.UUID,
    payload: AIAgentToolUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AIAgentTool:
    if payload.tool_name not in TOOL_REGISTRY or payload.tool_name in STAFF_ONLY_TOOLS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown tool: {payload.tool_name}")
    await AIAgentRepository(db, ctx.tenant_id).get(agent_id)  # 404s if not in this tenant

    result = await db.execute(
        select(AIAgentTool).where(
            AIAgentTool.tenant_id == ctx.tenant_id,
            AIAgentTool.agent_id == agent_id,
            AIAgentTool.tool_name == payload.tool_name,
        )
    )
    tool_row = result.scalar_one_or_none()
    if tool_row is None:
        tool_row = AIAgentTool(
            tenant_id=ctx.tenant_id,
            agent_id=agent_id,
            tool_name=payload.tool_name,
            enabled=payload.enabled,
            configuration=payload.configuration,
        )
        db.add(tool_row)
    else:
        tool_row.enabled = payload.enabled
        tool_row.configuration = payload.configuration
    await db.commit()
    await db.refresh(tool_row)
    return tool_row


@router.get("/ai-agents/{agent_id}/flow", response_model=AgentFlowRead)
async def get_agent_flow(
    agent_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> AgentFlowRead:
    await AIAgentRepository(db, ctx.tenant_id).get(agent_id)  # 404s if not in this tenant

    result = await db.execute(
        select(AIAgentVersion)
        .where(AIAgentVersion.tenant_id == ctx.tenant_id, AIAgentVersion.agent_id == agent_id)
        .order_by(AIAgentVersion.version.desc())
        .limit(1)
    )
    latest = result.scalar_one_or_none()
    if latest is None:
        # No flow saved yet — hand back an empty shape rather than 404 so the
        # canvas can start from its own built-in starter nodes.
        return AgentFlowRead(version=0, published=False, nodes=[], edges=[])

    config = latest.configuration or {}
    return AgentFlowRead(
        version=latest.version,
        published=latest.published,
        nodes=config.get("nodes", []),
        edges=config.get("edges", []),
    )


@router.put("/ai-agents/{agent_id}/flow", response_model=AgentFlowRead)
async def save_agent_flow(
    agent_id: uuid.UUID,
    payload: AgentFlowSave,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AgentFlowRead:
    agent = await AIAgentRepository(db, ctx.tenant_id).get(agent_id)

    latest_version = (
        await db.execute(
            select(AIAgentVersion.version)
            .where(AIAgentVersion.tenant_id == ctx.tenant_id, AIAgentVersion.agent_id == agent_id)
            .order_by(AIAgentVersion.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none() or 0

    version = AIAgentVersion(
        tenant_id=ctx.tenant_id,
        agent_id=agent_id,
        version=latest_version + 1,
        configuration={"nodes": payload.nodes, "edges": payload.edges},
        published=payload.publish,
    )
    db.add(version)

    # The compiled prompt is what the live agent actually runs on the next
    # call/turn (see app/services/agent_engine.py) — saving a published flow
    # is not just a visual save, it changes real behavior immediately.
    if payload.publish:
        agent.system_prompt = compile_flow_to_system_prompt(payload.nodes, payload.edges)

    await db.commit()
    await db.refresh(version)
    return AgentFlowRead(
        version=version.version,
        published=version.published,
        nodes=payload.nodes,
        edges=payload.edges,
    )


@router.post("/ai-agents/{agent_id}/test-chat", response_model=TestChatResponse)
async def test_agent_chat(
    agent_id: uuid.UUID,
    payload: TestChatRequest,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> TestChatResponse:
    """A real (but ephemeral, untooled) LLM turn for the Flow Studio "Test
    Agent" panel — nothing here is persisted to Message/Conversation, and no
    tools are executed, so a test run can never create a real payment link,
    send a real WhatsApp message, or transfer a real call. If nodes/edges
    are given, they're compiled fresh so you can test an unsaved edit;
    otherwise it uses the agent's currently saved system_prompt."""
    agent = await AIAgentRepository(db, ctx.tenant_id).get(agent_id)

    if payload.nodes is not None:
        system_prompt = compile_flow_to_system_prompt(payload.nodes, payload.edges or [])
    else:
        system_prompt = agent.system_prompt

    sarvam_api_key = await get_llm_key(db, ctx.tenant_id)
    history = [m.model_dump() for m in payload.messages]
    messages = [{"role": "system", "content": system_prompt}, *history]

    try:
        completion = await chat_completion(messages=messages, api_key=sarvam_api_key)
        reply = completion["choices"][0]["message"].get("content") or ""
    except SarvamAPIError as exc:
        raise HTTPException(status.HTTP_424_FAILED_DEPENDENCY, str(exc)) from exc

    return TestChatResponse(reply=reply)


@router.get("/phone-numbers", response_model=list[PhoneNumberRead])
async def list_phone_numbers(
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[PhoneNumber]:
    return await PhoneNumberRepository(db, ctx.tenant_id).list()


@router.post("/phone-numbers", response_model=PhoneNumberRead, status_code=status.HTTP_201_CREATED)
async def assign_phone_number(
    payload: PhoneNumberCreate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> PhoneNumber:
    """Registers an ExoPhone this workspace already has on its own Exotel
    account. Numbers are bought in Exotel (after its KYC), never here."""
    await plans.ensure_can_create(db, ctx.tenant_id, "phone_numbers")
    await _require_own_agent(db, ctx.tenant_id, payload.ai_agent_id)
    if await exotel_service.get_credentials(db, ctx.tenant_id) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Connect your Exotel account first (Integrations → Exotel).",
        )
    return await _save_number(db, ctx.tenant_id, **payload.model_dump())


@router.patch("/phone-numbers/{number_id}", response_model=PhoneNumberRead)
async def update_phone_number(
    number_id: uuid.UUID,
    payload: PhoneNumberUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> PhoneNumber:
    """Re-route inbound calls on this number to a different AI agent (or none)."""
    number = await PhoneNumberRepository(db, ctx.tenant_id).get(number_id)
    await _require_own_agent(db, ctx.tenant_id, payload.ai_agent_id)
    number.ai_agent_id = payload.ai_agent_id
    await db.commit()
    await db.refresh(number)
    return number


@router.delete("/phone-numbers/{number_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_phone_number(
    number_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Stops routing the number here. The number itself stays on the Exotel account. A number
    CallPlus provides (platform_owned) is handed back: the row goes and the number is free to
    assign again."""
    repo = PhoneNumberRepository(db, ctx.tenant_id)
    number = await repo.get(number_id)
    if number.platform_owned:
        await log_audit_event(
            db,
            tenant_id=ctx.tenant_id,
            actor_user_id=ctx.user_id,
            action="phone_number.platform_unassigned",
            resource_type="phone_number",
            resource_id=number.id,
            extra={"e164": number.e164_number, "by_platform_admin": False},
        )
    await repo.delete(number_id)
    await db.commit()
