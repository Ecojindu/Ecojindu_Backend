"""End-to-end integration tests for the E-Shuttle Referral & Coupon Program, Charter flow, and regressions."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.errors import ForbiddenError, ValidationError
from app.core.security import hash_password, sign_charter_token
from app.core.timeutil import now_utc
from app.models.booking import Booking
from app.models.enums import (
    BookingSource,
    BookingStatus,
    CouponStatus,
    PaymentStatus,
    ReferralStatus,
    TripStatus,
    UserRole,
)
from app.models.payment import Payment
from app.models.referral import Coupon, CouponRedemption, Referral, ReferralReward
from app.models.trip import Trip
from app.models.user import Driver, User
from app.services import bookings as booking_service
from app.services import charter as charter_service
from app.services import coupons as coupon_service
from app.services import payments as payment_service
from app.services import referrals as referral_service
from app.services import trips as trip_service


async def _make_user(db, *, name: str, phone: str, email: str, role: str = UserRole.PASSENGER) -> User:
    user = User(
        full_name=name,
        phone=phone,
        email=email,
        password_hash=hash_password("SecretPass@123"),
        role=role,
    )
    db.add(user)
    await db.flush()
    return user


async def _make_past_arrived_trip(db, route, vehicle) -> Trip:
    departure = now_utc() - timedelta(hours=8)
    trip = Trip(
        route_id=route.id,
        service_date=departure.date(),
        departure_datetime=departure,
        arrival_estimate=departure + timedelta(minutes=route.duration_mins),
        vehicle_id=vehicle.id,
        status=TripStatus.DEPARTED,
        seats_total=vehicle.seat_capacity,
        seats_booked=0,
        fare_kobo=route.base_fare_kobo,
    )
    db.add(trip)
    await db.flush()
    return trip


async def test_referral_code_and_attribution_safety(db, trip):
    referrer = await _make_user(
        db, name="Amaka Obi", phone="+2348091000001", email="amaka.ref@example.com"
    )
    code_row = await referral_service.get_or_create_referral_code(db, referrer)
    assert code_row.code.startswith("ES-")

    # Returning again is idempotent
    same_row = await referral_service.get_or_create_referral_code(db, referrer)
    assert same_row.id == code_row.id

    # Self-referral rejected (user trying to apply own referral code)
    with pytest.raises(ValidationError):
        await referral_service.attribute_referral(
            db, new_user=referrer, referral_code_str=code_row.code
        )

    # Case-insensitive duplicate email self-referral rejected
    dupe_self = await _make_user(
        db, name="Amaka Clone", phone="+2348091000002", email="AMAKA.REF@EXAMPLE.COM"
    )
    with pytest.raises(ValidationError):
        await referral_service.attribute_referral(
            db, new_user=dupe_self, referral_code_str=code_row.code
        )

    # Prior ride customer rejected
    prior_guest = await _make_user(
        db, name="Prior Rider", phone="+2348091000003", email="prior@example.com"
    )
    with pytest.raises(ValidationError):
        await referral_service.attribute_referral(
            db,
            new_user=prior_guest,
            referral_code_str=code_row.code,
            had_prior_bookings=True,
        )

    # Valid new user attribution
    friend = await _make_user(
        db, name="Chidi Okafor", phone="+2348091000004", email="chidi@example.com"
    )
    ref = await referral_service.attribute_referral(
        db, new_user=friend, referral_code_str=code_row.code.lower()
    )
    assert ref is not None
    assert ref.status == ReferralStatus.PENDING

    # Duplicate attribution blocked
    with pytest.raises(ValidationError):
        await referral_service.attribute_referral(
            db, new_user=friend, referral_code_str=code_row.code
        )

    # Registration alone does NOT issue any coupon
    coupons = list((await db.execute(select(Coupon).where(Coupon.user_id == referrer.id))).scalars().all())
    assert len(coupons) == 0


async def test_reward_triggers_only_on_ride_completion_and_snapshots_percentage(db, route, vehicle):
    admin = await _make_user(
        db, name="Super Admin", phone="+2348091000010", email="super@eshuttle.ng", role=UserRole.SUPER_ADMIN
    )
    await referral_service.update_program_settings(
        db, admin_user=admin, reward_percentage=Decimal("15.00"), coupon_validity_days=60
    )

    referrer = await _make_user(
        db, name="Ngozi Eze", phone="+2348091000011", email="ngozi@example.com"
    )
    code_row = await referral_service.get_or_create_referral_code(db, referrer)

    friend = await _make_user(
        db, name="Tunde Bakare", phone="+2348091000012", email="tunde@example.com"
    )
    await referral_service.attribute_referral(db, new_user=friend, referral_code_str=code_row.code)

    # Cancelled booking does not reward
    past_trip = await _make_past_arrived_trip(db, route, vehicle)
    cancelled_booking = Booking(
        booking_ref="EJS-CAN01",
        user_id=friend.id,
        trip_id=past_trip.id,
        passenger_name=friend.full_name,
        passenger_phone=friend.phone,
        passenger_email=friend.email,
        seats=1,
        seat_numbers=["1"],
        original_amount_kobo=route.base_fare_kobo,
        discount_kobo=0,
        amount_kobo=route.base_fare_kobo,
        source=BookingSource.WEB,
        status=BookingStatus.CANCELLED,
    )
    db.add(cancelled_booking)
    await db.flush()
    assert await referral_service.process_referral_reward_for_booking(db, cancelled_booking) is None

    # Paid/confirmed booking BEFORE completion still does not reward
    booking = Booking(
        booking_ref="EJS-RID01",
        user_id=friend.id,
        trip_id=past_trip.id,
        passenger_name=friend.full_name,
        passenger_phone=friend.phone,
        passenger_email=friend.email,
        seats=1,
        seat_numbers=["2"],
        original_amount_kobo=route.base_fare_kobo,
        discount_kobo=0,
        amount_kobo=route.base_fare_kobo,
        source=BookingSource.WEB,
        status=BookingStatus.CONFIRMED,
        confirmed_at=now_utc(),
    )
    db.add(booking)
    await db.flush()
    assert await referral_service.process_referral_reward_for_booking(db, booking) is None

    # Automated trip completion marks booking completed and generates ONE 15% coupon
    completed_count = await trip_service.complete_finished_trips(db)
    assert completed_count == 1
    await db.refresh(booking)
    assert booking.status == BookingStatus.COMPLETED

    rewards = list(
        (await db.execute(select(ReferralReward).where(ReferralReward.referrer_user_id == referrer.id))).scalars().all()
    )
    assert len(rewards) == 1
    assert rewards[0].percentage_snapshot == Decimal("15.00")

    coupon = await db.get(Coupon, rewards[0].coupon_id)
    assert coupon is not None
    assert coupon.status == CouponStatus.AVAILABLE
    assert coupon.discount_percentage == Decimal("15.00")

    # Calling completion again or completing a 2nd ride does NOT double reward
    assert await referral_service.process_referral_reward_for_booking(db, booking) is None
    assert (
        await db.execute(
            select(func.count(ReferralReward.id)).where(ReferralReward.referrer_user_id == referrer.id)
        )
    ).scalar_one() == 1

    # Admin changing reward percentage later does NOT change previously issued coupon
    await referral_service.update_program_settings(
        db, admin_user=admin, reward_percentage=Decimal("25.00")
    )
    await db.refresh(coupon)
    assert coupon.discount_percentage == Decimal("15.00")


async def test_coupon_checkout_lifecycle_reserve_expire_redeem_restore(db, route, vehicle, trip):
    referrer = await _make_user(
        db, name="Emeka Nwosu", phone="+2348091000021", email="emeka.c@example.com"
    )
    other_user = await _make_user(
        db, name="Stranger User", phone="+2348091000022", email="stranger@example.com"
    )
    coupon = Coupon(
        code="ESR-TEST15",
        user_id=referrer.id,
        discount_percentage=Decimal("10.00"),
        max_discount_kobo=None,
        min_booking_amount_kobo=0,
        eligible_service_types=[route.service_type],
        status=CouponStatus.AVAILABLE,
        expires_at=now_utc() + timedelta(days=30),
    )
    db.add(coupon)
    await db.flush()

    # Ownership protection: another user cannot validate or spend referrer's coupon
    with pytest.raises(ForbiddenError):
        await coupon_service.validate_coupon_for_booking(
            db,
            code="ESR-TEST15",
            user=other_user,
            trip=trip,
            original_amount_kobo=trip.fare_kobo,
        )

    # Booking with coupon reserves it and calculates discounted fare server-side
    b1 = await booking_service.create_booking(
        db,
        trip_id=trip.id,
        passenger_name=referrer.full_name,
        passenger_phone=referrer.phone,
        passenger_email=referrer.email,
        seats=1,
        user_id=referrer.id,
        coupon_code="ESR-TEST15",
        coupon_user=referrer,
    )
    assert b1.original_amount_kobo == trip.fare_kobo
    assert b1.discount_kobo == trip.fare_kobo // 10
    assert b1.amount_kobo == trip.fare_kobo - b1.discount_kobo
    await db.refresh(coupon)
    assert coupon.status == CouponStatus.RESERVED
    assert coupon.reserved_booking_id == b1.id

    # Hold expiry releases coupon back to AVAILABLE
    b1.hold_expires_at = now_utc() - timedelta(minutes=1)
    await db.flush()
    await trip_service.release_expired_holds(db)
    await db.refresh(coupon)
    assert coupon.status == CouponStatus.AVAILABLE
    assert coupon.reserved_booking_id is None

    # Book again and pay via Paystack settlement -> REDEEMED
    b2 = await booking_service.create_booking(
        db,
        trip_id=trip.id,
        passenger_name=referrer.full_name,
        passenger_phone=referrer.phone,
        passenger_email=referrer.email,
        seats=1,
        user_id=referrer.id,
        coupon_code="ESR-TEST15",
        coupon_user=referrer,
    )
    payment = Payment(
        booking_id=b2.id,
        paystack_reference="EJSPAY-COUPON01",
        amount_kobo=b2.amount_kobo,
        currency="NGN",
        status=PaymentStatus.PENDING,
        customer_email=referrer.email,
    )
    db.add(payment)
    await db.flush()
    await payment_service.apply_successful_payment(db, payment)
    await db.refresh(coupon)
    await db.refresh(b2)
    assert b2.status == BookingStatus.CONFIRMED
    assert coupon.status == CouponStatus.REDEEMED

    # Pre-boarding cancellation restores coupon if still unexpired
    await booking_service.cancel_booking(db, b2, reason="Plans changed", by_admin=True)
    await db.refresh(coupon)
    assert coupon.status == CouponStatus.AVAILABLE


async def test_api_referral_coupon_charter_and_staff_endpoints(db, route, vehicle, trip):
    from httpx import ASGITransport, AsyncClient
    from app.db.session import get_db
    from app.main import app

    async def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            admin = await _make_user(
                db, name="Ops Admin", phone="+2348091000030", email="ops.api@eshuttle.ng", role=UserRole.SUPER_ADMIN
            )
            driver_user = await _make_user(
                db, name="Driver One", phone="+2348091000031", email="drv.api@eshuttle.ng", role=UserRole.DRIVER
            )
            driver = Driver(user_id=driver_user.id, license_no="DRV-12345", status="active")
            db.add(driver)
            await db.flush()

            trip.driver_id = driver.id
            trip.status = TripStatus.DEPARTED
            await db.commit()

            # Login admin & test createStaff with role in JSON body (fixed bug)
            login_admin = await client.post(
                "/v1/auth/login", json={"identifier": "ops.api@eshuttle.ng", "password": "SecretPass@123"}
            )
            assert login_admin.status_code == 200
            admin_headers = {"Authorization": f"Bearer {login_admin.json()['tokens']['access_token']}"}

            staff_res = await client.post(
                "/v1/admin/users/staff",
                headers=admin_headers,
                json={
                    "full_name": "New Desk Ops",
                    "phone": "+2348091000099",
                    "email": "desk@eshuttle.ng",
                    "password": "Password@123",
                    "role": "operations",
                },
            )
            assert staff_res.status_code == 201
            assert staff_res.json()["role"] == "operations"

            # Referrer signs up, checks /referrals/me, gets code
            reg1 = await client.post(
                "/v1/auth/register",
                json={
                    "full_name": "Kelechi Udo",
                    "phone": "+2348091000041",
                    "email": "kelechi@example.com",
                    "password": "Password@123",
                },
            )
            assert reg1.status_code == 201
            ref1_headers = {"Authorization": f"Bearer {reg1.json()['tokens']['access_token']}"}

            ov1 = await client.get("/v1/referrals/me", headers=ref1_headers)
            assert ov1.status_code == 200
            ref_code = ov1.json()["referral_code"]

            # Referred friend registers with ref_code
            reg2 = await client.post(
                "/v1/auth/register",
                json={
                    "full_name": "Sadiq Bello",
                    "phone": "+2348091000042",
                    "email": "sadiq@example.com",
                    "password": "Password@123",
                    "referral_code": ref_code,
                },
            )
            assert reg2.status_code == 201

            # Confirm friend booking directly on departed trip, then driver marks ARRIVED -> reward granted
            friend_user = (
                await db.execute(select(User).where(User.phone == "+2348091000042"))
            ).scalar_one()
            b_friend = Booking(
                booking_ref="EJS-DRV01",
                user_id=friend_user.id,
                trip_id=trip.id,
                passenger_name=friend_user.full_name,
                passenger_phone=friend_user.phone,
                passenger_email=friend_user.email,
                seats=1,
                seat_numbers=["5"],
                original_amount_kobo=trip.fare_kobo,
                discount_kobo=0,
                amount_kobo=trip.fare_kobo,
                source=BookingSource.WEB,
                status=BookingStatus.CONFIRMED,
                confirmed_at=now_utc(),
            )
            db.add(b_friend)
            await db.commit()

            login_drv = await client.post(
                "/v1/auth/login", json={"identifier": "drv.api@eshuttle.ng", "password": "SecretPass@123"}
            )
            drv_headers = {"Authorization": f"Bearer {login_drv.json()['tokens']['access_token']}"}
            arrive_res = await client.post(
                f"/v1/driver/trips/{trip.id}/status",
                headers=drv_headers,
                json={"status": "arrived", "notify_passengers": False},
            )
            assert arrive_res.status_code == 200

            ov_after = await client.get("/v1/referrals/me", headers=ref1_headers)
            assert ov_after.json()["successful_referrals"] == 1
            assert ov_after.json()["available_coupons"] == 1

            coupons_res = await client.get("/v1/coupons/me", headers=ref1_headers)
            assert coupons_res.status_code == 200
            earned_code = coupons_res.json()[0]["code"]

            # Validate coupon endpoint returns exact server discount
            val_res = await client.post(
                "/v1/coupons/validate",
                headers=ref1_headers,
                json={"code": earned_code, "trip_id": str(trip.id), "seats": 1},
            )
            assert val_res.status_code == 200
            assert val_res.json()["valid"] is True
            assert val_res.json()["discount_kobo"] > 0

            # Charter quote signed public URL + payment verification charter_reference
            charter = await charter_service.create_request(
                db,
                contact_name="Uche Kalu",
                contact_phone="+2348091000050",
                contact_email="uche.c@example.com",
                organisation=None,
                route_id=route.id,
                origin_text="Umuahia",
                destination_text="Sam Mbakwe Airport",
                service_date=(now_utc() + timedelta(days=4)).date(),
                preferred_time=None,
                passengers=8,
                return_trip=False,
                notes=None,
            )
            await charter_service.quote(
                db,
                charter,
                amount_kobo=150000_00,
                quote_notes="EV Van",
                vehicle_id=None,
                quoted_by=admin.id,
                notify=False,
            )
            await db.commit()

            token = sign_charter_token(charter.reference)
            pub_charter = await client.get(f"/v1/charter/public/{charter.reference}", params={"token": token})
            assert pub_charter.status_code == 200
            assert pub_charter.json()["payment"] is not None
            pay_ref = pub_charter.json()["payment"]["reference"]

            # Verify payment returns charter_reference
            verify_res = await client.get(f"/v1/payments/verify/{pay_ref}")
            assert verify_res.status_code == 200
            assert verify_res.json()["charter_reference"] == charter.reference
    finally:
        app.dependency_overrides.clear()
