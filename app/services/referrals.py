"""Referral attribution, unique code issuance, and ride-completion reward engine."""
from __future__ import annotations

import logging
import re
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import log_event
from app.core.timeutil import now_utc
from app.models.booking import Booking
from app.models.enums import (
    BookingStatus,
    CouponRedemptionStatus,
    CouponSourceType,
    CouponStatus,
    DiscountType,
    PaymentStatus,
    ReferralStatus,
    ServiceType,
)
from app.models.payment import Payment
from app.models.referral import (
    Coupon,
    CouponRedemption,
    Referral,
    ReferralCode,
    ReferralProgramSettings,
    ReferralReward,
)
from app.models.trip import Trip
from app.models.user import User

logger = logging.getLogger("ecojindu.referrals")

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def normalize_code(raw: str | None) -> str:
    return (raw or "").strip().upper()


def build_referral_link(code: str) -> str:
    base = settings.WEB_BASE_URL.rstrip("/")
    return f"{base}/auth/register?ref={code}"


async def get_or_create_program_settings(db: AsyncSession) -> ReferralProgramSettings:
    """Return the singleton referral configuration row, creating defaults if absent."""
    row = (
        await db.execute(
            select(ReferralProgramSettings).order_by(ReferralProgramSettings.created_at.asc()).limit(1)
        )
    ).scalar_one_or_none()
    if row is not None:
        return row

    row = ReferralProgramSettings(
        is_active=True,
        reward_percentage=Decimal("10.00"),
        max_discount_kobo=None,
        min_booking_amount_kobo=0,
        coupon_validity_days=90,
        max_referrals_per_user=None,
        eligible_service_types=[ServiceType.AIRPORT],
    )
    db.add(row)
    await db.flush()
    return row


async def update_program_settings(
    db: AsyncSession,
    *,
    admin_user: User,
    is_active: bool | None = None,
    reward_percentage: Decimal | None = None,
    max_discount_kobo: int | None = None,
    clear_max_discount: bool = False,
    min_booking_amount_kobo: int | None = None,
    coupon_validity_days: int | None = None,
    max_referrals_per_user: int | None = None,
    clear_max_referrals: bool = False,
    eligible_service_types: list[str] | None = None,
) -> ReferralProgramSettings:
    """Update configurable referral program rules for future referrals/rewards."""
    cfg = await get_or_create_program_settings(db)
    if is_active is not None:
        cfg.is_active = is_active
    if reward_percentage is not None:
        if reward_percentage <= 0 or reward_percentage > 100:
            raise ValidationError("reward_percentage must be between 0.01 and 100.")
        cfg.reward_percentage = reward_percentage
    if clear_max_discount:
        cfg.max_discount_kobo = None
    elif max_discount_kobo is not None:
        if max_discount_kobo < 100:
            raise ValidationError("max_discount_kobo must be at least 100 kobo (₦1).")
        cfg.max_discount_kobo = max_discount_kobo
    if min_booking_amount_kobo is not None:
        if min_booking_amount_kobo < 0:
            raise ValidationError("min_booking_amount_kobo cannot be negative.")
        cfg.min_booking_amount_kobo = min_booking_amount_kobo
    if coupon_validity_days is not None:
        if coupon_validity_days < 1 or coupon_validity_days > 3650:
            raise ValidationError("coupon_validity_days must be between 1 and 3650.")
        cfg.coupon_validity_days = coupon_validity_days
    if clear_max_referrals:
        cfg.max_referrals_per_user = None
    elif max_referrals_per_user is not None:
        if max_referrals_per_user < 1:
            raise ValidationError("max_referrals_per_user must be at least 1.")
        cfg.max_referrals_per_user = max_referrals_per_user
    if eligible_service_types is not None:
        valid_services = {s.value for s in ServiceType}
        cleaned = [s for s in eligible_service_types if s in valid_services]
        if not cleaned:
            raise ValidationError("At least one valid eligible service type is required.")
        cfg.eligible_service_types = cleaned

    cfg.updated_by_user_id = admin_user.id
    await db.flush()
    return cfg


def _candidate_referral_code(full_name: str | None) -> str:
    letters = re.sub(r"[^A-Z]", "", (full_name or "").upper())[:3].ljust(3, "E")
    suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    return f"ES-{letters}{suffix}"


def _candidate_coupon_code() -> str:
    suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(7))
    return f"ESR-{suffix}"


async def get_or_create_referral_code(db: AsyncSession, user: User) -> ReferralCode:
    """Return the user's unique referral code, generating one once if needed."""
    existing = (
        await db.execute(select(ReferralCode).where(ReferralCode.user_id == user.id))
    ).unique().scalar_one_or_none()
    if existing is not None:
        return existing

    for _ in range(12):
        code = _candidate_referral_code(user.full_name)
        clash = (
            await db.execute(select(ReferralCode.id).where(ReferralCode.code == code))
        ).scalar_one_or_none()
        if clash is None:
            record = ReferralCode(user_id=user.id, code=code, is_active=True)
            db.add(record)
            await db.flush()
            return record

    raise RuntimeError("Failed to generate a unique referral code.")


async def _generate_unique_coupon_code(db: AsyncSession) -> str:
    for _ in range(15):
        code = _candidate_coupon_code()
        clash = (
            await db.execute(select(Coupon.id).where(Coupon.code == code))
        ).scalar_one_or_none()
        if clash is None:
            return code
    raise RuntimeError("Failed to generate a unique coupon code.")


async def validate_referral_code(
    db: AsyncSession, code: str
) -> tuple[bool, ReferralCode | None, str | None]:
    """Validate whether a referral code can currently be used at signup."""
    normalized = normalize_code(code)
    if not normalized:
        return False, None, "Enter a referral code."

    cfg = await get_or_create_program_settings(db)
    if not cfg.is_active:
        return False, None, "The referral program is currently paused."

    ref_code = (
        await db.execute(
            select(ReferralCode).where(
                ReferralCode.code == normalized, ReferralCode.is_active.is_(True)
            )
        )
    ).unique().scalar_one_or_none()
    if ref_code is None:
        return False, None, "Referral code not found or inactive."

    referrer_first = (ref_code.user.full_name or "an e-Shuttle rider").split()[0]
    return True, ref_code, f"Invited by {referrer_first}"


async def attribute_referral(
    db: AsyncSession,
    *,
    new_user: User,
    referral_code_str: str | None,
    had_prior_bookings: bool = False,
) -> Referral | None:
    """Attach referral attribution during new passenger registration."""
    normalized = normalize_code(referral_code_str)
    if not normalized:
        return None

    cfg = await get_or_create_program_settings(db)
    if not cfg.is_active:
        raise ValidationError("The referral program is currently paused and cannot accept referral codes.")

    existing_attr = (
        await db.execute(select(Referral.id).where(Referral.referred_user_id == new_user.id))
    ).scalar_one_or_none()
    if existing_attr is not None:
        raise ValidationError("This account already has a referral attribution.")

    if had_prior_bookings:
        raise ValidationError("Referral codes can only be applied by new customers with no prior rides.")

    ref_code = (
        await db.execute(
            select(ReferralCode).where(
                ReferralCode.code == normalized, ReferralCode.is_active.is_(True)
            )
        )
    ).unique().scalar_one_or_none()
    if ref_code is None:
        raise ValidationError("Invalid or inactive referral code.")

    if ref_code.user_id == new_user.id:
        raise ValidationError("Self-referrals are not permitted.")

    referrer = ref_code.user
    if referrer.phone and new_user.phone and referrer.phone == new_user.phone:
        raise ValidationError("Self-referrals using the same phone number are not permitted.")
    if (
        referrer.email
        and new_user.email
        and referrer.email.strip().lower() == new_user.email.strip().lower()
    ):
        raise ValidationError("Self-referrals using the same email address are not permitted.")

    # Check high signup velocity as an audit signal without blocking legitimate users.
    recent_cutoff = now_utc() - timedelta(hours=1)
    recent_count = int(
        (
            await db.execute(
                select(func.count(Referral.id)).where(
                    Referral.referrer_user_id == ref_code.user_id,
                    Referral.attributed_at >= recent_cutoff,
                )
            )
        ).scalar_one()
    )
    suspicious_flag = recent_count >= 10
    suspicious_reason = "Unusually high referral velocity within 1 hour" if suspicious_flag else None

    referral = Referral(
        referrer_user_id=ref_code.user_id,
        referred_user_id=new_user.id,
        referral_code_id=ref_code.id,
        code_used=ref_code.code,
        status=ReferralStatus.PENDING,
        suspicious_flag=suspicious_flag,
        suspicious_reason=suspicious_reason,
        attributed_at=now_utc(),
    )
    db.add(referral)
    await db.flush()
    log_event(
        logger,
        logging.INFO,
        "referral attributed",
        referral_id=str(referral.id),
        referrer_id=str(ref_code.user_id),
        referred_id=str(new_user.id),
        code=ref_code.code,
    )
    return referral


async def process_referral_reward_for_booking(
    db: AsyncSession, booking: Booking
) -> ReferralReward | None:
    """Evaluate and atomically issue the referrer's reward coupon upon completed ride.

    Idempotent & concurrency-safe: acquires a row lock on the referred passenger's
    Referral record so concurrent completion hooks can never issue duplicate rewards.
    """
    if booking.status != BookingStatus.COMPLETED or not booking.user_id:
        return None

    # Ignore cancelled/refunded payments.
    refunded_payment = (
        await db.execute(
            select(Payment.id).where(
                Payment.booking_id == booking.id,
                Payment.status == PaymentStatus.REFUNDED,
            )
        )
    ).scalar_one_or_none()
    if refunded_payment is not None:
        return None

    # Lock referral row for this referred passenger.
    referral = (
        await db.execute(
            select(Referral)
            .where(Referral.referred_user_id == booking.user_id)
            .with_for_update(of=Referral)
        )
    ).unique().scalar_one_or_none()
    if referral is None or referral.status != ReferralStatus.PENDING or referral.qualifying_booking_id is not None:
        return None

    # Self-referral hard invariant.
    if referral.referrer_user_id == booking.user_id:
        referral.status = ReferralStatus.REJECTED
        referral.rejection_reason = "Self-referral is ineligible for reward."
        referral.qualified_at = now_utc()
        await db.flush()
        return None

    cfg = await get_or_create_program_settings(db)
    if not cfg.is_active:
        log_event(logger, logging.INFO, "referral reward skipped: program inactive", booking_id=str(booking.id))
        return None

    # Load trip + route to verify eligible service type.
    trip = booking.trip
    if trip is None:
        trip = (await db.execute(select(Trip).where(Trip.id == booking.trip_id))).unique().scalar_one_or_none()
    if trip is None or trip.route is None:
        return None

    if cfg.eligible_service_types and trip.route.service_type not in cfg.eligible_service_types:
        return None

    # Enforce per-referrer cap if configured.
    if cfg.max_referrals_per_user is not None:
        rewarded_count = int(
            (
                await db.execute(
                    select(func.count(Referral.id)).where(
                        Referral.referrer_user_id == referral.referrer_user_id,
                        Referral.status == ReferralStatus.REWARDED,
                    )
                )
            ).scalar_one()
        )
        if rewarded_count >= cfg.max_referrals_per_user:
            referral.status = ReferralStatus.REJECTED
            referral.rejection_reason = "Referrer reached maximum rewarded referrals limit."
            referral.qualified_at = now_utc()
            await db.flush()
            return None

    now = now_utc()
    coupon_code = await _generate_unique_coupon_code(db)
    pct_snapshot = Decimal(cfg.reward_percentage)
    expires_at = now + timedelta(days=cfg.coupon_validity_days)

    coupon = Coupon(
        code=coupon_code,
        user_id=referral.referrer_user_id,
        source_type=CouponSourceType.REFERRAL,
        referral_id=referral.id,
        discount_type=DiscountType.PERCENTAGE,
        discount_percentage=pct_snapshot,
        max_discount_kobo=cfg.max_discount_kobo,
        min_booking_amount_kobo=cfg.min_booking_amount_kobo,
        eligible_service_types=list(cfg.eligible_service_types or [ServiceType.AIRPORT]),
        status=CouponStatus.AVAILABLE,
        expires_at=expires_at,
    )
    db.add(coupon)
    await db.flush()

    reward = ReferralReward(
        referral_id=referral.id,
        referrer_user_id=referral.referrer_user_id,
        referred_user_id=referral.referred_user_id,
        booking_id=booking.id,
        coupon_id=coupon.id,
        percentage_snapshot=pct_snapshot,
        max_discount_snapshot_kobo=cfg.max_discount_kobo,
        created_at=now,
    )
    db.add(reward)

    referral.status = ReferralStatus.REWARDED
    referral.qualifying_booking_id = booking.id
    referral.qualified_at = now
    referral.rewarded_at = now
    await db.flush()

    from app.services import notifications

    await notifications.send_referral_reward_notification(db, referral.referrer, coupon)
    log_event(
        logger,
        logging.INFO,
        "referral reward coupon issued",
        referral_id=str(referral.id),
        coupon_code=coupon.code,
        referrer_id=str(referral.referrer_user_id),
        booking_id=str(booking.id),
    )
    return reward


def mask_passenger_name(full_name: str | None) -> str:
    """Return privacy-safe display name (e.g. 'Chidi O.') for referrer dashboards."""
    parts = [p for p in (full_name or "").strip().split() if p]
    if not parts:
        return "Invited passenger"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0].upper()}."


async def get_user_referral_overview(db: AsyncSession, user: User) -> dict:
    """Compute live referral stats, active program summary, and referral link for a user."""
    cfg = await get_or_create_program_settings(db)
    code_row = await get_or_create_referral_code(db, user)

    # Lazily expire stale available coupons for accurate counts.
    from app.services.coupons import expire_stale_coupons

    await expire_stale_coupons(db, user_id=user.id)

    total_referrals = int(
        (
            await db.execute(
                select(func.count(Referral.id)).where(Referral.referrer_user_id == user.id)
            )
        ).scalar_one()
    )
    pending_referrals = int(
        (
            await db.execute(
                select(func.count(Referral.id)).where(
                    Referral.referrer_user_id == user.id,
                    Referral.status == ReferralStatus.PENDING,
                )
            )
        ).scalar_one()
    )
    successful_referrals = int(
        (
            await db.execute(
                select(func.count(Referral.id)).where(
                    Referral.referrer_user_id == user.id,
                    Referral.status == ReferralStatus.REWARDED,
                )
            )
        ).scalar_one()
    )
    coupons_earned = int(
        (
            await db.execute(select(func.count(Coupon.id)).where(Coupon.user_id == user.id))
        ).scalar_one()
    )
    available_coupons = int(
        (
            await db.execute(
                select(func.count(Coupon.id)).where(
                    Coupon.user_id == user.id,
                    Coupon.status == CouponStatus.AVAILABLE,
                )
            )
        ).scalar_one()
    )
    redeemed_coupons = int(
        (
            await db.execute(
                select(func.count(Coupon.id)).where(
                    Coupon.user_id == user.id,
                    Coupon.status == CouponStatus.REDEEMED,
                )
            )
        ).scalar_one()
    )
    total_discount_saved_kobo = int(
        (
            await db.execute(
                select(func.coalesce(func.sum(CouponRedemption.discount_kobo), 0)).where(
                    CouponRedemption.user_id == user.id,
                    CouponRedemption.status == CouponRedemptionStatus.REDEEMED,
                )
            )
        ).scalar_one()
    )

    return {
        "referral_code": code_row.code,
        "referral_link": build_referral_link(code_row.code),
        "program_active": cfg.is_active,
        "current_reward_percentage": float(cfg.reward_percentage),
        "coupon_validity_days": cfg.coupon_validity_days,
        "total_referrals": total_referrals,
        "pending_referrals": pending_referrals,
        "successful_referrals": successful_referrals,
        "coupons_earned": coupons_earned,
        "available_coupons": available_coupons,
        "redeemed_coupons": redeemed_coupons,
        "total_discount_saved_kobo": total_discount_saved_kobo,
    }


async def revoke_referral(
    db: AsyncSession, referral_id: uuid.UUID, reason: str
) -> Referral:
    referral = (
        await db.execute(select(Referral).where(Referral.id == referral_id))
    ).unique().scalar_one_or_none()
    if referral is None:
        raise NotFoundError("Referral record not found.")

    if referral.status == ReferralStatus.REVOKED:
        return referral

    referral.status = ReferralStatus.REVOKED
    referral.rejection_reason = reason
    if referral.reward is not None and referral.reward.coupon is not None:
        c = referral.reward.coupon
        if c.status == CouponStatus.AVAILABLE:
            c.status = CouponStatus.REVOKED
            c.revoked_reason = reason
    await db.flush()
    return referral
