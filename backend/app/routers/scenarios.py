import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_, select

from app.deps import DB, SessionId
from app.metrics import SCENARIOS_CREATED
from app.models import Scenario, ScenarioUpdate
from app.schemas import (
    DraftRequest,
    ScenarioDraft,
    ScenarioIn,
    ScenarioOut,
    ScenarioUpdateOut,
)
from app.services import builder
from app.services.limits import limit_ai

router = APIRouter(prefix="/api/scenarios", tags=["scenarios"])


async def get_owned_scenario(db: DB, scenario_id: uuid.UUID, session_id: uuid.UUID) -> Scenario:
    scenario = await db.scalar(
        select(Scenario).where(Scenario.id == scenario_id, Scenario.owner_session_id == session_id)
    )
    if scenario is None:
        raise HTTPException(status_code=404, detail="scenario not found")
    return scenario


async def get_readable_scenario(db: DB, scenario_id: uuid.UUID, session_id: uuid.UUID) -> Scenario:
    """Owned scenarios plus shared library/living scenarios — for reading and playing.
    Living scenarios are admin-curated, so they are public even off-library."""
    scenario = await db.scalar(
        select(Scenario).where(
            Scenario.id == scenario_id,
            or_(
                Scenario.owner_session_id == session_id,
                Scenario.is_library,
                Scenario.is_living,
            ),
        )
    )
    if scenario is None:
        raise HTTPException(status_code=404, detail="scenario not found")
    return scenario


@router.post("/draft", response_model=ScenarioDraft, dependencies=[Depends(limit_ai)])
async def draft_scenario(body: DraftRequest, db: DB, session_id: SessionId) -> ScenarioDraft:
    return await builder.draft_scenario(db, body.concept)


@router.post("", response_model=ScenarioOut, status_code=201)
async def create_scenario(body: ScenarioIn, db: DB, session_id: SessionId) -> Scenario:
    scenario = Scenario(
        owner_session_id=session_id,
        **body.model_dump(exclude={"roles", "npcs"}),
        roles=[r.model_dump() for r in body.roles],
        npcs=[n.model_dump() for n in body.npcs],
    )
    db.add(scenario)
    await db.commit()
    SCENARIOS_CREATED.inc()
    return scenario


@router.get("", response_model=list[ScenarioOut])
async def list_scenarios(db: DB, session_id: SessionId) -> list[Scenario]:
    result = await db.scalars(
        select(Scenario)
        .where(Scenario.owner_session_id == session_id)
        .order_by(Scenario.created_at.desc())
    )
    return list(result)


# declared before /{scenario_id} so "library" isn't parsed as a scenario id
@router.get("/library", response_model=list[ScenarioOut])
async def list_library(db: DB, session_id: SessionId) -> list[Scenario]:
    result = await db.scalars(
        select(Scenario).where(Scenario.is_library).order_by(Scenario.category, Scenario.title)
    )
    return list(result)


@router.get("/{scenario_id}", response_model=ScenarioOut)
async def get_scenario(scenario_id: uuid.UUID, db: DB, session_id: SessionId) -> Scenario:
    return await get_readable_scenario(db, scenario_id, session_id)


@router.get("/{scenario_id}/updates", response_model=list[ScenarioUpdateOut])
async def list_scenario_updates(
    scenario_id: uuid.UUID, db: DB, session_id: SessionId
) -> list[ScenarioUpdate]:
    """The player-facing situation log: published updates only, newest first."""
    await get_readable_scenario(db, scenario_id, session_id)
    result = await db.scalars(
        select(ScenarioUpdate)
        .where(ScenarioUpdate.scenario_id == scenario_id, ScenarioUpdate.status == "published")
        .order_by(ScenarioUpdate.created_at.desc())
    )
    return list(result)


@router.put("/{scenario_id}", response_model=ScenarioOut)
async def update_scenario(
    scenario_id: uuid.UUID, body: ScenarioIn, db: DB, session_id: SessionId
) -> Scenario:
    scenario = await get_owned_scenario(db, scenario_id, session_id)
    for field, value in body.model_dump(exclude={"roles", "npcs"}).items():
        setattr(scenario, field, value)
    scenario.roles = [r.model_dump() for r in body.roles]
    scenario.npcs = [n.model_dump() for n in body.npcs]
    await db.commit()
    # updated_at is server-generated on UPDATE and expires on commit
    await db.refresh(scenario)
    return scenario


@router.delete("/{scenario_id}", status_code=204)
async def delete_scenario(scenario_id: uuid.UUID, db: DB, session_id: SessionId) -> None:
    scenario = await get_owned_scenario(db, scenario_id, session_id)
    await db.delete(scenario)
    await db.commit()
