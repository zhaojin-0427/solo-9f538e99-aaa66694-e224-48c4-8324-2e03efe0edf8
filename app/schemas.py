"""请求/响应模型，重量一律正整数克。"""

from __future__ import annotations

from pydantic import BaseModel, Field


# ---------- 请求 ----------


class HouseholdSeed(BaseModel):
    household_no: int = Field(gt=0, description="户号（正整数）")
    net_seed_g: int = Field(gt=0, description="该户净籽重，单位克，正整数")


class OpenBatchRequest(BaseModel):
    households: list[HouseholdSeed] = Field(
        min_length=1, description="各户净籽重，户号不得重复"
    )


class BarrelRequest(BaseModel):
    barrel_no: int = Field(gt=0, description="桶号，同一桶只入账一次")
    net_oil_g: int = Field(gt=0, description="本桶滤好的净油重量，单位克")


class CreateSlipRequest(BaseModel):
    household_no: int = Field(gt=0, description="领油户号")
    reserved_g: int = Field(gt=0, description="预留油重（待回报），单位克")


class ReportSlipRequest(BaseModel):
    slip_no: int = Field(gt=0, description="领单号")
    actual_g: int = Field(
        ge=0,
        description="实领油重，单位克；0 表示农户未取油，领单办结并全额退回预留",
    )


class CloseBatchRequest(BaseModel):
    force: bool = Field(
        default=False,
        description="true=保留待回报领单的预留也先封账；false（默认）有待办则退回",
    )


# ---------- 响应 ----------


class HouseholdView(BaseModel):
    household_no: int
    net_seed_g: int
    floor_g: int = Field(description="封账前按比例向下取整的份额")
    final_bonus_g: int = Field(description="封账时补的整克余数，未封账为 0")
    entitlement_g: int = Field(description="当前应得份额（封账前=floor，封账后=floor+补克）")
    taken_g: int = Field(description="已实领")
    reserved_g: int = Field(description="待回报领单占用的预留")
    available_g: int = Field(description="当前可领量")


class SlipView(BaseModel):
    slip_no: int
    household_no: int
    reserved_g: int
    actual_g: int | None
    status: str
    created_at: str
    reported_at: str | None


class BatchStatus(BaseModel):
    batch_id: int
    status: str
    total_seed_g: int
    total_oil_g: int
    created_at: str
    closed_at: str | None
    pending_slips: list[int]
    households: list[HouseholdView]
    slips: list[SlipView]


class OpenBatchResponse(BaseModel):
    batch_id: int
    status: str
    total_seed_g: int
    households: list[HouseholdView]


class BarrelResponse(BaseModel):
    barrel_no: int
    net_oil_g: int
    total_oil_g: int
    status: BatchStatus


class CreateSlipResponse(BaseModel):
    slip_no: int
    household_no: int
    reserved_g: int
    status: str
    available_g_after: int
    batch_status: BatchStatus


class ReportSlipResponse(BaseModel):
    slip_no: int
    household_no: int
    reserved_g: int
    actual_g: int = Field(description="实领克数；0 表示未取油，整单预留全额退回")
    returned_g: int = Field(description="少领退回可领量的克数（报 0 时为全部预留）")
    replayed: bool = Field(description="true=同单同重量重报，直接回放原结果")
    available_g_after: int
    batch_status: BatchStatus


class BonusHousehold(BaseModel):
    household_no: int
    bonus_g: int = Field(description="封账补的整克数")


class CloseBatchResponse(BaseModel):
    status: str
    bonus_total_g: int
    bonuses: list[BonusHousehold]
    kept_pending_slips: list[int]
    batch_status: BatchStatus


class ErrorResponse(BaseModel):
    detail: str
