"""Coupon lifecycle management: validation, atomic reservation, redemption, and release."""
from __future__ import annotations

import logging
import uuid
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError, ValidationError
from app.core.logging import log_event
from app.core.timeutil import naira, now_utc
from app.models.booking import Booking, Ticket
from app.models.enums import BookingStatus, CouponRedemptionStatus, CouponStatus
from app.models.referral import Coupon, CouponRedemption
from app.models.trip import Trip
from app.models.user import User

logger = logging.getLogger("ecojindu.coupons")


def normalize_coupon_code(raw: str | None) -> str:
    return (raw or "").strip().upper()


async def expire_stale_coupons(db: AsyncSession, *, user_id: uuid.UUID | None = None) -> int:
    """Mark overdue AVAILABLE coupons as EXPIRED."""
    now = now_utc()
    stmt = select(Coupon).where(
        Coupon.status == CouponStatus.AVAILABLE,
        Coupon.expires_at.is_not(None),
        Coupon.expires_at <= now,
    )
    if user_id is not None:
        stmt = stmt.where(Coupon.user_id == user_id)

    rows = list((await db.execute(stmt)).unique().scalars().all())
    for c in rows:
        c.status = CouponStatus.EXPIRED
    if rows:
        await db.flush()
    return len(rows)


def calculate_coupon_discount(coupon: Coupon, original_amount_kobo: int) -> tuple[int, int]:
    """Return (discount_kobo, final_amount_kobo) with Paystack >=100 kobo safety."""
    if original_amount_kobo <= 0:
        return 0, 0

    pct = Decimal(coupon.discount_percentage)
    raw = int(
        (Decimal(original_amount_kobo) * pct / Decimal(100)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if coupon.max_discount_kobo is not None:
        raw = min(raw, coupon.max_discount_kobo)

    discount_kobo = max(0, min(raw, original_amount_kobo))
    final_amount_kobo = original_amount_kobo - discount_kobo
    # Paystack rejects positive charges below 100 kobo (₦1).
    if 0 < final_amount_kobo < 100 and original_amount_kobo >= 100:
        final_amount_kobo = 100
        discount_kobo = original_amount_kobo - 100
    return discount_kobo, final_amount_kobo


async def validate_coupon_for_booking(
    db: AsyncSession,
    *,
    code: str,
    user: User | None,
    trip: Trip,
    original_amount_kobo: int,
    for_update: bool = False,
) -> Coupon:
    """Validate ownership, status, expiry, service eligibility, and min spend."""
    normalized = normalize_coupon_code(code)
    if not normalized:
        raise ValidationError("Enter a coupon code.")

    if user is None:
        raise ValidationError("Please sign in to your e-Shuttle account to use a referral coupon.")

    stmt = select(Coupon).where(Coupon.code == normalized)
    if for_update:
        stmt = stmt.with_for_update(of=Coupon)

    coupon = (await db.execute(stmt)).unique().scalar_one_or_none()
    if coupon is None:
        raise ValidationError("Coupon code not found.")

    if coupon.user_id != user.id:
        raise ForbiddenError("This coupon belongs to another passenger account.")

    now = now_utc()
    if coupon.expires_at is not None and coupon.expires_at <= now:
        if coupon.status == CouponStatus.AVAILABLE:
            coupon.status = CouponStatus.EXPIRED
            await db.flush()
        raise ValidationError("This coupon has expired.")

    if coupon.status == CouponStatus.RESERVED:
        raise ValidationError("This coupon is already reserved by an active pending booking.")
    if coupon.status == CouponStatus.REDEEMED:
        raise ValidationError("This coupon has already been redeemed.")
    if coupon.status == CouponStatus.EXPIRED:
        raise ValidationError("This coupon has expired.")
    if coupon.status == CouponStatus.REVOKED:
        raise ValidationError("This coupon has been revoked.")
    if coupon.status != CouponStatus.AVAILABLE:
        raise ValidationError("This coupon is not currently available.")

    route = trip.route
    if route is not None and coupon.eligible_service_types:
        if route.service_type not in coupon.eligible_service_types:
            raise ValidationError("This coupon is not eligible for this shuttle service type.")

    if original_amount_kobo < coupon.min_booking_amount_kobo:
        raise ValidationError(
            f"Minimum fare of {naira(coupon.min_booking_amount_kobo)} is required to redeem this coupon."
        )

    return coupon


async def reserve_coupon_for_booking(
    db: AsyncSession,
    *,
    code: str,
    user: User | None,
    trip: Trip,
    booking: Booking,
    original_amount_kobo: int,
) -> tuple[Coupon, CouponRedemption, int, int]:
    """Atomically lock and reserve a coupon for a newly created booking hold."""
    coupon = await validate_coupon_for_booking(
        db,
        code=code,
        user=user,
        trip=trip,
        original_amount_kobo=original_amount_kobo,
        for_update=True,
    )
    discount_kobo, final_amount_kobo = calculate_coupon_discount(coupon, original_amount_kobo)

    coupon.status = CouponStatus.RESERVED
    coupon.reserved_booking_id = booking.id
    coupon.reserved_at = now_utc()

    booking.original_amount_kobo = original_amount_kobo
    booking.discount_kobo = discount_kobo
    booking.coupon_id = coupon.id
    booking.amount_kobo = final_amount_kobo

    redemption = CouponRedemption(
        coupon_id=coupon.id,
        user_id=coupon.user_id,
        booking_id=booking.id,
        original_amount_kobo=original_amount_kobo,
        discount_kobo=discount_kobo,
        final_amount_kobo=final_amount_kobo,
        status=CouponRedemptionStatus.RESERVED,
    )
    db.add(redemption)
    await db.flush()
    log_event(
        logger,
        logging.INFO,
        "coupon reserved",
        coupon_code=coupon.code,
        booking_id=str(booking.id),
        discount_kobo=discount_kobo,
    )
    return coupon, redemption, discount_kobo, final_amount_kobo


async def redeem_coupon_for_booking(
    db: AsyncSession,
    booking: Booking,
    *,
    payment_id: uuid.UUID | None = None,
) -> None:
    """Finalize coupon redemption when booking payment succeeds."""
    if not booking.coupon_id:
        return

    coupon = (
        await db.execute(
            select(Coupon).where(Coupon.id == booking.coupon_id).with_for_update(of=Coupon)
        )
    ).unique().scalar_one_or_none()
    if coupon is not None and coupon.status != CouponStatus.REDEEMED:
        coupon.status = CouponStatus.REDEEMED
        coupon.redeemed_at = now_utc()
        coupon.reserved_booking_id = booking.id

    redemption = (
        await db.execute(
            select(CouponRedemption)
            .where(
                CouponRedemption.booking_id == booking.id,
                CouponRedemption.coupon_id == booking.coupon_id,
            )
            .order_by(CouponRedemption.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if redemption is not None:
        redemption.status = CouponRedemptionStatus.REDEEMED
        if payment_id is not None:
            redemption.payment_id = payment_id

    await db.flush()


async def release_coupon_for_booking(
    db: AsyncSession,
    booking: Booking,
    *,
    restored_from_paid_cancel: bool = False,
) -> None:
    """Release a reserved coupon (hold expiry/payment fail) or restore on pre-boarding cancel."""
    if not booking.coupon_id:
        return

    # Never restore coupons once passenger has boarded or completed trip or was marked no-show.
    if booking.status in {BookingStatus.CHECKED_IN, BookingStatus.COMPLETED, BookingStatus.NO_SHOW}:
        return

    coupon = (
        await db.execute(
            select(Coupon).where(Coupon.id == booking.coupon_id).with_for_update(of=Coupon)
        )
    ).unique().scalar_one_or_none()
    if coupon is None:
        return

    now = now_utc()
    ticket_checked_in_at = (
        await db.execute(select(Ticket.checked_in_at).where(Ticket.booking_id == booking.id))
    ).scalar_one_or_none()
    can_restore = (
        coupon.status == CouponStatus.RESERVED and coupon.reserved_booking_id == booking.id
    ) or (
        restored_from_paid_cancel
        and coupon.status == CouponStatus.REDEEMED
        and coupon.reserved_booking_id == booking.id
        and ticket_checked_in_at is None
    )

    if can_restore:
        if coupon.expires_at is not None and coupon.expires_at <= now:
            coupon.status = CouponStatus.EXPIRED
        else:
            coupon.status = CouponStatus.AVAILABLE
        coupon.reserved_booking_id = None
        coupon.reserved_at = None
        if restored_from_paid_cancel:
            coupon.redeemed_at = None

    redemption = (
        await db.execute(
            select(CouponRedemption)
            .where(
                CouponRedemption.booking_id == booking.id,
                CouponRedemption.coupon_id == booking.coupon_id,
            )
            .order_by(CouponRedemption.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if redemption is not None and redemption.status in {
        CouponRedemptionStatus.RESERVED,
        CouponRedemptionStatus.REDEEMED,
    }:
        redemption.status = (
            CouponRedemptionStatus.RESTORED
            if restored_from_paid_cancel
            else CouponRedemptionStatus.RELEASED
        )

    await db.flush()


async def revoke_coupon(db: AsyncSession, coupon_id: uuid.UUID, reason: str) -> Coupon:
    coupon = (
        await db.execute(select(Coupon).where(Coupon.id == coupon_id))
    ).unique().scalar_one_or_none()
    if coupon is None:
        raise NotFoundError("Coupon not found.")
    coupon.status = CouponStatus.REVOKED
    coupon.revoked_reason = reason
    await db.flush()
    return coupon
