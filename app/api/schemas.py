"""Tolerant Pydantic schemas for TPO API responses."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CompanyRecord(BaseModel):
    """Single company record returned in `company_list`.

    Uses `extra="allow"` so unknown/new fields from the portal never break parsing.
    """

    model_config = ConfigDict(extra="allow")

    id: int
    company: str | None = None
    company_code: str | None = None
    academicyear: str | None = None
    placementtype: str | None = None
    minPackage: float | None = None
    maxPackage: float | None = None
    regStartdate: str | None = None
    regEnddate: str | None = None
    regStarttime: str | None = None
    regEndtime: str | None = None
    regStartdatenew: str | None = None
    regEnddatenew: str | None = None
    isactive: bool | None = None
    tpoprogram: list[Any] | None = Field(default=None)
    programnew: list[Any] | None = Field(default=None)
    organization: list[Any] | None = Field(default=None)


class CompanyListResponse(BaseModel):
    """Top-level response from `POST /TPOCompanyScheduling/newscheduledscopanies`."""

    model_config = ConfigDict(extra="allow")

    status: str
    company_list: list[CompanyRecord]

