import type { CartItem } from '../types/cart';
import type { SaleType } from '../types';

const toNumber = (value: unknown): number | null => {
  if (value === null || value === undefined || value === '') return null;
  const parsed = typeof value === 'number' ? value : parseFloat(String(value));
  return Number.isFinite(parsed) ? parsed : null;
};

/**
 * Sale type of a cart line priced at a live sale price, or null at full price (SOMA-34).
 * The backend remains authoritative: it re-prices every line and excludes sale
 * lines from promo discounts at checkout.
 */
export function cartItemSaleType(item: CartItem): SaleType | null {
  const variant = item.variant;
  if (variant?.sale_type === 'sale' || variant?.sale_type === 'clearance') {
    return variant.sale_type;
  }
  const price = toNumber(item.price) ?? toNumber(variant?.price);
  if (price === null) return null;
  const productSaleType: SaleType = item.product?.sale_type === 'clearance' ? 'clearance' : 'sale';

  const variantCompare = toNumber(variant?.compare_at_price);
  if (variantCompare !== null && variantCompare > price) return productSaleType;

  const isDefaultVariant = !variant || String(variant.id || '').startsWith('default-');
  if (isDefaultVariant) {
    const displayCompare = toNumber(item.product?.display_compare_at_price);
    if (displayCompare !== null && displayCompare > price) return productSaleType;
  }
  return null;
}

export function isFinalSaleItem(item: CartItem): boolean {
  return cartItemSaleType(item) === 'clearance';
}

/** Cart items a promo code may discount (everything not on sale). */
export function promoEligibleItems(items: CartItem[]): CartItem[] {
  return items.filter((item) => cartItemSaleType(item) === null);
}

export const PROMO_EXCLUDES_SALE_MESSAGE = "Promo codes can't be used on sale or clearance items";

/** Whether an order line was bought as clearance (final sale, no returns). */
export function isFinalSaleOrderLine(variantDetails?: Record<string, unknown> | null): boolean {
  return variantDetails?.sale_type === 'clearance';
}

// ---------------------------------------------------------------------------
// Sale settings form helpers
// ---------------------------------------------------------------------------

export type SaleStatus = 'live' | 'scheduled' | 'ended' | 'off';

/** ISO string -> value for <input type="datetime-local"> in the viewer's timezone. */
export const toLocalInputValue = (iso?: string | null): string => {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
};

export const fromLocalInputValue = (value: string): string | null => {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
};

export const resolveSaleStatus = (
  enabled: boolean,
  startsAt: string | null,
  endsAt: string | null,
  now: Date = new Date()
): SaleStatus => {
  if (!enabled) return 'off';
  if (startsAt && new Date(startsAt) > now) return 'scheduled';
  if (endsAt && new Date(endsAt) <= now) return 'ended';
  return 'live';
};
