"""Passenger referral program endpoints (code, overview, validation, activity, rewards)."""
from __future__ import annotations

from fastapi import APIRouter, Query
from sqlalchemy import desc, select

from app.api.deps import CurrentUser, DbSession
from app.models.referral import Referral, ReferralReward
from app.schemas.referral import (
    ReferralActivityOut,
    ReferralOverviewOut,
    ReferralRewardOut,
    ReferralValidateResponse,
)
from app.services import referrals as referral_service

router = APIRouter(prefix="/referrals", tags=["Referrals"])


@router.get(
    "/validate",
    response_model=ReferralValidateResponse,
    summary="Validate a referral code prior to signup",
)
async def validate_code(
    db: DbSession,
    code: str = Query(..., min_length=2, max_length=32),
) -> ReferralValidateResponse:
    valid, ref_code, message = await referral_service.validate_referral_code(db, code)
    first_name = None
    if ref_code is not None and ref_code.user is not None:
        first_name = (ref_code.user.full_name or "").split()[0] or None
    return ReferralValidateResponse(
        valid=valid,
        code=referral_service.normalize_code(code),
        message=message,
        referrer_first_name=first_name,
    )


@router.get(
    "/me",
    response_model=ReferralOverviewOut,
    summary="Get signed-in user's referral code, share link, and live metrics",
)
async def my_referral_overview(db: DbSession, user: CurrentUser) -> ReferralOverviewOut:
    overview = await referral_service.get_user_referral_overview(db, user)
    await db.commit()
    return ReferralOverviewOut(**overview)


@router.get(
    "/me/history",
    response_model=list[ReferralActivityOut],
    summary="List referrals sent by the signed-in user (privacy-safe)",
)
async def my_referral_history(db: DbSession, user: CurrentUser) -> list[ReferralActivityOut]:
    rows = list(
        (
            await db.execute(
                select(Referral)
                .where(Referral.referrer_user_id == user.id)
                .order_by(desc(Referral.attributed_at))
                .limit(100)
            )
        ).unique().scalars().all()
    )
    items: list[ReferralActivityOut] = []
    for row in rows:
        pct = float(row.reward.percentage_snapshot) if row.reward else None
        coupon_code = row.reward.coupon.code if (row.reward and row.reward.coupon) else None
        items.append(
            ReferralActivityOut(
                id=row.id,
                referred_user_display=referral_service.mask_passenger_name(
                    row.referred_user.full_name if row.referred_user else None
                ),
                code_used=row.code_used,
                status=row.status,
                reward_percentage=pct,
                reward_coupon_code=coupon_code,
                attributed_at=row.attributed_at,
                qualified_at=row.qualified_at,
                rewarded_at=row.rewarded_at,
                rejection_reason=row.rejection_reason,
            )
        )
    return items


@router.get(
    "/me/rewards",
    response_model=list[ReferralRewardOut],
    summary="List earned referral reward audit entries",
)
async def my_referral_rewards(db: DbSession, user: CurrentUser) -> list[ReferralRewardOut]:
    rows = list(
        (
            await db.execute(
                select(ReferralReward)
                .where(ReferralReward.referrer_user_id == user.id)
                .order_by(desc(ReferralReward.created_at))
                .limit(100)
            )
        ).unique().scalars().all()
    )
    return [
        ReferralRewardOut(
            id=r.id,
            referral_id=r.referral_id,
            coupon_id=r.coupon_id,
            coupon_code=r.coupon.code if r.coupon else "",
            percentage_snapshot=r.percentage_snapshot,
            max_discount_snapshot_kobo=r.max_discount_snapshot_kobo,
            created_at=r.created_at,
        )
        for r in rows
    ]
