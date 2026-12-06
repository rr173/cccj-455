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
    operator: str | None = Field(default="courier-app", max_length=64)


class ReturnIn(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=500)
    operator: str | None = Field(default="counter-01", max_length=64)
