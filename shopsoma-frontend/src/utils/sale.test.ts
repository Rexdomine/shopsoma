import { describe, expect, it } from 'vitest';
import {
  cartItemSaleType,
  fromLocalInputValue,
  isFinalSaleItem,
  isFinalSaleOrderLine,
  promoEligibleItems,
  resolveSaleStatus,
  toLocalInputValue,
} from './sale';
import type { CartItem } from '../types/cart';
import type { Product, ProductVariant } from '../types';

const product = (overrides: Partial<Product> = {}): Product =>
  ({
    id: 'p1',
    title: 'Wrap Dress',
    base_price: 30000,
    currency: 'NGN',
    sale_type: 'sale',
    ...overrides,
  }) as Product;

const item = (
  variant: Partial<ProductVariant> | undefined,
  price: number,
  productOverrides: Partial<Product> = {}
): CartItem =>
  ({
    id: 'c1',
    product_id: 'p1',
    product: product(productOverrides),
    variant: variant as ProductVariant,
    quantity: 1,
    price,
    subtotal: price,
  }) as CartItem;

describe('cartItemSaleType (SOMA-34)', () => {
  it('uses the API sale type on the variant', () => {
    expect(cartItemSaleType(item({ id: 'v', price: 20000, sale_type: 'clearance' }, 20000))).toBe('clearance');
  });

  it('derives the sale type from a discounted compare-at price', () => {
    const line = item({ id: 'v', price: 20000, compare_at_price: 30000 }, 20000, { sale_type: 'clearance' });
    expect(cartItemSaleType(line)).toBe('clearance');
    expect(isFinalSaleItem(line)).toBe(true);
  });

  it('treats full-price lines as promo eligible', () => {
    const full = item({ id: 'v2', price: 30000 }, 30000);
    const sale = item({ id: 'v1', price: 20000, compare_at_price: 30000 }, 20000);
    expect(cartItemSaleType(full)).toBeNull();
    expect(promoEligibleItems([full, sale])).toEqual([full]);
  });

  it('uses the product display compare price for single products', () => {
    const line = item({ id: 'default-p1', price: 20000 }, 20000, { display_compare_at_price: 30000 });
    expect(cartItemSaleType(line)).toBe('sale');
  });
});

describe('isFinalSaleOrderLine', () => {
  it('only flags clearance lines', () => {
    expect(isFinalSaleOrderLine({ sale_type: 'clearance' })).toBe(true);
    expect(isFinalSaleOrderLine({ sale_type: 'sale' })).toBe(false);
    expect(isFinalSaleOrderLine(null)).toBe(false);
  });
});

describe('sale schedule helpers', () => {
  const now = new Date('2026-12-10T12:00:00Z');

  it('resolves the status from the switch and window', () => {
    expect(resolveSaleStatus(false, null, null, now)).toBe('off');
    expect(resolveSaleStatus(true, '2026-12-11T00:00:00Z', null, now)).toBe('scheduled');
    expect(resolveSaleStatus(true, null, '2026-12-10T12:00:00Z', now)).toBe('ended');
    expect(resolveSaleStatus(true, '2026-12-01T00:00:00Z', '2026-12-31T00:00:00Z', now)).toBe('live');
  });

  it('round-trips datetime-local values', () => {
    const local = toLocalInputValue('2026-12-10T12:30:00Z');
    expect(local).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
    expect(fromLocalInputValue(local)).toBe('2026-12-10T12:30:00.000Z');
    expect(fromLocalInputValue('')).toBeNull();
    expect(toLocalInputValue(null)).toBe('');
  });
});
