"""SOMA-34: size-level sale pricing, sale switch/window and clearance helpers.

Pure unit tests (no database).
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.v1.cart import resolve_cart_purchase_option, resolve_variant_response
from app.api.v1.orders import (
    _with_sale_snapshot,
    is_final_sale_details,
    resolve_product_unit_price,
)
from app.schemas.product import (
    ProductResponse,
    SizeStockResponse,
    VariationResponse,
    applied_sale_type,
    find_size_stock,
    product_effective_base_price,
    product_sale_is_active,
    resolve_variation_pricing,
)
from app.schemas.product_sale import ProductSaleUpdate

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _product(**overrides):
    values = dict(
        id=uuid4(),
        base_price=Decimal("30000.00"),
        compare_at_price=None,
        sale_enabled=True,
        sale_type="sale",
        sale_starts_at=None,
        sale_ends_at=None,
        made_to_order=False,
        total_stock=0,
        variants=[],
        variations=[],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _variation(sizes, **overrides):
    values = dict(
        id=uuid4(),
        title="Black",
        type="color",
        color_hex="#000000",
        price=Decimal("30000.00"),
        sale_price=None,
        inherits_price=False,
        inherits_sale_price=False,
        is_active=True,
        images=[],
        size_stocks=sizes,
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _size(size, *, stock=5, sale_price=None):
    return SimpleNamespace(
        id=uuid4(), size=size, stock=stock, sale_price=sale_price, created_at=NOW, updated_at=NOW
    )


# ---------------------------------------------------------------------------
# Sale switch and window
# ---------------------------------------------------------------------------


def test_sale_active_defaults_to_on_for_legacy_rows():
    assert product_sale_is_active(SimpleNamespace(base_price=Decimal("1"))) is True


def test_sale_switched_off_is_inactive():
    assert product_sale_is_active(_product(sale_enabled=False), NOW) is False


@pytest.mark.parametrize(
    "starts, ends, expected",
    [
        (NOW - timedelta(days=1), NOW + timedelta(days=1), True),
        (NOW + timedelta(minutes=1), None, False),
        (None, NOW, False),  # end is exclusive
        (None, NOW - timedelta(seconds=1), False),
        (NOW, None, True),  # start is inclusive
    ],
)
def test_sale_window(starts, ends, expected):
    product = _product(sale_starts_at=starts, sale_ends_at=ends)
    assert product_sale_is_active(product, NOW) is expected


def test_naive_window_datetimes_are_treated_as_utc():
    product = _product(sale_ends_at=(NOW + timedelta(hours=1)).replace(tzinfo=None))
    assert product_sale_is_active(product, NOW) is True


# ---------------------------------------------------------------------------
# Size-level pricing
# ---------------------------------------------------------------------------


def test_size_sale_price_applies_to_that_size_only():
    medium = _size("M", sale_price=Decimal("20000.00"))
    large = _size("L")
    variation = _variation([medium, large])
    product = _product(variations=[variation])

    assert resolve_variation_pricing(product, variation, medium, now=NOW) == (
        Decimal("20000.00"),
        Decimal("30000.00"),
    )
    assert resolve_variation_pricing(product, variation, large, now=NOW) == (
        Decimal("30000.00"),
        Decimal("30000.00"),
    )


def test_size_sale_price_overrides_colour_sale_price():
    medium = _size("M", sale_price=Decimal("15000.00"))
    variation = _variation([medium], sale_price=Decimal("25000.00"))
    product = _product(variations=[variation])
    assert resolve_variation_pricing(product, variation, medium, now=NOW)[0] == Decimal("15000.00")


def test_invalid_size_sale_price_at_or_above_regular_is_ignored():
    medium = _size("M", sale_price=Decimal("30000.00"))
    variation = _variation([medium])
    product = _product(variations=[variation])
    assert resolve_variation_pricing(product, variation, medium, now=NOW)[0] == Decimal("30000.00")


def test_inactive_sale_ignores_size_and_colour_sale_prices():
    medium = _size("M", sale_price=Decimal("20000.00"))
    variation = _variation([medium], sale_price=Decimal("25000.00"))
    product = _product(variations=[variation], sale_enabled=False)
    assert resolve_variation_pricing(product, variation, medium, now=NOW) == (
        Decimal("30000.00"),
        Decimal("30000.00"),
    )
    # The settings screen can still preview the configured price.
    assert resolve_variation_pricing(
        product, variation, medium, sale_active=True
    )[0] == Decimal("20000.00")


def test_inactive_sale_restores_inherited_compare_at_price():
    variation = _variation(
        [_size("M")], price=None, sale_price=None, inherits_price=True, inherits_sale_price=True
    )
    product = _product(
        base_price=Decimal("20000.00"),
        compare_at_price=Decimal("30000.00"),
        variations=[variation],
    )
    assert resolve_variation_pricing(product, variation, now=NOW)[0] == Decimal("20000.00")
    product.sale_enabled = False
    assert resolve_variation_pricing(product, variation, now=NOW)[0] == Decimal("30000.00")


def test_single_product_price_reverts_to_compare_at_when_sale_off():
    product = _product(base_price=Decimal("20000.00"), compare_at_price=Decimal("30000.00"))
    assert product_effective_base_price(product, NOW) == Decimal("20000.00")
    product.sale_ends_at = NOW - timedelta(days=1)
    assert product_effective_base_price(product, NOW) == Decimal("30000.00")


def test_applied_sale_type_reports_clearance_only_when_discounted():
    product = _product(sale_type="clearance")
    assert applied_sale_type(product, Decimal("10"), Decimal("20")) == "clearance"
    assert applied_sale_type(product, Decimal("20"), Decimal("20")) is None
    assert applied_sale_type(product, Decimal("20"), None) is None
    assert applied_sale_type(_product(sale_type="weird"), Decimal("1"), Decimal("2")) == "sale"


def test_find_size_stock_matches_case_insensitively():
    medium = _size("M")
    variation = _variation([medium, _size("L")])
    assert find_size_stock(variation, " m ") is medium
    assert find_size_stock(variation, "XL") is None
    assert find_size_stock(None, "M") is None


# ---------------------------------------------------------------------------
# Storefront response
# ---------------------------------------------------------------------------


def _response_product(*, sale_type="sale", sale_enabled=True):
    product_id = uuid4()
    variation_id = uuid4()
    medium = SizeStockResponse.model_construct(
        id=uuid4(), variation_id=variation_id, size="M", stock=3,
        sale_price=Decimal("20000.00"), created_at=NOW, updated_at=NOW,
    )
    large = SizeStockResponse.model_construct(
        id=uuid4(), variation_id=variation_id, size="L", stock=3,
        sale_price=None, created_at=NOW, updated_at=NOW,
    )
    variation = VariationResponse.model_construct(
        id=variation_id, product_id=product_id, title="Black", type="color",
        color_hex="#000000", price=Decimal("30000.00"), sale_price=None,
        inherits_price=False, inherits_sale_price=False, images=[], is_active=True,
        created_at=NOW, updated_at=NOW, size_stocks=[medium, large],
    )
    product = ProductResponse.model_construct(
        id=product_id,
        base_price=Decimal("30000.00"),
        compare_at_price=None,
        product_type="variable",
        made_to_order=False,
        total_stock=0,
        sale_enabled=sale_enabled,
        sale_type=sale_type,
        sale_starts_at=None,
        sale_ends_at=None,
        variants=[],
        variations=[variation],
    )
    product.generate_variants_from_variations()  # pyright: ignore[reportCallIssue]
    return product, medium, large


def test_product_response_prices_each_size_and_flags_clearance():
    product, medium, large = _response_product(sale_type="clearance")
    by_id = {variant.id: variant for variant in product.variants}

    assert by_id[medium.id].price == Decimal("20000.00")
    assert by_id[medium.id].compare_at_price == Decimal("30000.00")
    assert by_id[medium.id].sale_type == "clearance"
    assert by_id[large.id].price == Decimal("30000.00")
    assert by_id[large.id].compare_at_price is None
    assert by_id[large.id].sale_type is None

    assert product.sale_active is True
    assert product.is_on_sale is True
    assert product.display_price == Decimal("20000.00")
    assert product.display_compare_at_price == Decimal("30000.00")


def test_product_response_with_sale_off_shows_regular_prices():
    product, medium, _ = _response_product(sale_enabled=False)
    by_id = {variant.id: variant for variant in product.variants}
    assert by_id[medium.id].price == Decimal("30000.00")
    assert by_id[medium.id].compare_at_price is None
    assert product.is_on_sale is False
    assert product.sale_active is False


# ---------------------------------------------------------------------------
# Cart and order resolution
# ---------------------------------------------------------------------------


def test_cart_prices_size_stock_with_size_sale_price():
    medium = _size("M", sale_price=Decimal("20000.00"))
    large = _size("L")
    product = _product(variations=[_variation([medium, large])], sale_type="clearance")

    response = resolve_variant_response(product, str(medium.id))
    assert response.price == Decimal("20000.00")
    assert response.compare_at_price == Decimal("30000.00")
    assert response.sale_type == "clearance"

    option = resolve_cart_purchase_option(product, str(large.id))
    assert option["price"] == 30000.0


def test_cart_single_product_price_reverts_when_sale_window_closed():
    product = _product(
        base_price=Decimal("20000.00"),
        compare_at_price=Decimal("30000.00"),
        sale_ends_at=datetime.now(timezone.utc) - timedelta(days=1),
        total_stock=4,
    )
    assert resolve_cart_purchase_option(product, None)["price"] == 30000.0


def test_order_single_product_pricing_snapshots_clearance():
    product = _product(
        base_price=Decimal("20000.00"),
        compare_at_price=Decimal("30000.00"),
        sale_type="clearance",
    )
    priced = resolve_product_unit_price(product)
    assert priced["unit_price"] == Decimal("20000.00")
    assert priced["sale_type"] == "clearance"
    assert priced["variant_details"] == {
        "sale_type": "clearance",
        "regular_unit_price": "30000.00",
    }
    assert is_final_sale_details(priced["variant_details"]) is True


def test_order_single_product_without_sale_has_no_snapshot():
    priced = resolve_product_unit_price(_product())
    assert priced["sale_type"] is None
    assert priced["variant_details"] is None
    assert is_final_sale_details(None) is False


def test_sale_snapshot_leaves_full_price_lines_untouched():
    details = {"size": "M"}
    assert _with_sale_snapshot(details, None, Decimal("10")) == {"size": "M"}
    assert is_final_sale_details({"size": "M", "sale_type": "sale"}) is False


# ---------------------------------------------------------------------------
# Settings payload validation
# ---------------------------------------------------------------------------


def test_sale_update_rejects_end_before_start():
    with pytest.raises(ValidationError, match="end date must be after"):
        ProductSaleUpdate(
            sale_enabled=True,
            sale_type="sale",
            sale_starts_at=NOW,
            sale_ends_at=NOW - timedelta(hours=1),
        )


def test_sale_update_rejects_unknown_type_and_non_positive_price():
    with pytest.raises(ValidationError):
        ProductSaleUpdate(sale_enabled=True, sale_type="flash")
    with pytest.raises(ValidationError):
        ProductSaleUpdate(
            sale_enabled=True,
            sale_type="sale",
            size_prices=[{"size_stock_id": str(uuid4()), "sale_price": 0}],
        )


def test_sale_update_normalizes_naive_dates_to_utc():
    payload = ProductSaleUpdate(
        sale_enabled=True, sale_type="clearance", sale_starts_at=datetime(2026, 12, 1, 9, 0)
    )
    assert payload.sale_starts_at.tzinfo is timezone.utc


# ---------------------------------------------------------------------------
# Single products whose sizes are legacy variant rows (SOMA-34 follow-up)
# ---------------------------------------------------------------------------

from app.schemas.product import ProductVariantResponse, resolve_legacy_variant_pricing  # noqa: E402


def _legacy_variant(size, price="50000.00", sale_price=None, stock=4):
    return SimpleNamespace(
        id=uuid4(), product_id=uuid4(), size=size, color="Black", color_hex=None,
        price=Decimal(price), sale_price=Decimal(sale_price) if sale_price else None,
        stock=stock, sku=None, is_available=True, inherits_price=None,
        created_at=NOW, updated_at=NOW,
    )


def test_legacy_size_sale_price_applies_to_that_size_only():
    medium, large = _legacy_variant("12", sale_price="35000.00"), _legacy_variant("14")
    product = _product(base_price=Decimal("50000.00"), variants=[medium, large])
    assert resolve_legacy_variant_pricing(product, medium, now=NOW) == (Decimal("35000.00"), Decimal("50000.00"))
    assert resolve_legacy_variant_pricing(product, large, now=NOW) == (Decimal("50000.00"), Decimal("50000.00"))


def test_legacy_size_sale_ignored_when_sale_off_or_not_lower():
    row = _legacy_variant("12", sale_price="35000.00")
    product = _product(base_price=Decimal("50000.00"), sale_enabled=False)
    assert resolve_legacy_variant_pricing(product, row, now=NOW)[0] == Decimal("50000.00")
    assert resolve_legacy_variant_pricing(product, row, sale_active=True)[0] == Decimal("35000.00")
    too_high = _legacy_variant("12", sale_price="50000.00")
    assert resolve_legacy_variant_pricing(_product(base_price=Decimal("50000.00")), too_high, now=NOW)[0] == Decimal("50000.00")


def test_legacy_rows_keep_product_level_compare_at_behaviour():
    row = _legacy_variant("12", price="40000.00")
    product = _product(base_price=Decimal("40000.00"), compare_at_price=Decimal("50000.00"))
    assert resolve_legacy_variant_pricing(product, row, now=NOW) == (Decimal("40000.00"), Decimal("50000.00"))
    product.sale_enabled = False
    assert resolve_legacy_variant_pricing(product, row, now=NOW) == (Decimal("50000.00"), Decimal("50000.00"))
    # A size sale below the compare-at reference still wins.
    product.sale_enabled = True
    row.sale_price = Decimal("30000.00")
    assert resolve_legacy_variant_pricing(product, row, now=NOW) == (Decimal("30000.00"), Decimal("50000.00"))


def test_product_response_prices_legacy_size_rows():
    product_id = uuid4()
    rows = [
        ProductVariantResponse.model_construct(
            id=uuid4(), product_id=product_id, size=size, color="Black", color_hex=None,
            price=Decimal("50000.00"), sale_price=Decimal(sale) if sale else None,
            compare_at_price=None, sale_type=None, stock=3, sku=None, is_available=True,
            inherits_price=None, created_at=NOW, updated_at=NOW,
        )
        for size, sale in (("10", None), ("12", "35000.00"), ("14", None))
    ]
    product = ProductResponse.model_construct(
        id=product_id, base_price=Decimal("50000.00"), compare_at_price=None,
        product_type="single", made_to_order=True, total_stock=0, sale_enabled=True,
        sale_type="clearance", sale_starts_at=None, sale_ends_at=None,
        variants=rows, variations=[],
    )
    product.generate_variants_from_variations()  # pyright: ignore[reportCallIssue]

    by_size = {v.size: v for v in product.variants}
    assert by_size["12"].price == Decimal("35000.00")
    assert by_size["12"].compare_at_price == Decimal("50000.00")
    assert by_size["12"].sale_type == "clearance"
    assert by_size["10"].price == Decimal("50000.00")
    assert by_size["10"].compare_at_price is None
    assert product.is_on_sale is True
    assert product.display_price == Decimal("35000.00")
    assert product.display_compare_at_price == Decimal("50000.00")


def test_cart_prices_legacy_size_row_with_sale():
    medium, large = _legacy_variant("12", sale_price="35000.00"), _legacy_variant("14")
    product = _product(base_price=Decimal("50000.00"), variants=[medium, large], sale_type="clearance")
    response = resolve_variant_response(product, str(medium.id))
    assert response.price == Decimal("35000.00")
    assert response.compare_at_price == Decimal("50000.00")
    assert response.sale_type == "clearance"
    assert resolve_cart_purchase_option(product, str(large.id))["price"] == 50000.0



def test_legacy_size_sale_survives_a_second_validation_pass():
    """FastAPI re-validates the returned response; the size sale must survive."""
    product_id = uuid4()
    rows = [
        ProductVariantResponse.model_construct(
            id=uuid4(), product_id=product_id, size=size, color="Black", color_hex=None,
            price=Decimal("50000.00"), sale_price=Decimal(sale) if sale else None,
            compare_at_price=None, sale_type=None, stock=3, sku=None, is_available=True,
            inherits_price=None, created_at=NOW, updated_at=NOW,
        )
        for size, sale in (("12", "35000.00"), ("14", None))
    ]
    product = ProductResponse.model_construct(
        id=product_id, base_price=Decimal("50000.00"), compare_at_price=None,
        product_type="single", made_to_order=True, total_stock=0, sale_enabled=True,
        sale_type="clearance", sale_starts_at=None, sale_ends_at=None,
        variants=rows, variations=[],
    )
    product.generate_variants_from_variations()  # pyright: ignore[reportCallIssue]
    product.generate_variants_from_variations()  # pyright: ignore[reportCallIssue]

    by_size = {v.size: v for v in product.variants}
    assert by_size["12"].price == Decimal("35000.00")
    assert by_size["12"].compare_at_price == Decimal("50000.00")
    assert by_size["12"].sale_type == "clearance"
    assert by_size["14"].price == Decimal("50000.00")
    assert by_size["14"].sale_type is None
    assert product.display_price == Decimal("35000.00")
