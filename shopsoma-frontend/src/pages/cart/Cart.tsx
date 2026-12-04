import { useCallback, useEffect, useMemo, useState } from 'react';
import { Minus, Plus } from 'lucide-react';
import { useNavigate, Link } from 'react-router-dom';
import Layout from '../../components/layout/Layout';
import { productService } from '../../services/productService';
import { CartService } from '../../services/cartService';
import type { Product, ProductVariant } from '../../types';
import type { CartItem, CartValidationItem } from '../../types/cart';
import { IMAGE_CONFIG, ROUTES } from '../../config/constants';
import ProductCard from '../../components/products/ProductCard';
import SaleBadge, { FINAL_SALE_NOTICE } from '../../components/products/SaleBadge';
import { cartItemSaleType, isFinalSaleItem } from '../../utils/sale';
import { useCartStore } from '../../store/cartStore';
import { useWishlistActions } from '../../hooks/useWishlistActions';
import EditVariantModal from '../../components/modals/EditVariantModal';
import { usePreferenceStore } from '../../store/preferenceStore';
import { useCurrencyStore } from '../../store/currencyStore';
import { convertCurrencyWithRates, formatAmount, formatPriceWithConversion, type Currency } from '../../utils/pricing';
import { getProductImageSource } from '../../utils/productImages';

export default function Cart() {
  const navigate = useNavigate();
  const cart = useCartStore((state) => state.cart);
  const updateQuantity = useCartStore((state) => state.updateQuantity);
  const updateVariant = useCartStore((state) => state.updateVariant);
  const removeItem = useCartStore((state) => state.removeItem);
  const preferredCurrency = usePreferenceStore((state) => state.currency);
  const exchangeRates = useCurrencyStore((state) => state.exchangeRates);
  const { favorites, toggleFavorite } = useWishlistActions();

  const [recommended, setRecommended] = useState<Product[]>([]);
  const [validationItems, setValidationItems] = useState<CartValidationItem[]>([]);
  const [isValidatingStock, setIsValidatingStock] = useState(false);
  const [editingItem, setEditingItem] = useState<{
    itemId: string;
    product: Product;
    variant: ProductVariant;
  } | null>(null);

  const itemValidationKey = (productId: string, variantId?: string | null) =>
    `${productId}:${!variantId || variantId.startsWith('default-') ? '' : variantId}`;

  const validateCartStock = useCallback(async (items: CartItem[]): Promise<CartValidationItem[]> => {
    if (items.length === 0) {
      setValidationItems([]);
      return [];
    }
    setIsValidatingStock(true);
    try {
      if (typeof CartService.validateCartItemsWithServer === 'function') {
        const result = await CartService.validateCartItemsWithServer(items);
        setValidationItems(result.items);
        return result.items;
      }
      const localIssues = CartService.getLocalCartValidationIssues(items);
      setValidationItems(localIssues);
      return localIssues;
    } catch {
      const localIssues =
        typeof CartService.getLocalCartValidationIssues === 'function'
          ? CartService.getLocalCartValidationIssues(items)
          : [];
      setValidationItems(localIssues);
      return localIssues;
    } finally {
      setIsValidatingStock(false);
    }
  }, []);

  useEffect(() => {
    void validateCartStock(cart.items);
  }, [cart.items, validateCartStock]);

  const validationByKey = useMemo(() => {
    const map = new Map<string, CartValidationItem>();
    for (const item of validationItems) {
      map.set(itemValidationKey(item.product_id, item.variant_id), item);
    }
    return map;
  }, [validationItems]);

  const stockIssues = useMemo(() => {
    const serverIssues = validationItems.filter((item) => !item.is_in_stock);
    if (serverIssues.length > 0) return serverIssues;
    return typeof CartService.getLocalCartValidationIssues === 'function'
      ? CartService.getLocalCartValidationIssues(cart.items)
      : [];
  }, [validationItems, cart.items]);

  const hasStockIssues = stockIssues.length > 0;

  const subtotalInSelectedCurrency = cart.items.reduce((sum, item) => {
    return sum + convertCurrencyWithRates(
      item.subtotal,
      item.product.currency || 'NGN',
      preferredCurrency,
      exchangeRates
    );
  }, 0);


  useEffect(() => {
    const load = async () => {
      try {
        const response = await productService.getProducts({ page_size: 6 });
        setRecommended(response.products);
      } catch (err) {
        console.error('Failed to load recommended', err);
      }
    };
    load();
  }, []);

  const handleQuantityChange = (itemId: string, direction: 'inc' | 'dec') => {
    const item = cart.items.find((i) => i.id === itemId);
    if (!item) return;

    const newQuantity = direction === 'inc' ? item.quantity + 1 : Math.max(1, item.quantity - 1);
    updateQuantity({ itemId, quantity: newQuantity });
  };

  const handleRemoveItem = (itemId: string) => {
    removeItem(itemId);
  };

  const handleEditVariant = (itemId: string) => {
    const item = cart.items.find((i) => i.id === itemId);
    if (!item) return;

    setEditingItem({
      itemId,
      product: item.product,
      variant: item.variant,
    });
  };

  const handleSaveVariant = (newVariant: ProductVariant) => {
    if (!editingItem) return;

    // Update variant in place (preserves order)
    updateVariant({
      itemId: editingItem.itemId,
      newVariant,
    });

    setEditingItem(null);
  };

  const handleContinueShopping = () => {
    navigate(ROUTES.PRODUCTS);
  };


  const handleCheckout = async () => {
    if (cart.items.length === 0 || isValidatingStock) return;
    const latest = await validateCartStock(cart.items);
    const latestIssues = latest.filter((entry) => !entry.is_in_stock);
    if (latestIssues.length > 0 || CartService.getLocalCartValidationIssues(cart.items).length > 0) {
      return;
    }
    navigate(ROUTES.CHECKOUT);
  };

  return (
    <Layout>


      <section className="bg-white py-12 lg:py-16">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
          <h1 className="text-2xl font-display font-semibold text-center text-dark tracking-wide mb-12">
            Shopping Bag
          </h1>
          {cart.items.length === 0 ? (
            <div className="py-24 flex flex-col items-center text-center gap-6">
              <div className="w-16 h-16 bg-[#f0f4f2] flex items-center justify-center text-primary text-2xl font-semibold border border-gray-200">
                !
              </div>
              <div className="space-y-2">
                <p className="text-sm uppercase tracking-[0.3em] text-gray-400">Shopping Bag Empty</p>
                <p className="text-gray-500">You currently have no items in your shopping bag.</p>
              </div>
              <Link
                to={ROUTES.PRODUCTS}
                className="px-8 py-3 bg-primary text-white text-sm font-semibold hover:bg-primary-dark transition border border-primary"
              >
                Go to Shop
              </Link>
            </div>
          ) : (
            <>
          <div className="grid grid-cols-1 lg:grid-cols-[1fr_320px] gap-10">
            <div className="space-y-6">
              {cart.items.map((item) => {
                const imageSource = getProductImageSource(item.product);
                const brand = item.product.vendor_name ?? 'Shopsoma Collective';
                const category = item.product.category_name ?? '';
                const itemValidation = validationByKey.get(
                  itemValidationKey(item.product_id, item.variant?.id),
                );
                const localItemIssues =
                  typeof CartService.getLocalCartValidationIssues === 'function'
                    ? CartService.getLocalCartValidationIssues([item])
                    : [];
                const activeIssue =
                  itemValidation && !itemValidation.is_in_stock
                    ? itemValidation
                    : localItemIssues[0];
                const maxAvailable =
                  itemValidation && !itemValidation.made_to_order
                    ? itemValidation.available_stock
                    : !item.product.made_to_order && typeof item.variant?.stock === 'number'
                      ? item.variant.stock
                      : undefined;
                const canIncrement =
                  typeof maxAvailable !== 'number' || item.quantity < maxAvailable;

                const showMoveToWishlist = !favorites.has(item.product_id);
                return (
                  <article key={item.id} className="border-b border-gray-200 pb-6">
                    <div className="flex flex-col sm:flex-row gap-6">
                      <div className="w-36 h-36 bg-[#f5f7f8] overflow-hidden border border-gray-200">
                        <img
                          key={`${imageSource?.src}:${imageSource?.fallbackSrc}`}
                          src={imageSource?.src || IMAGE_CONFIG.PLACEHOLDER}
                          alt={item.product.title}
                          className="w-full h-full object-cover"
                          onError={(event) => {
                            const image = event.currentTarget;
                            if (imageSource?.fallbackSrc && image.dataset.fallbackApplied !== 'true') {
                              image.dataset.fallbackApplied = 'true';
                              image.src = imageSource.fallbackSrc;
                            } else if (image.getAttribute('src') !== IMAGE_CONFIG.PLACEHOLDER) {
                              image.src = IMAGE_CONFIG.PLACEHOLDER;
                            }
                          }}
                        />
                      </div>
                      <div className="flex-1 space-y-2">
                        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                          <div>
                            <p className="text-[11px] uppercase tracking-[0.3em] text-gray-400">
                              {brand}
                            </p>
                            <h2 className="text-lg font-display font-semibold text-dark break-words">
                              {item.product.title}
                            </h2>
                            <p className="text-sm text-gray-500">{category}</p>
                          </div>
                          <div className="inline-flex items-center border border-gray-300 self-start sm:self-auto">
                            <button
                              type="button"
                              className="px-3 py-1 text-gray-500 hover:text-primary"
                              onClick={() => handleQuantityChange(item.id, 'dec')}
                            >
                              <Minus className="w-4 h-4" />
                            </button>
                            <span className="px-4 py-1 text-sm font-semibold">{item.quantity}</span>
                            <button
                              type="button"
                              disabled={!canIncrement}
                              className="px-3 py-1 text-gray-500 hover:text-primary disabled:opacity-40 disabled:cursor-not-allowed"
                              onClick={() => handleQuantityChange(item.id, 'inc')}
                            >
                              <Plus className="w-4 h-4" />
                            </button>
                          </div>
                        </div>
                        <div className="text-sm text-gray-600 space-y-1">
                          <p>Size: {item.variant.size}</p>
                          <p>Color: {item.variant.color}</p>
                        </div>
                        {cartItemSaleType(item) && (
                          <div className="flex flex-wrap items-center gap-2" data-testid="cart-sale-line">
                            <SaleBadge saleType={cartItemSaleType(item)} />
                            {isFinalSaleItem(item) && (
                              <span className="text-xs font-medium text-amber-800">{FINAL_SALE_NOTICE}</span>
                            )}
                          </div>
                        )}
                        {activeIssue && (
                          <p
                            role="alert"
                            className="text-xs font-medium text-red-700 bg-red-50 border border-red-200 px-3 py-2 rounded-sm"
                          >
                            {activeIssue.message || `${item.product.title} is out of stock.`}
                          </p>
                        )}
                        <div className="flex items-center justify-between pt-2 text-sm">
                          {showMoveToWishlist ? (
                            <button
                              type="button"
                              className="text-primary underline"
                              onClick={() => toggleFavorite(item.product_id)}
                            >
                              Move to Wishlist
                            </button>
                          ) : (
                            <span className="text-xs uppercase tracking-[0.2em] text-gray-400">
                              Already in Wishlist
                            </span>
                          )}
                          <span className="text-base font-semibold text-dark">
                            {formatPriceWithConversion(
                              item.subtotal,
                              item.product.currency || 'NGN',
                              preferredCurrency,
                              exchangeRates
                            )}
                          </span>
                        </div>
                        <div className="flex items-center justify-end gap-3 pt-2">
                          <button
                            type="button"
                            onClick={() => handleEditVariant(item.id)}
                            className="px-5 py-2 border border-gray-300 text-xs font-semibold text-gray-600 hover:border-primary hover:text-primary transition"
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            className="h-9 w-9 border border-gray-300 text-sm text-gray-500 hover:text-red-500"
                            aria-label="Remove item"
                            onClick={() => handleRemoveItem(item.id)}
                          >
                            ×
                          </button>
                        </div>
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>

            <aside className="space-y-6">
              <div className="border border-gray-200 p-6 space-y-4">
                <h3 className="text-sm font-semibold tracking-[0.3em] text-gray-500 uppercase">
                  Order Summary
                </h3>
                <div className="text-sm space-y-2">
                  <SummaryRow
                    label="Subtotal"
                    value={subtotalInSelectedCurrency}
                    currency={preferredCurrency}
                  />
                  <div className="flex items-center justify-between text-xs text-gray-400 italic">
                    <span>Shipping</span>
                    <span>Calculated at checkout</span>
                  </div>
                  <div className="flex items-center justify-between text-xs text-gray-400 italic">
                    <span>Tax (VAT 7.5%)</span>
                    <span>Calculated at checkout</span>
                  </div>
                </div>
                <div className="border-t border-gray-200 pt-4">
                  <SummaryRow
                    label="Estimated Total"
                    value={subtotalInSelectedCurrency}
                    bold
                    currency={preferredCurrency}
                  />
                </div>
                <div className="space-y-3 pt-2">
                  {hasStockIssues && (
                    <div
                      role="alert"
                      className="rounded-sm border border-red-200 bg-red-50 p-3 text-xs text-red-800 space-y-1"
                    >
                      <p className="font-semibold">
                        Remove or adjust out-of-stock items before checking out.
                      </p>
                      <ul className="list-disc pl-4 space-y-0.5">
                        {stockIssues.map((issue) => (
                          <li key={`${issue.product_id}-${issue.variant_id || 'base'}`}>
                            {issue.message || `${issue.product_title || 'Item'} is out of stock.`}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  <button
                    type="button"
                    onClick={() => void handleCheckout()}
                    disabled={cart.items.length === 0 || isValidatingStock || hasStockIssues}
                    className="w-full bg-primary text-white py-3 text-sm font-semibold hover:bg-primary-dark transition disabled:opacity-50 disabled:cursor-not-allowed border border-primary"
                  >
                    {isValidatingStock ? 'Checking stock…' : 'Proceed to Checkout'}
                  </button>
                  <button
                    type="button"
                    onClick={handleContinueShopping}
                    className="w-full border border-gray-300 text-sm font-semibold py-3 text-gray-700 hover:border-primary hover:text-primary transition"
                  >
                    Continue Shopping
                  </button>
                </div>
              </div>

              <Accordion title="Returns" content="Complimentary returns within 7 days of delivery." />
              <Accordion title="Secure Payment" content="Transactions are encrypted and secured." />
              <Accordion title="Need Help?" content="Reach support@shopsoma.com or +234 800 000 0000." />
            </aside>
          </div>

          {recommended.length > 0 && (
            <div className="mt-16">
              <p className="text-xs uppercase tracking-[0.3em] text-gray-400 mb-6">Recommended</p>
              <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-5 gap-4">
                {recommended.slice(0, 5).map((product) => (
                  <ProductCard key={product.id} product={product} />
                ))}
              </div>
            </div>
          )}
          </>
          )}
        </div>
      </section>

      {editingItem && (
        <EditVariantModal
          open={true}
          product={editingItem.product}
          currentVariant={editingItem.variant}
          onClose={() => setEditingItem(null)}
          onSave={handleSaveVariant}
        />
      )}
    </Layout>
  );
}

function SummaryRow({
  label,
  value,
  bold,
  currency,
}: {
  label: string;
  value: number;
  bold?: boolean;
  currency: Currency;
}) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-sm text-gray-500">{label}</span>
      <span className={`text-sm ${bold ? 'font-semibold text-dark' : 'text-gray-700'}`}>
        {formatAmount(value, currency)}
      </span>
    </div>
  );
}

function Accordion({ title, content }: { title: string; content: string }) {
  return (
    <details className="border border-gray-200 px-4 py-3">
      <summary className="flex items-center justify-between text-sm font-semibold text-gray-700 cursor-pointer">
        {title}
        <span className="text-primary">+</span>
      </summary>
      <p className="mt-2 text-sm text-gray-500">{content}</p>
    </details>
  );
}
