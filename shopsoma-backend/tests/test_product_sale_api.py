"""SOMA-34: sale settings endpoints, promo exclusion and clearance returns (DB-backed)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.order import FulfillmentStatus, Order, OrderItem, PaymentStatus
from app.models.product import (
    ModerationStatus,
    Product,
    ProductStatus,
    ProductType,
    SizeEnum,
    SizeStock,
    Variation,
)
from app.models.promo_code import DiscountType, PromoCode
from tests.test_promo_codes import _create_customer_address, _create_shipping_rate


async def _variable_product(db_session: AsyncSession, vendor_id, *, title="Gloria Wrap Dress"):
    product = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_id,
        title=title,
        description="Size-level sale test product",
        base_price=Decimal("30000.00"),
        currency="NGN",
        total_stock=10,
        product_type=ProductType.VARIABLE,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(product)
    await db_session.flush()
    variation = Variation(
        id=uuid.uuid4(),
        product_id=product.id,
        title="Black",
        type="color",
        color_hex="#000000",
        price=Decimal("30000.00"),
        inherits_price=False,
        inherits_sale_price=False,
        images=[],
        is_active=True,
    )
    db_session.add(variation)
    await db_session.flush()
    medium = SizeStock(id=uuid.uuid4(), variation_id=variation.id, size=SizeEnum.M, stock=5)
    large = SizeStock(id=uuid.uuid4(), variation_id=variation.id, size=SizeEnum.L, stock=5)
    db_session.add_all([medium, large])
    await db_session.commit()
    return product, variation, medium, large


def _sale_payload(medium_id, *, price="20000.00", sale_type="sale", **overrides):
    payload = {
        "sale_enabled": True,
        "sale_type": sale_type,
        "sale_starts_at": None,
        "sale_ends_at": None,
        "size_prices": [{"size_stock_id": str(medium_id), "sale_price": price}],
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_vendor_sale_update_is_live_without_re_moderation(
    client: AsyncClient, db_session: AsyncSession, vendor_user
):
    product, _, medium, large = await _variable_product(db_session, vendor_user["vendor"].id)

    response = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json=_sale_payload(medium.id, sale_type="clearance"),
        headers=vendor_user["headers"],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sale_type"] == "clearance"
    assert body["sale_active"] is True
    sizes = {s["size"]: s for s in body["variations"][0]["sizes"]}
    assert Decimal(sizes["M"]["sale_price"]) == Decimal("20000.00")
    assert sizes["L"]["sale_price"] is None

    await db_session.refresh(product)
    assert product.moderation_status == ModerationStatus.APPROVED

    storefront = await client.get(f"/api/v1/products/{product.id}")
    assert storefront.status_code == 200, storefront.text
    variants = {v["size"]: v for v in storefront.json()["variants"]}
    assert Decimal(str(variants["M"]["price"])) == Decimal("20000.00")
    assert Decimal(str(variants["M"]["compare_at_price"])) == Decimal("30000.00")
    assert variants["M"]["sale_type"] == "clearance"
    assert Decimal(str(variants["L"]["price"])) == Decimal("30000.00")
    assert storefront.json()["is_on_sale"] is True

    audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.entity_id == product.id, AuditLog.action == "product_sale_updated"
            )
        )
    ).scalars().all()
    assert len(audit) == 1
    assert audit[0].new_values["actor_role"] == "vendor"


@pytest.mark.asyncio
async def test_sale_price_must_be_below_regular_price(
    client: AsyncClient, db_session: AsyncSession, vendor_user
):
    product, _, medium, _ = await _variable_product(db_session, vendor_user["vendor"].id)
    response = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json=_sale_payload(medium.id, price="30000.00"),
        headers=vendor_user["headers"],
    )
    assert response.status_code == 422
    assert "less than the regular price" in response.json()["detail"]


@pytest.mark.asyncio
async def test_vendor_cannot_edit_another_vendors_sale(
    client: AsyncClient, db_session: AsyncSession, vendor_user, admin_user
):
    from app.models.vendor import KYCStatus, Vendor

    other_vendor = Vendor(
        id=uuid.uuid4(),
        user_id=admin_user["user"].id,
        business_name="Other Brand",
        kyc_status=KYCStatus.APPROVED,
        approved=True,
        is_onboarding=False,
        brand_info_completed=True,
        payout_info_completed=True,
    )
    db_session.add(other_vendor)
    await db_session.commit()
    product, _, medium, _ = await _variable_product(db_session, other_vendor.id)

    response = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json=_sale_payload(medium.id),
        headers=vendor_user["headers"],
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_set_sale_and_see_change_history(
    client: AsyncClient, db_session: AsyncSession, vendor_user, admin_user
):
    product, _, medium, _ = await _variable_product(db_session, vendor_user["vendor"].id)

    updated = await client.put(
        f"/api/v1/admin/products/{product.id}/sale",
        json=_sale_payload(medium.id),
        headers=admin_user["headers"],
    )
    assert updated.status_code == 200, updated.text

    switched_off = await client.put(
        f"/api/v1/admin/products/{product.id}/sale",
        json=_sale_payload(medium.id, sale_enabled=False),
        headers=admin_user["headers"],
    )
    assert switched_off.status_code == 200, switched_off.text
    assert switched_off.json()["sale_active"] is False

    detail = await client.get(
        f"/api/v1/admin/products/{product.id}/sale", headers=admin_user["headers"]
    )
    assert detail.status_code == 200
    changes = detail.json()["recent_changes"]
    assert len(changes) == 2
    assert changes[0]["actor_role"] == "admin"
    assert changes[0]["new_values"]["sale_enabled"] is False

    storefront = await client.get(f"/api/v1/products/{product.id}")
    variants = {v["size"]: v for v in storefront.json()["variants"]}
    assert Decimal(str(variants["M"]["price"])) == Decimal("30000.00")
    assert storefront.json()["is_on_sale"] is False


@pytest.mark.asyncio
async def test_on_sale_listing_only_returns_live_sales(
    client: AsyncClient, db_session: AsyncSession, vendor_user
):
    on_sale, _, medium, _ = await _variable_product(db_session, vendor_user["vendor"].id, title="On sale")
    expired, _, expired_medium, _ = await _variable_product(db_session, vendor_user["vendor"].id, title="Expired")
    await _variable_product(db_session, vendor_user["vendor"].id, title="Full price")

    medium.sale_price = Decimal("20000.00")
    expired_medium.sale_price = Decimal("20000.00")
    expired.sale_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db_session.commit()

    response = await client.get("/api/v1/products", params={"on_sale": "true"})
    assert response.status_code == 200, response.text
    ids = {p["id"] for p in response.json()["products"]}
    assert ids == {str(on_sale.id)}


@pytest.mark.asyncio
async def test_promo_codes_do_not_discount_sale_items(
    client: AsyncClient, db_session: AsyncSession, customer_user, vendor_user
):
    now = datetime.now(timezone.utc)
    rate = await _create_shipping_rate(db_session, country="United Kingdom")
    address = await _create_customer_address(db_session, user_id=customer_user["user"].id)
    product, _, medium, large = await _variable_product(db_session, vendor_user["vendor"].id)
    medium.sale_price = Decimal("20000.00")
    db_session.add(
        PromoCode(
            id=uuid.uuid4(),
            code="TENOFF",
            description="10% off",
            discount_type=DiscountType.PERCENTAGE,
            discount_value=Decimal("10.00"),
            min_purchase_amount=Decimal("0.00"),
            usage_limit=10,
            usage_limit_per_user=5,
            usage_count=0,
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=7),
            is_active=True,
        )
    )
    await db_session.commit()

    base = {
        "shipping_address_id": str(address.id),
        "shipping_rate_id": str(rate.id),
        "promo_code": "TENOFF",
        "currency": "NGN",
    }

    sale_only = await client.post(
        "/api/v1/orders/review",
        json={**base, "items": [{"product_id": str(product.id), "variant_id": str(medium.id), "quantity": 1}]},
        headers=customer_user["headers"],
    )
    assert sale_only.status_code == 400
    assert "sale or clearance" in sale_only.json()["detail"]

    mixed = await client.post(
        "/api/v1/orders/review",
        json={
            **base,
            "items": [
                {"product_id": str(product.id), "variant_id": str(medium.id), "quantity": 1},
                {"product_id": str(product.id), "variant_id": str(large.id), "quantity": 1},
            ],
        },
        headers=customer_user["headers"],
    )
    assert mixed.status_code == 200, mixed.text
    summary = mixed.json()["summary"]
    assert Decimal(str(summary["subtotal"])) == Decimal("50000.00")
    # 10% of the full-price Large (30,000) only
    assert Decimal(str(summary["discount_amount"])) == Decimal("3000.00")


@pytest.mark.asyncio
async def test_clearance_items_cannot_be_returned_but_sale_items_can(
    client: AsyncClient, db_session: AsyncSession, customer_user, vendor_user
):
    product, _, _, _ = await _variable_product(db_session, vendor_user["vendor"].id)
    address = await _create_customer_address(db_session, user_id=customer_user["user"].id)
    order = Order(
        id=uuid.uuid4(),
        order_number="SHP-SOMA34-RETURNS",
        customer_id=customer_user["user"].id,
        shipping_address_id=address.id,
        billing_address_id=address.id,
        currency="NGN",
        subtotal=Decimal("40000.00"),
        shipping_cost=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("40000.00"),
        payment_status=PaymentStatus.PAID,
        fulfillment_status=FulfillmentStatus.ORDER_RECEIVED,
    )
    db_session.add(order)
    await db_session.flush()

    def _item(sale_type):
        return OrderItem(
            id=uuid.uuid4(),
            order_id=order.id,
            product_id=product.id,
            vendor_id=vendor_user["vendor"].id,
            product_title=product.title,
            variant_details={"size": "M", "color": "Black", "sale_type": sale_type},
            unit_price=Decimal("20000.00"),
            currency="NGN",
            quantity=1,
            subtotal=Decimal("20000.00"),
            commission_rate=Decimal("15.00"),
            commission_amount=Decimal("3000.00"),
            vendor_payout=Decimal("17000.00"),
            fulfillment_status=FulfillmentStatus.ORDER_RECEIVED,
        )

    clearance_item = _item("clearance")
    sale_item = _item("sale")
    db_session.add_all([clearance_item, sale_item])
    await db_session.commit()

    blocked = await client.post(
        "/api/v1/users/me/returns",
        json={"order_id": str(order.id), "order_item_id": str(clearance_item.id), "reason": "Too big"},
        headers=customer_user["headers"],
    )
    assert blocked.status_code == 400
    assert "final sale" in blocked.json()["detail"]

    allowed = await client.post(
        "/api/v1/users/me/returns",
        json={"order_id": str(order.id), "order_item_id": str(sale_item.id), "reason": "Too big"},
        headers=customer_user["headers"],
    )
    assert allowed.status_code == 201, allowed.text


@pytest.mark.asyncio
async def test_on_sale_listing_ignores_prices_that_are_not_real_discounts(
    client: AsyncClient, db_session: AsyncSession, vendor_user
):
    """Regression (SOMA-34 staging QA): only genuinely discounted products are listed."""
    vendor_id = vendor_user["vendor"].id

    # Product-level compare-at price overridden by every colour's own price.
    overridden = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_id,
        title="Overridden compare-at",
        base_price=Decimal("40000.00"),
        compare_at_price=Decimal("45000.00"),
        currency="NGN",
        total_stock=4,
        product_type=ProductType.VARIABLE,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(overridden)
    await db_session.flush()
    for title in ("Teal", "Gold"):
        db_session.add(
            Variation(
                id=uuid.uuid4(),
                product_id=overridden.id,
                title=title,
                type="color",
                price=Decimal("40000.00"),
                images=[],
                is_active=True,
            )
        )

    # Colour sale price equal to the regular price is not a discount.
    equal_sale, equal_variation, _, _ = await _variable_product(
        db_session, vendor_id, title="Colour sale equals regular"
    )
    equal_variation.sale_price = Decimal("30000.00")

    # Real discounts that must stay listed.
    single = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_id,
        title="Single with compare-at",
        base_price=Decimal("20000.00"),
        compare_at_price=Decimal("30000.00"),
        currency="NGN",
        total_stock=2,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(single)
    colour_sale, colour_variation, _, _ = await _variable_product(
        db_session, vendor_id, title="Real colour sale"
    )
    colour_variation.sale_price = Decimal("25000.00")
    inherited = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_id,
        title="Inherited compare-at",
        base_price=Decimal("20000.00"),
        compare_at_price=Decimal("30000.00"),
        currency="NGN",
        total_stock=2,
        product_type=ProductType.VARIABLE,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(inherited)
    await db_session.flush()
    db_session.add(
        Variation(
            id=uuid.uuid4(),
            product_id=inherited.id,
            title="Black",
            type="color",
            price=None,
            inherits_price=True,
            inherits_sale_price=True,
            images=[],
            is_active=True,
        )
    )
    await db_session.commit()

    response = await client.get("/api/v1/products", params={"on_sale": "true", "page_size": 100})
    assert response.status_code == 200, response.text
    listed = {p["id"]: p for p in response.json()["products"]}

    assert str(overridden.id) not in listed
    assert str(equal_sale.id) not in listed
    assert {str(single.id), str(colour_sale.id), str(inherited.id)} <= set(listed)
    # Every listed product really is on sale in the storefront response.
    assert all(product["is_on_sale"] for product in listed.values())


async def _single_product_with_sizes(db_session: AsyncSession, vendor_id, *, title="Asa Nwa"):
    from app.models.product import ProductVariant

    product = Product(
        id=uuid.uuid4(),
        vendor_id=vendor_id,
        title=title,
        base_price=Decimal("50000.00"),
        currency="NGN",
        total_stock=9,
        made_to_order=True,
        status=ProductStatus.ACTIVE,
        moderation_status=ModerationStatus.APPROVED,
    )
    db_session.add(product)
    await db_session.flush()
    rows = {}
    for size in ("10", "12", "14"):
        row = ProductVariant(
            id=uuid.uuid4(), product_id=product.id, size=size, color="Black",
            price=Decimal("50000.00"), stock=3, is_available=True,
        )
        db_session.add(row)
        rows[size] = row
    await db_session.commit()
    return product, rows


@pytest.mark.asyncio
async def test_single_product_sizes_can_go_on_sale(
    client: AsyncClient, db_session: AsyncSession, vendor_user, customer_user
):
    product, rows = await _single_product_with_sizes(db_session, vendor_user["vendor"].id)

    settings = await client.get(f"/api/v1/products/{product.id}/sale", headers=vendor_user["headers"])
    assert settings.status_code == 200, settings.text
    assert [s["size"] for s in settings.json()["legacy_sizes"]] == ["10", "12", "14"]

    too_high = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json={"sale_enabled": True, "sale_type": "clearance", "variant_prices": [
            {"variant_id": str(rows["12"].id), "sale_price": "50000.00"}]},
        headers=vendor_user["headers"],
    )
    assert too_high.status_code == 422

    saved = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json={"sale_enabled": True, "sale_type": "clearance", "variant_prices": [
            {"variant_id": str(rows["12"].id), "sale_price": "35000.00"}]},
        headers=vendor_user["headers"],
    )
    assert saved.status_code == 200, saved.text
    sizes = {s["size"]: s for s in saved.json()["legacy_sizes"]}
    assert Decimal(sizes["12"]["sale_price"]) == Decimal("35000.00")
    assert sizes["10"]["sale_price"] is None

    await db_session.refresh(product)
    assert product.moderation_status == ModerationStatus.APPROVED

    storefront = await client.get(f"/api/v1/products/{product.id}")
    variants = {v["size"]: v for v in storefront.json()["variants"]}
    assert Decimal(str(variants["12"]["price"])) == Decimal("35000.00")
    assert variants["12"]["sale_type"] == "clearance"
    assert Decimal(str(variants["14"]["price"])) == Decimal("50000.00")

    listing = await client.get("/api/v1/products", params={"on_sale": "true", "page_size": 100})
    assert str(product.id) in {p["id"] for p in listing.json()["products"]}

    rate = await _create_shipping_rate(db_session, country="United Kingdom")
    address = await _create_customer_address(db_session, user_id=customer_user["user"].id)
    await db_session.commit()
    review = await client.post(
        "/api/v1/orders/review",
        json={
            "items": [
                {"product_id": str(product.id), "variant_id": str(rows["12"].id), "quantity": 1},
                {"product_id": str(product.id), "variant_id": str(rows["14"].id), "quantity": 1},
            ],
            "shipping_address_id": str(address.id),
            "shipping_rate_id": str(rate.id),
            "currency": "NGN",
        },
        headers=customer_user["headers"],
    )
    assert review.status_code == 200, review.text
    assert Decimal(str(review.json()["summary"]["subtotal"])) == Decimal("85000.00")


@pytest.mark.asyncio
async def test_variant_prices_rejected_for_products_with_variations(
    client: AsyncClient, db_session: AsyncSession, vendor_user
):
    from app.models.product import ProductVariant

    product, _, _, _ = await _variable_product(db_session, vendor_user["vendor"].id)
    stray = ProductVariant(
        id=uuid.uuid4(), product_id=product.id, size="M", color="Black",
        price=Decimal("30000.00"), stock=1, is_available=True,
    )
    db_session.add(stray)
    await db_session.commit()
    response = await client.put(
        f"/api/v1/products/{product.id}/sale",
        json={"sale_enabled": True, "sale_type": "sale", "variant_prices": [
            {"variant_id": str(stray.id), "sale_price": "20000.00"}]},
        headers=vendor_user["headers"],
    )
    assert response.status_code == 422
