"""Pydantic contracts for referrals, coupons, and referral program settings."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class ReferralValidateResponse(BaseModel):
    valid: bool
    code: str
    message: str | None = None
    referrer_first_name: str | None = None


class ReferralOverviewOut(BaseModel):
    referral_code: str
    referral_link: str
    program_active: bool
    current_reward_percentage: float
    coupon_validity_days: int
    total_referrals: int
    pending_referrals: int
    successful_referrals: int
    coupons_earned: int
    available_coupons: int
    redeemed_coupons: int
    total_discount_saved_kobo: int


class ReferralActivityOut(BaseModel):
    id: uuid.UUID
    referred_user_display: str
    code_used: str
    status: str
    reward_percentage: float | None = None
    reward_coupon_code: str | None = None
    attributed_at: datetime
    qualified_at: datetime | None = None
    rewarded_at: datetime | None = None
    rejection_reason: str | None = None


class ReferralRewardOut(BaseModel):
    id: uuid.UUID
    referral_id: uuid.UUID
    coupon_id: uuid.UUID
    coupon_code: str
    percentage_snapshot: Decimal
    max_discount_snapshot_kobo: int | None = None
    created_at: datetime


class CouponOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    user_id: uuid.UUID
    source_type: str
    referral_id: uuid.UUID | None = None
    discount_type: str
    discount_percentage: Decimal
    max_discount_kobo: int | None = None
    min_booking_amount_kobo: int
    eligible_service_types: list[str]
    status: str
    reserved_booking_id: uuid.UUID | None = None
    reserved_at: datetime | None = None
    redeemed_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_reason: str | None = None
    created_at: datetime


class CouponValidateRequest(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    trip_id: uuid.UUID
    seats: int = Field(default=1, ge=1, le=14)


class CouponValidateResponse(BaseModel):
    valid: bool
    coupon: CouponOut | None = None
    original_amount_kobo: int
    discount_kobo: int
    final_amount_kobo: int
    message: str


class ReferralProgramSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    is_active: bool
    reward_percentage: Decimal
    max_discount_kobo: int | None = None
    min_booking_amount_kobo: int
    coupon_validity_days: int
    max_referrals_per_user: int | None = None
    eligible_service_types: list[str]
    updated_at: datetime


class ReferralProgramSettingsUpdate(BaseModel):
    is_active: bool | None = None
    reward_percentage: Decimal | None = Field(default=None, gt=0, le=100)
    max_discount_kobo: int | None = Field(default=None, ge=100)
    clear_max_discount: bool = False
    min_booking_amount_kobo: int | None = Field(default=None, ge=0)
    coupon_validity_days: int | None = Field(default=None, ge=1, le=3650)
    max_referrals_per_user: int | None = Field(default=None, ge=1)
    clear_max_referrals: bool = False
    eligible_service_types: list[str] | None = None


class AdminReferralRowOut(BaseModel):
    id: uuid.UUID
    referrer_user_id: uuid.UUID
    referrer_name: str
    referrer_phone: str
    referred_user_id: uuid.UUID
    referred_name: str
    referred_phone: str
    code_used: str
    status: str
    qualifying_booking_id: uuid.UUID | None = None
    qualifying_booking_ref: str | None = None
    reward_coupon_code: str | None = None
    reward_percentage: Decimal | None = None
    rejection_reason: str | None = None
    suspicious_flag: bool = False
    suspicious_reason: str | None = None
    attributed_at: datetime
    qualified_at: datetime | None = None
    rewarded_at: datetime | None = None


class RevokeActionRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)
