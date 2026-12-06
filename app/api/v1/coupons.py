"""Passenger coupon wallet & checkout validation endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Query
from sqlalchemy import desc, select

from app.api.deps import CurrentUser, DbSession, OptionalUser
from app.core.errors import AppError
from app.models.referral import Coupon
from app.schemas.referral import CouponOut, CouponValidateRequest, CouponValidateResponse
from app.services import coupons as coupon_service
from app.services.trips import get_trip_or_404

router = APIRouter(prefix="/coupons", tags=["Coupons"])


@router.get(
    "/me",
    response_model=list[CouponOut],
    summary="List signed-in passenger's discount coupons",
)
async def my_coupons(
    db: DbSession,
    user: CurrentUser,
    status: str | None = Query(None, description="Optional status filter"),
) -> list[CouponOut]:
    await coupon_service.expire_stale_coupons(db, user_id=user.id)
    stmt = select(Coupon).where(Coupon.user_id == user.id)
    if status:
        stmt = stmt.where(Coupon.status == status)
    stmt = stmt.order_by(desc(Coupon.created_at)).limit(100)
    rows = list((await db.execute(stmt)).unique().scalars().all())
    await db.commit()
    return [CouponOut.model_validate(c) for c in rows]


@router.post(
    "/validate",
    response_model=CouponValidateResponse,
    summary="Preview discount calculation and validate coupon eligibility at checkout",
)
async def validate_coupon(
    payload: CouponValidateRequest,
    db: DbSession,
    user: OptionalUser,
) -> CouponValidateResponse:
    trip = await get_trip_or_404(db, payload.trip_id)
    original_amount_kobo = trip.fare_kobo * payload.seats

    try:
        coupon = await coupon_service.validate_coupon_for_booking(
            db,
            code=payload.code,
            user=user,
            trip=trip,
            original_amount_kobo=original_amount_kobo,
        )
    except AppError as exc:
        await db.commit()
        return CouponValidateResponse(
            valid=False,
            coupon=None,
            original_amount_kobo=original_amount_kobo,
            discount_kobo=0,
            final_amount_kobo=original_amount_kobo,
            message=exc.message,
        )

    discount_kobo, final_amount_kobo = coupon_service.calculate_coupon_discount(
        coupon, original_amount_kobo
    )
    pct_str = f"{float(coupon.discount_percentage):g}%"
    return CouponValidateResponse(
        valid=True,
        coupon=CouponOut.model_validate(coupon),
        original_amount_kobo=original_amount_kobo,
        discount_kobo=discount_kobo,
        final_amount_kobo=final_amount_kobo,
        message=f"Coupon applied ({pct_str} discount).",
    )
