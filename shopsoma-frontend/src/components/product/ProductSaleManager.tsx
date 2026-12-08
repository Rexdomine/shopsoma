import { useCallback, useEffect, useMemo, useState } from 'react';
import { Loader2, Tag } from 'lucide-react';
import { productService } from '../../services/productService';
import { adminService } from '../../services/adminService';
import { formatAmount } from '../../utils/pricing';
import {
  fromLocalInputValue,
  resolveSaleStatus,
  toLocalInputValue,
  type SaleStatus,
} from '../../utils/sale';
import type {
  ProductSaleChange,
  ProductSaleSettings,
  ProductSaleUpdatePayload,
  SaleType,
} from '../../types';

export interface ProductSaleManagerProps {
  productId: string;
  /** Vendors manage their own products; admins can manage any product and see change history. */
  mode: 'vendor' | 'admin';
}

const toNumber = (value: unknown): number | null => {
  if (value === null || value === undefined || value === '') return null;
  const parsed = typeof value === 'number' ? value : parseFloat(String(value));
  return Number.isFinite(parsed) ? parsed : null;
};

const STATUS_STYLES: Record<SaleStatus, { label: string; className: string }> = {
  live: { label: 'Live', className: 'bg-green-100 text-green-800' },
  scheduled: { label: 'Scheduled', className: 'bg-blue-100 text-blue-800' },
  ended: { label: 'Ended', className: 'bg-gray-100 text-gray-700' },
  off: { label: 'Off', className: 'bg-gray-100 text-gray-700' },
};

const extractError = (error: unknown): string => {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: string };
    if (first?.msg) return first.msg.replace(/^Value error, /, '');
  }
  return 'Could not save sale settings. Please try again.';
};

const describeChange = (change: ProductSaleChange): string => {
  const next = change.new_values || {};
  const parts: string[] = [];
  if (typeof next.sale_enabled === 'boolean') parts.push(next.sale_enabled ? 'Sale on' : 'Sale off');
  if (typeof next.sale_type === 'string') parts.push(next.sale_type === 'clearance' ? 'Clearance' : 'Sale');
  const sizes = next.size_sale_prices as Record<string, string | null> | undefined;
  if (sizes && Object.keys(sizes).length > 0) {
    parts.push(`${Object.keys(sizes).length} size price${Object.keys(sizes).length === 1 ? '' : 's'}`);
  }
  return parts.join(' · ');
};

export default function ProductSaleManager({ productId, mode }: ProductSaleManagerProps) {
  const [settings, setSettings] = useState<ProductSaleSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);

  const [enabled, setEnabled] = useState(true);
  const [saleType, setSaleType] = useState<SaleType>('sale');
  const [startsAt, setStartsAt] = useState('');
  const [endsAt, setEndsAt] = useState('');
  const [sizePrices, setSizePrices] = useState<Record<string, string>>({});

  const hydrate = useCallback((raw: ProductSaleSettings) => {
    if (!raw || typeof raw !== 'object') throw new Error('Invalid sale settings response');
    const data: ProductSaleSettings = {
      ...raw,
      variations: Array.isArray(raw.variations)
        ? raw.variations.map((variation) => ({
            ...variation,
            sizes: Array.isArray(variation.sizes) ? variation.sizes : [],
          }))
        : [],
      legacy_sizes: Array.isArray(raw.legacy_sizes) ? raw.legacy_sizes : [],
      recent_changes: Array.isArray(raw.recent_changes) ? raw.recent_changes : [],
    };
    setSettings(data);
    setEnabled(data.sale_enabled);
    setSaleType(data.sale_type === 'clearance' ? 'clearance' : 'sale');
    setStartsAt(toLocalInputValue(data.sale_starts_at));
    setEndsAt(toLocalInputValue(data.sale_ends_at));
    const prices: Record<string, string> = {};
    data.variations.forEach((variation) =>
      variation.sizes.forEach((size) => {
        const value = toNumber(size.sale_price);
        prices[size.size_stock_id] = value === null ? '' : String(value);
      })
    );
    (data.legacy_sizes ?? []).forEach((size) => {
      const value = toNumber(size.sale_price);
      prices[size.variant_id] = value === null ? '' : String(value);
    });
    setSizePrices(prices);
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadError(null);
    // Deferred so a failing service call surfaces as a load error, never a
    // crash of the surrounding product editor.
    Promise.resolve()
      .then(() =>
        mode === 'admin'
          ? adminService.getProductSaleSettings(productId)
          : productService.getSaleSettings(productId)
      )
      .then((data) => {
        if (!cancelled) hydrate(data);
      })
      .catch(() => {
        if (!cancelled) setLoadError('Sale settings could not be loaded.');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [productId, mode, hydrate]);

  const currency = settings?.currency === 'USD' ? 'USD' : 'NGN';
  const status = resolveSaleStatus(enabled, fromLocalInputValue(startsAt), fromLocalInputValue(endsAt));
  const hasVariations = (settings?.variations.length ?? 0) > 0;
  const legacySizes = settings?.legacy_sizes ?? [];
  const sizeLabel = (size: { size?: string | null; color?: string | null }) =>
    [size.color, size.size].filter(Boolean).join(' / ') || 'One size';

  const validationError = useMemo(() => {
    if (!settings) return null;
    const start = fromLocalInputValue(startsAt);
    const end = fromLocalInputValue(endsAt);
    if (start && end && new Date(end) <= new Date(start)) {
      return 'The end date must be after the start date.';
    }
    for (const variation of settings.variations) {
      const regular = toNumber(variation.regular_price) ?? 0;
      for (const size of variation.sizes) {
        const raw = sizePrices[size.size_stock_id] ?? '';
        if (raw.trim() === '') continue;
        const value = toNumber(raw);
        if (value === null || value <= 0) {
          return `Enter a valid sale price for ${variation.title} / ${size.size}.`;
        }
        if (value >= regular) {
          return `Sale price for ${variation.title} / ${size.size} must be less than ${formatAmount(regular, currency)}.`;
        }
      }
    }
    for (const size of settings.legacy_sizes ?? []) {
      const raw = sizePrices[size.variant_id] ?? '';
      if (raw.trim() === '') continue;
      const value = toNumber(raw);
      const regular = toNumber(size.regular_price) ?? 0;
      if (value === null || value <= 0) {
        return `Enter a valid sale price for size ${sizeLabel(size)}.`;
      }
      if (value >= regular) {
        return `Sale price for size ${sizeLabel(size)} must be less than ${formatAmount(regular, currency)}.`;
      }
    }
    return null;
  }, [settings, startsAt, endsAt, sizePrices, currency]);

  const applyToColour = (variationId: string, value: string) => {
    const variation = settings?.variations.find((v) => v.id === variationId);
    if (!variation) return;
    setSizePrices((current) => {
      const next = { ...current };
      variation.sizes.forEach((size) => {
        next[size.size_stock_id] = value;
      });
      return next;
    });
  };

  const applyToAllLegacy = (value: string) => {
    setSizePrices((current) => {
      const next = { ...current };
      legacySizes.forEach((size) => {
        next[size.variant_id] = value;
      });
      return next;
    });
  };

  const handleSave = async () => {
    if (!settings || validationError) return;
    setSaving(true);
    setSaveError(null);
    setSavedMessage(null);
    const payload: ProductSaleUpdatePayload = {
      sale_enabled: enabled,
      sale_type: saleType,
      sale_starts_at: fromLocalInputValue(startsAt),
      sale_ends_at: fromLocalInputValue(endsAt),
      size_prices: settings.variations.flatMap((variation) =>
        variation.sizes.map((size) => ({
          size_stock_id: size.size_stock_id,
          sale_price: toNumber(sizePrices[size.size_stock_id]),
        }))
      ),
      ...(legacySizes.length > 0
        ? {
            variant_prices: legacySizes.map((size) => ({
              variant_id: size.variant_id,
              sale_price: toNumber(sizePrices[size.variant_id]),
            })),
          }
        : {}),
    };
    try {
      const updated =
        mode === 'admin'
          ? await adminService.updateProductSaleSettings(productId, payload)
          : await productService.updateSaleSettings(productId, payload);
      hydrate(updated);
      setSavedMessage('Sale settings saved. Changes are live on the shop now.');
    } catch (error) {
      setSaveError(extractError(error));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section
      className="bg-white rounded-xl border border-gray-200 shadow-sm mt-6"
      aria-labelledby="sale-settings-heading"
    >
      <div className="px-6 py-4 border-b border-gray-200 flex items-center justify-between gap-3">
        <div>
          <h2 id="sale-settings-heading" className="text-lg font-semibold text-gray-900 flex items-center gap-2">
            <Tag className="w-4 h-4" aria-hidden="true" /> Sale &amp; Clearance
          </h2>
          <p className="text-xs text-gray-500 mt-0.5">
            Sale changes go live straight away and don&apos;t need re-approval.
          </p>
        </div>
        {settings && (
          <span
            data-testid="sale-status"
            className={`text-xs font-medium px-2.5 py-1 rounded-full ${STATUS_STYLES[status].className}`}
          >
            {STATUS_STYLES[status].label}
          </span>
        )}
      </div>

      <div className="p-6 space-y-6">
        {loading && (
          <div className="flex items-center gap-2 text-sm text-gray-500">
            <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" /> Loading sale settings…
          </div>
        )}
        {!loading && loadError && <p className="text-sm text-red-600">{loadError}</p>}

        {!loading && settings && (
          <>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <label className="flex items-center gap-3 text-sm font-medium text-gray-800">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(event) => setEnabled(event.target.checked)}
                  className="h-4 w-4 rounded border-gray-300 text-[#105E53] focus:ring-[#105E53]"
                  aria-label="Sale is on"
                />
                Sale is on
              </label>
              <div>
                <label htmlFor="sale-type" className="block text-sm font-medium text-gray-700 mb-1">
                  Sale type
                </label>
                <select
                  id="sale-type"
                  value={saleType}
                  onChange={(event) => setSaleType(event.target.value as SaleType)}
                  className="w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm"
                >
                  <option value="sale">Sale (normal returns apply)</option>
                  <option value="clearance">Clearance (final sale, no returns)</option>
                </select>
              </div>
              <div>
                <label htmlFor="sale-starts-at" className="block text-sm font-medium text-gray-700 mb-1">
                  Starts (optional)
                </label>
                <input
                  id="sale-starts-at"
                  type="datetime-local"
                  value={startsAt}
                  onChange={(event) => setStartsAt(event.target.value)}
                  className="w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm"
                />
              </div>
              <div>
                <label htmlFor="sale-ends-at" className="block text-sm font-medium text-gray-700 mb-1">
                  Ends (optional)
                </label>
                <input
                  id="sale-ends-at"
                  type="datetime-local"
                  value={endsAt}
                  onChange={(event) => setEndsAt(event.target.value)}
                  className="w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm"
                />
              </div>
            </div>

            {hasVariations ? (
              <div className="space-y-5">
                <p className="text-xs text-gray-500">
                  Set a sale price on the sizes you want on sale. Leave a size blank to keep it at its regular
                  price (or its colour&apos;s sale price, if one is set in the product editor).
                </p>
                {settings.variations.map((variation) => (
                  <div key={variation.id} className="border border-gray-200 rounded-lg">
                    <div className="px-4 py-3 bg-gray-50 rounded-t-lg flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        {variation.color_hex && (
                          <span
                            className="inline-block w-3.5 h-3.5 rounded-full border border-gray-300"
                            style={{ backgroundColor: variation.color_hex }}
                            aria-hidden="true"
                          />
                        )}
                        <span className="text-sm font-semibold text-gray-900">{variation.title}</span>
                        <span className="text-xs text-gray-500">
                          Regular {formatAmount(toNumber(variation.regular_price) ?? 0, currency)}
                          {toNumber(variation.colour_sale_price) !== null &&
                            ` · Colour sale ${formatAmount(toNumber(variation.colour_sale_price) ?? 0, currency)}`}
                        </span>
                        {!variation.is_active && <span className="text-xs text-amber-700">(inactive)</span>}
                      </div>
                      {variation.sizes.length > 1 && (
                        <label className="flex items-center gap-2 text-xs text-gray-600">
                          All sizes
                          <input
                            type="number"
                            min="0"
                            step="0.01"
                            inputMode="decimal"
                            placeholder="Sale price"
                            aria-label={`Sale price for all ${variation.title} sizes`}
                            onBlur={(event) => {
                              if (event.target.value !== '') {
                                applyToColour(variation.id, event.target.value);
                                event.target.value = '';
                              }
                            }}
                            className="w-28 rounded-md border border-gray-200 px-2 py-1 text-sm"
                          />
                        </label>
                      )}
                    </div>
                    {variation.sizes.length === 0 ? (
                      <p className="px-4 py-3 text-xs text-gray-500">This colour has no sizes.</p>
                    ) : (
                      <table className="w-full text-sm">
                        <thead>
                          <tr className="text-left text-xs text-gray-500">
                            <th className="px-4 py-2 font-medium">Size</th>
                            <th className="px-4 py-2 font-medium">Stock</th>
                            <th className="px-4 py-2 font-medium">Sale price ({currency})</th>
                          </tr>
                        </thead>
                        <tbody>
                          {variation.sizes.map((size) => (
                            <tr key={size.size_stock_id} className="border-t border-gray-100">
                              <td className="px-4 py-2 font-medium text-gray-900">{size.size}</td>
                              <td className="px-4 py-2 text-gray-600">{size.stock}</td>
                              <td className="px-4 py-2">
                                <div className="flex items-center gap-2">
                                  <input
                                    type="number"
                                    min="0"
                                    step="0.01"
                                    inputMode="decimal"
                                    value={sizePrices[size.size_stock_id] ?? ''}
                                    onChange={(event) =>
                                      setSizePrices((current) => ({
                                        ...current,
                                        [size.size_stock_id]: event.target.value,
                                      }))
                                    }
                                    placeholder="No sale"
                                    aria-label={`Sale price for ${variation.title} ${size.size}`}
                                    className="w-32 rounded-md border border-gray-200 px-2 py-1 text-sm"
                                  />
                                  {(sizePrices[size.size_stock_id] ?? '') !== '' && (
                                    <button
                                      type="button"
                                      onClick={() =>
                                        setSizePrices((current) => ({ ...current, [size.size_stock_id]: '' }))
                                      }
                                      className="text-xs text-gray-500 hover:text-gray-800 underline"
                                    >
                                      Clear
                                    </button>
                                  )}
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                ))}
              </div>
            ) : legacySizes.length > 0 ? (
              <div className="space-y-3" data-testid="legacy-sizes">
                <p className="text-xs text-gray-500">
                  Set a sale price on the sizes you want on sale. Leave a size blank to keep it at its regular price.
                </p>
                <div className="border border-gray-200 rounded-lg">
                  <div className="px-4 py-3 bg-gray-50 rounded-t-lg flex flex-wrap items-center justify-between gap-2">
                    <span className="text-sm font-semibold text-gray-900">Sizes</span>
                    {legacySizes.length > 1 && (
                      <label className="flex items-center gap-2 text-xs text-gray-600">
                        All sizes
                        <input
                          type="number"
                          min="0"
                          step="0.01"
                          inputMode="decimal"
                          placeholder="Sale price"
                          aria-label="Sale price for all sizes"
                          onBlur={(event) => {
                            if (event.target.value !== '') {
                              applyToAllLegacy(event.target.value);
                              event.target.value = '';
                            }
                          }}
                          className="w-28 rounded-md border border-gray-200 px-2 py-1 text-sm"
                        />
                      </label>
                    )}
                  </div>
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="text-left text-xs text-gray-500">
                        <th className="px-4 py-2 font-medium">Size</th>
                        <th className="px-4 py-2 font-medium">Stock</th>
                        <th className="px-4 py-2 font-medium">Regular ({currency})</th>
                        <th className="px-4 py-2 font-medium">Sale price ({currency})</th>
                      </tr>
                    </thead>
                    <tbody>
                      {legacySizes.map((size) => (
                        <tr key={size.variant_id} className="border-t border-gray-100">
                          <td className="px-4 py-2 font-medium text-gray-900">{sizeLabel(size)}</td>
                          <td className="px-4 py-2 text-gray-600">{size.stock}</td>
                          <td className="px-4 py-2 text-gray-600">
                            {formatAmount(toNumber(size.regular_price) ?? 0, currency)}
                          </td>
                          <td className="px-4 py-2">
                            <div className="flex items-center gap-2">
                              <input
                                type="number"
                                min="0"
                                step="0.01"
                                inputMode="decimal"
                                value={sizePrices[size.variant_id] ?? ''}
                                onChange={(event) =>
                                  setSizePrices((current) => ({
                                    ...current,
                                    [size.variant_id]: event.target.value,
                                  }))
                                }
                                placeholder="No sale"
                                aria-label={`Sale price for size ${sizeLabel(size)}`}
                                className="w-32 rounded-md border border-gray-200 px-2 py-1 text-sm"
                              />
                              {(sizePrices[size.variant_id] ?? '') !== '' && (
                                <button
                                  type="button"
                                  onClick={() => setSizePrices((current) => ({ ...current, [size.variant_id]: '' }))}
                                  className="text-xs text-gray-500 hover:text-gray-800 underline"
                                >
                                  Clear
                                </button>
                              )}
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : (
              <p className="text-xs text-gray-500">
                This product has no sizes or colours. Its sale price is the product&apos;s selling price with the
                original price set under Pricing. The switch, sale type and dates above control when that sale is shown.
              </p>
            )}

            {saleType === 'clearance' && (
              <p className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-md px-3 py-2">
                Clearance items are final sale. Customers see &ldquo;Final sale – no returns&rdquo; before they buy and
                can&apos;t request a return for them.
              </p>
            )}

            {(validationError || saveError) && (
              <p role="alert" className="text-sm text-red-600">
                {validationError || saveError}
              </p>
            )}
            {savedMessage && !saveError && (
              <p role="status" className="text-sm text-green-700">
                {savedMessage}
              </p>
            )}

            <div className="flex justify-end">
              <button
                type="button"
                onClick={handleSave}
                disabled={saving || Boolean(validationError)}
                className="inline-flex items-center gap-2 rounded-lg bg-[#105E53] px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
              >
                {saving && <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" />}
                Save sale settings
              </button>
            </div>

            {mode === 'admin' && (
              <div className="border-t border-gray-200 pt-4">
                <h3 className="text-sm font-semibold text-gray-900 mb-2">Recent sale changes</h3>
                {settings.recent_changes.length === 0 ? (
                  <p className="text-xs text-gray-500">No sale changes yet.</p>
                ) : (
                  <ul className="space-y-1.5" data-testid="sale-history">
                    {settings.recent_changes.map((change) => (
                      <li key={change.id} className="text-xs text-gray-700">
                        <span className="font-medium">
                          {new Date(change.changed_at).toLocaleString()}
                        </span>{' '}
                        · {change.actor_role === 'admin' ? 'Admin' : 'Brand'} · {describeChange(change)}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
