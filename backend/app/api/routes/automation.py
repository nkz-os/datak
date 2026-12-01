import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, OperatorUser
from app.core.rule_expression import RuleExpressionError, validate
from app.drivers.modbus_bus import row_refuses_writes
from app.models.sensor import Sensor
from app.services.automation import AutomationRule, automation_engine
from app.services.orchestrator import orchestrator

router = APIRouter(prefix="/automation", tags=["Automation"])

class RuleCreate(BaseModel):
    name: str
    condition: str
    target_sensor_id: int
    target_value: float
    target_formula: str | None = None
    cooldown_s: int = 5

    @field_validator("condition", "target_formula")
    @classmethod
    def _rule_language(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            validate(value)
        except RuleExpressionError as e:
            raise ValueError(str(e)) from e
        return value

class RuleResponse(BaseModel):
    id: str
    name: str
    condition: str
    target_sensor_id: int
    target_value: float
    target_formula: str | None
    cooldown_s: int
    last_triggered: float

@router.get("/rules", response_model=list[RuleResponse])
async def get_rules(_user: CurrentUser) -> list[RuleResponse]:
    """Get all automation rules."""
    return [
        RuleResponse(
            id=r.id,
            name=r.name,
            condition=r.condition,
            target_sensor_id=r.target_sensor_id,
            target_value=r.target_value,
            target_formula=r.target_formula,
            cooldown_s=r.cooldown_s,
            last_triggered=r.last_triggered
        )
        for r in automation_engine._rules.values()
    ]

@router.post("/rules", response_model=RuleResponse)
async def create_rule(rule: RuleCreate, _user: OperatorUser, db: DbSession) -> RuleResponse:
    """Create a new automation rule (refused when its target can never be written)."""
    # Two views of the same fact: the stored sensor row (works for inactive
    # sensors) and the running driver (also sees a bus locked by a neighbour).
    row = await db.execute(select(Sensor).where(Sensor.id == rule.target_sensor_id))
    target = row.scalar_one_or_none()
    if orchestrator.is_read_only(rule.target_sensor_id) or (
        target is not None and row_refuses_writes(target.protocol, target.connection_params)
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Target sensor {rule.target_sensor_id} is read-only; "
            "an automation rule cannot write to it",
        )
    rule_id = str(uuid.uuid4())
    new_rule = AutomationRule(
        rule_id=rule_id,
        name=rule.name,
        condition=rule.condition,
        target_sensor_id=rule.target_sensor_id,
        target_value=rule.target_value,
        target_formula=rule.target_formula,
        cooldown_s=rule.cooldown_s
    )
    automation_engine.add_rule(new_rule)

    return RuleResponse(
        id=new_rule.id,
        name=new_rule.name,
        condition=new_rule.condition,
        target_sensor_id=new_rule.target_sensor_id,
        target_value=new_rule.target_value,
        target_formula=new_rule.target_formula,
        cooldown_s=new_rule.cooldown_s,
        last_triggered=new_rule.last_triggered
    )

@router.delete("/rules/{rule_id}")
async def delete_rule(rule_id: str, _user: OperatorUser) -> dict:
    """Delete an automation rule."""
    if rule_id in automation_engine._rules:
        del automation_engine._rules[rule_id]
        return {"message": "Rule deleted"}
    raise HTTPException(status_code=404, detail="Rule not found")
