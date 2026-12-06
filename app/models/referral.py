"""Referral program & discount coupon models."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.enums import (
    CouponRedemptionStatus,
    CouponSourceType,
    CouponStatus,
    DiscountType,
    ReferralStatus,
    ServiceType,
)

if TYPE_CHECKING:
    from app.models.booking import Booking
    from app.models.user import User


class ReferralProgramSettings(Base, TimestampMixin):
    """Administrator-controlled configuration for the E-Shuttle referral program."""

    __tablename__ = "referral_program_settings"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    #: Percentage discount awarded to referrer on completed referral (e.g. 10.00 = 10%).
    reward_percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("10.00"), nullable=False)
    #: Optional maximum discount cap in kobo (NULL means uncapped).
    max_discount_kobo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Minimum eligible booking fare in kobo required to redeem a referral coupon.
    min_booking_amount_kobo: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: Days until an issued coupon expires after reward creation.
    coupon_validity_days: Mapped[int] = mapped_column(Integer, default=90, nullable=False)
    #: Maximum successful referrals permitted per referrer (NULL means unlimited).
    max_referrals_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Eligible service categories (e.g. ["airport"]).
    eligible_service_types: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), default=lambda: [ServiceType.AIRPORT], nullable=False
    )
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class ReferralCode(Base, TimestampMixin):
    """Unique, persistent referral code owned by an E-Shuttle user."""

    __tablename__ = "referral_codes"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    user: Mapped["User"] = relationship(lazy="joined")


class Referral(Base, TimestampMixin):
    """Attribution record linking a referring user to an invited new passenger."""

    __tablename__ = "referrals"
    __table_args__ = (
        Index("ix_referrals_referrer_status", "referrer_user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    referrer_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Unique so one account can NEVER have multiple referrers.
    referred_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    referral_code_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("referral_codes.id", ondelete="SET NULL"), nullable=True
    )
    code_used: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), default=ReferralStatus.PENDING, nullable=False, index=True
    )
    qualifying_booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    suspicious_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    suspicious_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attributed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rewarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    referrer: Mapped["User"] = relationship(foreign_keys=[referrer_user_id], lazy="joined")
    referred_user: Mapped["User"] = relationship(foreign_keys=[referred_user_id], lazy="joined")
    qualifying_booking: Mapped["Booking | None"] = relationship(
        foreign_keys=[qualifying_booking_id], lazy="selectin"
    )
    reward: Mapped["ReferralReward | None"] = relationship(
        back_populates="referral", uselist=False, lazy="selectin"
    )


class Coupon(Base, TimestampMixin):
    """Usable discount coupon owned by a passenger and redeemable at booking checkout."""

    __tablename__ = "coupons"
    __table_args__ = (
        Index("ix_coupons_user_status", "user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_type: Mapped[str] = mapped_column(
        String(24), default=CouponSourceType.REFERRAL, nullable=False
    )
    #: Enforces at most one reward coupon generated per qualifying referral.
    referral_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("referrals.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    discount_type: Mapped[str] = mapped_column(
        String(24), default=DiscountType.PERCENTAGE, nullable=False
    )
    #: Snapshotted at creation so admin setting changes never alter previously issued coupons.
    discount_percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    max_discount_kobo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_booking_amount_kobo: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    eligible_service_types: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), default=lambda: [ServiceType.AIRPORT], nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(24), default=CouponStatus.AVAILABLE, nullable=False, index=True
    )
    reserved_booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True
    )
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(lazy="joined")


class ReferralReward(Base):
    """Immutable financial audit ledger for generated referral coupon rewards."""

    __tablename__ = "referral_rewards"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    referral_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("referrals.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    referrer_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    referred_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bookings.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    coupon_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coupons.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    percentage_snapshot: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    max_discount_snapshot_kobo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    referral: Mapped["Referral"] = relationship(back_populates="reward")
    coupon: Mapped["Coupon"] = relationship(lazy="joined")


class CouponRedemption(Base, TimestampMixin):
    """Redemption transaction ledger tying a coupon, booking, and discounted payment together."""

    __tablename__ = "coupon_redemptions"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    coupon_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coupons.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payments.id", ondelete="SET NULL"), nullable=True
    )
    original_amount_kobo: Mapped[int] = mapped_column(Integer, nullable=False)
    discount_kobo: Mapped[int] = mapped_column(Integer, nullable=False)
    final_amount_kobo: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), default=CouponRedemptionStatus.RESERVED, nullable=False, index=True
    )
