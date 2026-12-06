"""HTTP 请求体模型。所有写操作都必须带客户端生成的 ``operation_id``。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class EntryIn(BaseModel):
    entrance_id: str = Field(min_length=1, max_length=64, description="实体入口编号（现场扫码编号）")
    house_number: str = Field(min_length=1, max_length=128, description="该版挂在入口上的门牌")


class RemovalIn(BaseModel):
    entrance_id: str = Field(min_length=1, max_length=64)
    # 零个 = 撤除且无接替；一个 = 迁移；多个 = 分拆；
    # 多个旧入口可各自指向同一个 successor（合并）。
    successor_ids: list[str] = Field(default_factory=list)


class PublishIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    operator: str = Field(min_length=1, max_length=64)
    base_version: int = Field(ge=0, description="操作员看到的现行版号；首版为 0")
    note: str | None = Field(default=None, max_length=500)
    entries: list[EntryIn] = Field(min_length=1)
    removals: list[RemovalIn] = Field(default_factory=list)


class IntakeIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    package_no: str = Field(min_length=1, max_length=64, description="虚构件号")
    paper_number: str = Field(min_length=1, max_length=128, description="纸单上门牌原文")
    version: int | None = Field(default=None, ge=1, description="纸单注明的门牌表版本；省略则查入柜时已发布的各版")
    cod_amount_cents: int = Field(
        default=0, ge=0,
        description="固定代收额（整数分，只登记实收现金口径）；省略为零，已有旧件也按零办理",
    )
    operator: str | None = Field(default="counter-01", max_length=64)


class ConfirmIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    entrance_id: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=2, max_length=500, description="独立确认说明（必填留痕）")
    operator: str | None = Field(default="counter-01", max_length=64)


class ClaimIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    courier_id: str = Field(min_length=1, max_length=64, description="送件员编号")
    courier_name: str = Field(min_length=1, max_length=64)
    operator: str | None = Field(default="counter-01", max_length=64)


class SignIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    scanned_entrance_id: str = Field(min_length=1, max_length=64, description="送件员现场扫到的入口编号")
    # 代收件签收时填报的实收现金（整数分），必须等于该件固定代收额；零元件省略。
    cash_collected_cents: int | None = Field(default=None, ge=0)
    # 领件员本人当前的未结班次；代收件必填，零元件不得填写。
    shift_id: str | None = Field(default=None, max_length=64)
    operator: str | None = Field(default="courier-app", max_length=64)


class ReturnIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=500)
    operator: str | None = Field(default="counter-01", max_length=64)


# ---------------------------------------------------------------------------
# 代收现金交班结账
# ---------------------------------------------------------------------------

class ShiftOpenIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    courier_id: str = Field(min_length=1, max_length=64, description="开班的送件员编号")
    courier_name: str = Field(min_length=1, max_length=64)
    operator: str | None = Field(default="counter-01", max_length=64)


class PaymentItemIn(BaseModel):
    voucher_no: str = Field(min_length=1, max_length=64, description="要核销的代收凭据号")
    amount_cents: int = Field(gt=0, description="本笔对该凭据核销的正数金额（整数分），不得超缴")


class PaymentIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    shift_id: str = Field(min_length=1, max_length=64, description="登记本笔缴款的未结班次（必须属于该送件员）")
    total_cents: int = Field(gt=0, description="本笔实际收到的现金总额（整数分）")
    items: list[PaymentItemIn] = Field(min_length=1, description="核销明细：正数、总和等于实收、任一凭据不超缴")
    operator: str | None = Field(default="counter-01", max_length=64)


class ReversalIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    shift_id: str = Field(min_length=1, max_length=64, description="办理冲正的未结班次（必须与原缴款同一送件员）")
    payment_no: str = Field(min_length=1, max_length=64, description="原缴款编号；整笔冲正且只能一次")
    reason: str = Field(min_length=2, max_length=500, description="冲正原因（必填留痕）")
    operator: str | None = Field(default="counter-01", max_length=64)


class ShiftSealIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    # 柜员刚核对过的班次账单校验值；期间新增代收/缴款/冲正会使校验值变化，须重新核对。
    expected_bill_checksum: str = Field(min_length=1, max_length=128)
    operator: str | None = Field(default="counter-01", max_length=64)


# ---------------------------------------------------------------------------
# 预约承诺与派件安排
# ---------------------------------------------------------------------------

class CourierScheduleIn(BaseModel):
    courier_id: str = Field(min_length=1, max_length=64, description="送件员编号")
    courier_name: str = Field(min_length=1, max_length=64)
    start_min: int = Field(ge=0, le=1440, description="出勤起点：当天零点起整数分钟")
    end_min: int = Field(ge=0, le=1440, description="出勤结束：返回不得晚于该分钟；不跨日")
    depart_counter_id: str = Field(min_length=1, max_length=64, description="出发柜台地点节点")
    return_counter_id: str = Field(min_length=1, max_length=64, description="返回柜台地点节点（可与出发不同）")


class TravelLegIn(BaseModel):
    from_node: str = Field(min_length=1, max_length=64, description="起点节点：实体入口或柜台地点")
    to_node: str = Field(min_length=1, max_length=64, description="终点节点；往返可分别登记")
    minutes: int = Field(ge=0, le=100000, description="非负整数分钟路程（有向）")


class ServiceConfigIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    operator: str | None = Field(default="counter-01", max_length=64)
    couriers: list[CourierScheduleIn] = Field(min_length=1, description="该服务日可出勤送件员（每人一段）")
    travels: list[TravelLegIn] = Field(
        default_factory=list,
        description="各实体入口与柜台之间任意两处的有向路程；首张预约受理前可整批调整",
    )


class ReservationCreateIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    operator: str | None = Field(default="counter-01", max_length=64)
    package_no: str = Field(min_length=1, max_length=64)
    service_date: str = Field(min_length=8, max_length=10, description="服务日 YYYY-MM-DD")
    window_start_min: int = Field(ge=0, le=1440, description="居民接受上门范围起点（分钟）")
    window_end_min: int = Field(ge=0, le=1440, description="范围终点；十分钟办理须完整落入")


class ReservationCancelIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=500)
    operator: str | None = Field(default="counter-01", max_length=64)


class ReservationClaimIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    courier_id: str = Field(min_length=1, max_length=64, description="领取人（必须是该服务日登记出勤者）")
    courier_name: str = Field(min_length=1, max_length=64)
    start_min: int = Field(ge=0, le=1440, description="计划中的具体上门起始分钟；固定后不可再改")
    operator: str | None = Field(default="courier-app", max_length=64)
