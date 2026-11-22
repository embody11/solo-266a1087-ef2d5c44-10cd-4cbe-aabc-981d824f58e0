"""登记请求的结构校验（重量为正整数克、工序投入产出平衡等）。"""
from typing import Annotated, List, Literal, Union

from pydantic import (AliasChoices, BaseModel, Field, StringConstraints,
                      field_validator, model_validator)

BatchNo = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Grams = Annotated[int, Field(gt=0, description="重量，正整数克")]
# 原发货单既可填发货 id，也可填原发货批号
ShipmentRef = Union[int, str]

_SHIPMENT_ALIASES = ("shipment_id", "shipment", "original_shipment_id",
                     "original_shipment", "shipment_no", "original_shipment_no",
                     "original_shipment_number", "original_shipment_batch",
                     "shipment_batch", "source_shipment", "source_shipment_id",
                     "from_shipment", "original_batch")
_BATCH_ALIASES = ("batch", "new_batch", "return_batch", "returned_batch",
                  "new_batch_no", "return_batch_no", "returned_batch_no",
                  "batch_no")
_WEIGHT_ALIASES = ("weight", "returned_weight", "return_weight", "returned_grams",
                   "return_grams", "weight_grams", "returned_weight_grams", "grams")
_RETURN_TYPE_ALIASES = {"return", "returns", "returned", "return_shipment",
                        "shipment_return", "returned_shipment"}


def _check_shipment_ref(value):
    if isinstance(value, int):
        if value <= 0:
            raise ValueError("原发货单号须为正整数")
    elif not value.strip():
        raise ValueError("原发货单号不能为空")
    return value


class BatchWeight(BaseModel):
    batch: BatchNo
    weight: Grams


class IncomingDoc(BaseModel):
    """进料批登记：确立批号的来源为进料。"""
    type: Literal["incoming"]
    batch: BatchNo
    weight: Grams


class ProcessDoc(BaseModel):
    """工序单：整批投入、整批产出，投入总重须等于产出总重。"""
    type: Literal["process"]
    inputs: List[BatchWeight] = Field(min_length=1)
    outputs: List[BatchWeight] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self):
        ins = [x.batch for x in self.inputs]
        outs = [x.batch for x in self.outputs]
        if len(set(ins)) != len(ins):
            raise ValueError("同一工序的投入批号重复")
        if len(set(outs)) != len(outs):
            raise ValueError("同一工序的产出批号重复")
        if set(ins) & set(outs):
            raise ValueError("同一工序的投入与产出批号不能重叠")
        sum_in = sum(x.weight for x in self.inputs)
        sum_out = sum(x.weight for x in self.outputs)
        if sum_in != sum_out:
            raise ValueError(f"工序投入总重 {sum_in} 克不等于产出总重 {sum_out} 克")
        return self


class ShipmentDoc(BaseModel):
    """整批发货登记：确立批号的去向为发货。"""
    type: Literal["shipment"]
    batch: BatchNo
    weight: Grams


class _ReturnFields(BaseModel):
    """退货单字段：原发货单号、新批号、退回重量。"""
    model_config = {"populate_by_name": True}

    shipment_id: ShipmentRef = Field(
        validation_alias=AliasChoices(*_SHIPMENT_ALIASES),
        description="原发货单号（发货 id，也接受原发货批号）",
    )
    batch: BatchNo = Field(
        validation_alias=AliasChoices(*_BATCH_ALIASES),
        description="退回料的新批号",
    )
    weight: Grams = Field(
        validation_alias=AliasChoices(*_WEIGHT_ALIASES),
        description="退回重量，正整数克",
    )

    @field_validator("shipment_id")
    @classmethod
    def _check_shipment_ref(cls, value):
        return _check_shipment_ref(value)


class ReturnDoc(_ReturnFields):
    """退货单：从一张已登记的发货单退回部分料，形成新批号。

    同一发货单可分次退货，累计退回重量不得超过原发货批的称重。
    退回批的来源即该发货单，可继续投料或发货。
    """
    type: Literal["return"]


Document = Annotated[Union[IncomingDoc, ProcessDoc, ShipmentDoc, ReturnDoc],
                     Field(discriminator="type")]


class RegisterRequest(BaseModel):
    """一次登记：可含多张单据，全部校验通过才落库，否则整次不生效。"""
    documents: List[Document] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _normalize_return_types(cls, data):
        if not isinstance(data, dict):
            return data
        docs = data.get("documents")
        if isinstance(docs, list):
            for doc in docs:
                if isinstance(doc, dict) and doc.get("type") in _RETURN_TYPE_ALIASES:
                    doc["type"] = "return"
        return data


class ReturnRequest(_ReturnFields):
    """单独登记一张退货单（等价于在 /api/documents 中提交一张 return 单据）。"""

    def as_document(self) -> ReturnDoc:
        return ReturnDoc(type="return", shipment_id=self.shipment_id,
                         batch=self.batch, weight=self.weight)
