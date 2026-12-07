import {
  getShippingProviderSettings,
  getPublicCheckoutHoldSettings,
  type ShippingProviderSettings,
  type CheckoutHoldSettings,
} from '../../services/settingsService';
import { useCallback, useState, useEffect, useRef } from 'react';
import { AlertTriangle, X } from 'lucide-react';
import { flushSync } from 'react-dom';
import { buildPaystackWidgetConfig, type PaymentGateway, type InitializePaymentResponse } from '../../services/paymentService';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import Layout from '../../components/layout/Layout';
import { ROUTES } from '../../config/constants';
import { NIGERIA_STATES } from '../../config/nigeriaStates';
import { checkoutService, type Address, type ShippingRate, type OrderReview, type CreateAddressData, type CheckoutEstimate, type CheckoutQuote, type Order } from '../../services/checkoutService';
import {
  fetchAddressSuggestions,
  resolveAddressSuggestion,
  normalizeNigerianState,
  normalizeCountryName,
  type AddressSuggestion,
  type NormalizedGoogleAddress,
} from '../../services/googleMapsAutocomplete';
import { CartService } from '../../services/cartService';
import type { CartValidationItem } from '../../types/cart';
import { paymentService } from '../../services/paymentService';
import { useAuth } from '../../context/AuthContext';
import { usePreferenceStore } from '../../store/preferenceStore';
import { useCurrencyStore } from '../../store/currencyStore';
import { useCartStore } from '../../store/cartStore';
import { PROMO_EXCLUDES_SALE_MESSAGE, isFinalSaleItem, promoEligibleItems } from '../../utils/sale';
import { convertCurrencyWithRates, formatPriceWithConversion, type Currency } from '../../utils/pricing';
import { loadStripe } from '@stripe/stripe-js';
import { Elements } from '@stripe/react-stripe-js';
import StripePaymentForm from '../../components/payment/StripePaymentForm';
import CheckoutEstimateSelector from './CheckoutEstimateSelector';
import { clearStoredCheckoutCapability, saveCheckoutCapability } from '../../utils/checkoutCapability';

// Declare Paystack type
declare global {
  interface Window {
    PaystackPop: any;
  }
}

type Step = 'email' | 'address' | 'shipping' | 'payment';

interface NewAddress {
  full_name: string;
  phone_number: string;
  address_line1: string;
  address_line2?: string;
  house_number?: string;
  city: string;
  state: string;
  postal_code?: string;
  country: string;
  address_type: 'shipping' | 'billing';
  is_default: boolean;
}

const SUPPORTED_CHECKOUT_COUNTRIES = [
  { name: 'Nigeria', iso2: 'NG' },
  { name: 'Ghana', iso2: 'GH' },
  { name: 'United States', iso2: 'US' },
  { name: 'United Kingdom', iso2: 'GB' },
  { name: 'Canada', iso2: 'CA' },
  { name: 'South Africa', iso2: 'ZA' },
  { name: 'Kenya', iso2: 'KE' },
  { name: 'United Arab Emirates', iso2: 'AE' },
  { name: 'France', iso2: 'FR' },
  { name: 'Germany', iso2: 'DE' },
] as const;

const isNigerianCountry = (raw?: string): boolean => {
  const lower = (raw || '').trim().toLowerCase();
  return !lower || lower === 'nigeria' || lower === 'ng' || lower === 'nga';
};

const isSupportedDhlDestinationCountry = (raw?: string): boolean => {
  const lower = (raw || '').trim().toLowerCase();
  if (!lower) return false;
  if (isNigerianCountry(lower)) return true;
  return SUPPORTED_CHECKOUT_COUNTRIES.some(
    c => c.name.toLowerCase() === lower || c.iso2.toLowerCase() === lower
  );
};

const resolveCountryIso2 = (raw?: string): string => {
  const lower = (raw || '').trim().toLowerCase();
  const match = SUPPORTED_CHECKOUT_COUNTRIES.find(
    c => c.name.toLowerCase() === lower || c.iso2.toLowerCase() === lower
  );
  return match?.iso2 || 'NG';
};

// International destinations where DHL Express cannot rate/book without a real
// postal code (an empty value falls back to "00000" and DHL returns no service).
const INTERNATIONAL_POSTAL_CODE_COUNTRIES = new Set(['US', 'GB', 'CA', 'ZA', 'FR', 'DE']);

const isInternationalPostalCodeCountry = (raw?: string): boolean =>
  !isNigerianCountry(raw) && INTERNATIONAL_POSTAL_CODE_COUNTRIES.has(resolveCountryIso2(raw));

const ALL_PAYMENT_OPTIONS: { id: PaymentGateway; name: string; icon: string; supportedCurrencies: Currency[] }[] = [
  { id: 'paystack', name: 'Paystack', icon: '/images/paystack.svg', supportedCurrencies: ['NGN'] },
  { id: 'stripe', name: 'Stripe', icon: '/images/stripe.svg', supportedCurrencies: ['NGN', 'USD'] },
];

const stripePromise = loadStripe(import.meta.env.VITE_STRIPE_PUBLISHABLE_KEY || '');

const CURRENCY_PRECISION: Record<Currency, number> = { NGN: 2, USD: 2 };

const hasExactMinorUnitTruth = (amount: string, amountMinor: number, currency: Currency) => {
  if (!Number.isSafeInteger(amountMinor) || amountMinor <= 0) return false;
  const match = /^(0|[1-9]\d*)(?:\.(\d+))?$/.exec(amount);
  if (!match) return false;
  const precision = CURRENCY_PRECISION[currency];
  const fraction = match[2] ?? '';
  if (fraction.length > precision) return false;
  const exactMinorDigits = `${match[1]}${fraction.padEnd(precision, '0')}`
    .replace(/^0+(?=\d)/, '');
  return exactMinorDigits === String(amountMinor);
};

const isValidServerMoney = (amount: unknown, allowZero: boolean) => {
  if (typeof amount !== 'string' || !/^(0|[1-9]\d*)(?:\.\d{1,2})?$/.test(amount)) return false;
  const parsed = Number(amount);
  return Number.isFinite(parsed) && (allowZero ? parsed >= 0 : parsed > 0);
};

const formatServerMoney = (amount: string, currency: Currency) =>
  new Intl.NumberFormat('en-NG', {
    style: 'currency',
    currency,
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(amount));

export default function Checkout() {
  const navigate = useNavigate();
  const location = useLocation();
  const { user, isAuthenticated } = useAuth();
  const { currency: preferredCurrency, setCurrency } = usePreferenceStore();
  const commerceFeatures = useCurrencyStore((state) => state.commerceFeatures);
  const currency = commerceFeatures.usd_switching_enabled ? preferredCurrency : 'NGN';
  const exchangeRates = useCurrencyStore((state) => state.exchangeRates);

  const [step, setStep] = useState<Step>('email');
  const [email, setEmail] = useState('');
  const [isEmailConfirmed, setIsEmailConfirmed] = useState(false);
  const [isEditingEmail, setIsEditingEmail] = useState(false);
  const [isGuestCheckout, setIsGuestCheckout] = useState(false);

  // Use cart from store so it updates when synced after login
  const cart = useCartStore((state) => state.cart);
  const syncItemPrices = useCartStore((state) => state.syncItemPrices);
  const removeItem = useCartStore((state) => state.removeItem);
  const [stockIssues, setStockIssues] = useState<CartValidationItem[]>([]);
  const [stockConflictMessage, setStockConflictMessage] = useState('');
  const [stockModalDismissed, setStockModalDismissed] = useState(false);
  const [isValidatingStock, setIsValidatingStock] = useState(false);

  // Address state
  const [addresses, setAddresses] = useState<Address[]>([]);
  const [selectedAddressId, setSelectedAddressId] = useState<string>('');
  const [showNewAddressForm, setShowNewAddressForm] = useState(false);
  const [editingAddressId, setEditingAddressId] = useState<string | null>(null);
  const [newAddress, setNewAddress] = useState<NewAddress>({
    full_name: '',
    phone_number: '',
    address_line1: '',
    address_line2: '',
    house_number: '',
    city: '',
    state: '',
    postal_code: '',
    country: 'Nigeria',
    address_type: 'shipping',
    is_default: false,
  });
  const [addressSuggestions, setAddressSuggestions] = useState<AddressSuggestion[]>([]);
  const [isSuggestionsOpen, setIsSuggestionsOpen] = useState(false);
  const [activeSuggestionIndex, setActiveSuggestionIndex] = useState(-1);
  const [isLoadingSuggestions, setIsLoadingSuggestions] = useState(false);
  const [isResolvingSuggestion, setIsResolvingSuggestion] = useState(false);
  const [addressAutocompleteError, setAddressAutocompleteError] = useState('');
  const [hasSearchedSuggestions, setHasSearchedSuggestions] = useState(false);
  const [verifiedAddressSelection, setVerifiedAddressSelection] = useState<NormalizedGoogleAddress | null>(null);
  const autocompleteRequestSeq = useRef(0);
  const autocompleteDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const resetAutocompleteState = () => {
    autocompleteRequestSeq.current += 1;
    if (autocompleteDebounceRef.current) {
      clearTimeout(autocompleteDebounceRef.current);
      autocompleteDebounceRef.current = null;
    }
    setAddressSuggestions([]);
    setIsSuggestionsOpen(false);
    setActiveSuggestionIndex(-1);
    setIsLoadingSuggestions(false);
    setIsResolvingSuggestion(false);
    setAddressAutocompleteError('');
    setHasSearchedSuggestions(false);
    setVerifiedAddressSelection(null);
  };

  useEffect(() => {
    return () => {
      if (autocompleteDebounceRef.current) {
        clearTimeout(autocompleteDebounceRef.current);
      }
    };
  }, []);

  const executeAddressSearch = async (query: string, requestId: number, countryOverride?: string) => {
    try {
      const targetCountry = countryOverride ?? newAddress.country;
      const countryIso = resolveCountryIso2(targetCountry).toLowerCase();
      const supportedRegionCodes = SUPPORTED_CHECKOUT_COUNTRIES.map(c => c.iso2.toLowerCase());
      const suggestions = await fetchAddressSuggestions(query, {
        country: countryIso,
        countries: isNigerianCountry(targetCountry) ? supportedRegionCodes : undefined,
      });
      if (autocompleteRequestSeq.current !== requestId) return;
      setAddressSuggestions(suggestions);
      setHasSearchedSuggestions(true);
      setIsLoadingSuggestions(false);
      setIsSuggestionsOpen(true);
    } catch (error: any) {
      if (autocompleteRequestSeq.current !== requestId) return;
      setAddressSuggestions([]);
      setHasSearchedSuggestions(false);
      setIsLoadingSuggestions(false);
      setIsSuggestionsOpen(false);
      setAddressAutocompleteError(
        error?.message || 'Unable to load Google Maps address suggestions. Please retry.'
      );
    }
  };

  const triggerAddressAutocomplete = (rawInput: string, immediate = false, countryOverride?: string) => {
    if (autocompleteDebounceRef.current) {
      clearTimeout(autocompleteDebounceRef.current);
      autocompleteDebounceRef.current = null;
    }
    const query = rawInput.trim();
    const requestId = ++autocompleteRequestSeq.current;
    setAddressAutocompleteError('');
    setActiveSuggestionIndex(-1);

    if (query.length < 2) {
      setAddressSuggestions([]);
      setIsSuggestionsOpen(false);
      setIsLoadingSuggestions(false);
      setHasSearchedSuggestions(false);
      return;
    }

    setIsLoadingSuggestions(true);
    setIsSuggestionsOpen(true);

    const delayMs = immediate || import.meta.env.MODE === 'test' ? 0 : 180;
    if (delayMs === 0) {
      void executeAddressSearch(query, requestId, countryOverride);
    } else {
      autocompleteDebounceRef.current = setTimeout(() => {
        void executeAddressSearch(query, requestId, countryOverride);
      }, delayMs);
    }
  };

  const handleSelectAddressSuggestion = async (suggestion: AddressSuggestion) => {
    const requestId = ++autocompleteRequestSeq.current;
    if (autocompleteDebounceRef.current) {
      clearTimeout(autocompleteDebounceRef.current);
      autocompleteDebounceRef.current = null;
    }
    setIsLoadingSuggestions(false);
    setIsSuggestionsOpen(false);
    setActiveSuggestionIndex(-1);
    setAddressAutocompleteError('');
    setIsResolvingSuggestion(true);

    try {
      const normalized = await resolveAddressSuggestion(suggestion, { country: newAddress.country });
      if (autocompleteRequestSeq.current !== requestId) return;
      setNewAddress(prev => {
        const nextHouseNumber = prev.house_number?.trim() || prev.address_line2?.trim() || normalized.addressLine2 || '';
        const resolvedCountry = normalizeCountryName(normalized.country || prev.country || 'Nigeria');
        const sameCountry =
          normalizeCountryName(prev.country).toLowerCase() === resolvedCountry.toLowerCase();
        return {
          ...prev,
          address_line1: normalized.addressLine1,
          address_line2: nextHouseNumber,
          house_number: nextHouseNumber,
          city: normalized.city,
          state: normalized.state,
          postal_code: normalized.postalCode || (sameCountry ? prev.postal_code || '' : ''),
          country: resolvedCountry,
        };
      });
      setVerifiedAddressSelection(normalized);
      setAddressSuggestions([]);
      setHasSearchedSuggestions(false);
    } catch (error: any) {
      if (autocompleteRequestSeq.current !== requestId) return;
      setVerifiedAddressSelection(null);
      setAddressAutocompleteError(
        error?.message || 'Could not verify the selected Google Maps address. Please try again.'
      );
    } finally {
      if (autocompleteRequestSeq.current === requestId) {
        setIsResolvingSuggestion(false);
      }
    }
  };

  const resetNewAddress = () => {
    resetAutocompleteState();
    return setNewAddress({
    full_name: user?.full_name || '',
    phone_number: user?.phone_number || '',
    address_line1: '',
    address_line2: '',
    house_number: '',
    city: '',
    state: '',
    postal_code: '',
    country: 'Nigeria',
    address_type: 'shipping',
    is_default: false,
  });

  };

  const [allDomesticEstimates, setAllDomesticEstimates] = useState(false);
  const [shippingProvider, setShippingProvider] = useState<ShippingProviderSettings['provider'] | null>(null);
  const [shippingConfigLoaded, setShippingConfigLoaded] = useState(false);
  const [shippingConfigError, setShippingConfigError] = useState(false);
  const [shippingConfigRetry, setShippingConfigRetry] = useState(0);
  const [checkoutHoldSettings, setCheckoutHoldSettings] = useState<CheckoutHoldSettings>({
    reservation_ttl_minutes: 30,
    authorization_grace_minutes: 15,
    release_on_payment_close: false,
  });
  useEffect(() => {
    if (typeof getPublicCheckoutHoldSettings !== 'function') return;
    void getPublicCheckoutHoldSettings()
      .then((holdConfig) => setCheckoutHoldSettings(holdConfig))
      .catch(() => {});
  }, []);
  useEffect(() => {
    setShippingConfigLoaded(false);
    setShippingConfigError(false);
    setShippingProvider(null);
    void getShippingProviderSettings()
      .then(config => {
        setAllDomesticEstimates(config.checkout_estimates_required);
        setShippingProvider(config.provider);
      })
      .catch(() => {
        setAllDomesticEstimates(false);
        setShippingProvider(null);
        setShippingConfigError(true);
      })
      .finally(() => setShippingConfigLoaded(true));
  }, [shippingConfigRetry]);

  const selectedAddress = addresses.find(address => address.id === selectedAddressId);
  const destinationCountry = selectedAddress?.country.trim().toLowerCase();
  const secureShipping = allDomesticEstimates && isSupportedDhlDestinationCountry(destinationCountry);
  const draftCountry = newAddress.country.trim().toLowerCase();
  const isDraftNigeria = isNigerianCountry(draftCountry);
  const dhlDomesticShipping = shippingProvider === 'dhl' && secureShipping;
  const postalCodeRequired = allDomesticEstimates && (
    (shippingProvider === 'dhl' && isDraftNigeria) || isInternationalPostalCodeCountry(draftCountry)
  );
  const isValidDhlPostalCode = (value?: string) => {
    const postalCode = value?.trim() || '';
    return postalCode.length > 0 && postalCode.length <= 12;
  };
  const selectedAddressNeedsPostalCode = (dhlDomesticShipping && (
    isNigerianCountry(destinationCountry)
      ? !isValidDhlPostalCode(selectedAddress?.postal_code)
      : Boolean(selectedAddress?.postal_code && selectedAddress.postal_code.trim().length > 12)
  )) || (
    secureShipping
    && isInternationalPostalCodeCountry(destinationCountry)
    && !isValidDhlPostalCode(selectedAddress?.postal_code)
  );
  const selectedAddressPostalCodeGuidance = selectedAddress?.postal_code?.trim()
    ? 'Update the selected delivery address with a postal code of 12 characters or fewer before continuing with DHL delivery.'
    : 'Add a postal code to the selected delivery address before continuing with DHL delivery.';


  // Shipping state
  const [shippingRates, setShippingRates] = useState<ShippingRate[]>([]);
  const [selectedShippingRateId, setSelectedShippingRateId] = useState<string>('');
  const [addressChangedAfterShipping, setAddressChangedAfterShipping] = useState(false);

  // Promo code state
  const [promo, setPromo] = useState('');
  const [promoError, setPromoError] = useState('');
  const [appliedPromo, setAppliedPromo] = useState<{
    code: string;
    discount_type: 'percentage' | 'fixed_amount';
    discount_value: number;
    discount_amount: number;
    currency?: 'NGN' | 'USD';
  } | null>(null);

  // Order review state
  const [orderReview, setOrderReview] = useState<OrderReview | null>(null);
  const [checkoutQuote, setCheckoutQuote] = useState<CheckoutQuote | null>(null);
  const [priceChangeNotice, setPriceChangeNotice] = useState<{
    message: string;
    quote: CheckoutQuote;
  } | null>(null);

  // Payment state
  const [paymentMethod, setPaymentMethod] = useState<PaymentGateway>('paystack');
  const [stripeClientSecret, setStripeClientSecret] = useState<string>('');
  const [stripePaymentIntentId, setStripePaymentIntentId] = useState<string>('');
  const [currentPaymentGateway, setCurrentPaymentGateway] = useState<PaymentGateway | null>(null);
  const [showStripePaymentModal, setShowStripePaymentModal] = useState(false);
  const [currentOrderId, setCurrentOrderId] = useState<string>('');
  const [enforcedOrder, setEnforcedOrder] = useState<Order | null>(null);
  const [legacyOrderNeedsConfirmation, setLegacyOrderNeedsConfirmation] = useState(false);
  const [checkoutEstimate, setCheckoutEstimate] = useState<CheckoutEstimate | null>(null);
  const [checkoutCapability, setCheckoutCapability] = useState<string | undefined>();
  const [paymentRetryAvailable, setPaymentRetryAvailable] = useState(false);
  const [, setEstimateRequestKey] = useState<string>('');
  const [selectionKeys] = useState(() => new Map<string, string>());

  const newIdempotencyKey = (prefix: string) => `${prefix}-${crypto.randomUUID()}`;

  const committedCheckoutCurrency = checkoutEstimate?.currency
    ?? orderReview?.summary.currency
    ?? enforcedOrder?.currency;
  const displayCurrency = committedCheckoutCurrency ?? currency;

  // Filter payment options based on the committed order currency once an
  // order/estimate exists; the preference remains selectable before that.
  const paymentOptions = ALL_PAYMENT_OPTIONS.filter(option =>
    option.supportedCurrencies.includes(displayCurrency) && (option.id !== 'stripe' || commerceFeatures.stripe_enabled)
  );

  // Auto-select first available payment method when currency changes
  useEffect(() => {
    const currentMethodSupported = paymentOptions.some(option => option.id === paymentMethod);
    if (!currentPaymentGateway && !currentMethodSupported && paymentOptions.length > 0) {
      setPaymentMethod(paymentOptions[0].id);
    }
  }, [displayCurrency, paymentMethod, paymentOptions, currentPaymentGateway]);

  // Loading states
  const [isLoadingAddresses, setIsLoadingAddresses] = useState(false);
  const [isLoadingShipping, setIsLoadingShipping] = useState(false);
  const [isReviewingOrder, setIsReviewingOrder] = useState(false);
  const [isApplyingPromo, setIsApplyingPromo] = useState(false);
  const [isCreatingOrder, setIsCreatingOrder] = useState(false);
  const [isSavingAddress, setIsSavingAddress] = useState(false);
  const [isSwitchingCurrency, setIsSwitchingCurrency] = useState(false);
  const isCheckoutRequestPending = isLoadingShipping || isReviewingOrder || isCreatingOrder || isSavingAddress;
  const isPaymentLocked = Boolean(currentPaymentGateway) || showStripePaymentModal;
  const hasStockIssues = stockIssues.length > 0 || Boolean(stockConflictMessage);

  const validateCheckoutStock = useCallback(async (clearConflictMessage = false): Promise<CartValidationItem[]> => {
    if (cart.items.length === 0) {
      setStockIssues([]);
      setStockConflictMessage('');
      return [];
    }
    const localIssues =
      typeof CartService.getLocalCartValidationIssues === 'function'
        ? CartService.getLocalCartValidationIssues(cart.items)
        : [];
    if (typeof CartService.validateCartItemsWithServer !== 'function') {
      setStockIssues(localIssues);
      if (clearConflictMessage && localIssues.length === 0) setStockConflictMessage('');
      return localIssues;
    }
    setIsValidatingStock(true);
    try {
      const result = await CartService.validateCartItemsWithServer(cart.items);
      const serverIssues = result.items.filter((item) => !item.is_in_stock);
      setStockIssues(serverIssues);
      if (clearConflictMessage && serverIssues.length === 0) setStockConflictMessage('');
      return serverIssues;
    } catch {
      setStockIssues(localIssues);
      return localIssues;
    } finally {
      setIsValidatingStock(false);
    }
  }, [cart.items]);

  useEffect(() => {
    setStockConflictMessage('');
  }, [cart.items]);

  useEffect(() => {
    if (isPaymentLocked || enforcedOrder) return;
    void validateCheckoutStock(false);
  }, [cart.items, isPaymentLocked, enforcedOrder, validateCheckoutStock]);

  useEffect(() => {
    setStockModalDismissed(false);
  }, [stockIssues, stockConflictMessage]);

  useEffect(() => {
    if (!hasStockIssues || stockModalDismissed) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setStockModalDismissed(true);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [hasStockIssues, stockModalDismissed]);

  const handleRemoveUnavailableItems = () => {
    if (typeof removeItem !== 'function') return;
    for (const issue of stockIssues) {
      const matching = cart.items.filter((item) => {
        const normalizedVariantId =
          !item.variant?.id || item.variant.id.startsWith('default-') ? null : item.variant.id;
        return item.product_id === issue.product_id && normalizedVariantId === (issue.variant_id || null);
      });
      for (const item of matching) {
        removeItem(item.id);
      }
    }
    setStockConflictMessage('');
  };

  // Email validation state
  const [emailError, setEmailError] = useState('');

  const cartSubtotalInNgn = cart.items.reduce((sum, item) => {
    return sum + convertCurrencyWithRates(
      item.subtotal,
      item.product.currency || 'NGN',
      'NGN',
      exchangeRates
    );
  }, 0);

  const cartSubtotalInSelectedCurrency = cart.items.reduce((sum, item) => {
    return sum + convertCurrencyWithRates(
      item.subtotal,
      item.product.currency || 'NGN',
      currency,
      exchangeRates
    );
  }, 0);

  // Prefill user data on mount if authenticated
  useEffect(() => {
    if (isAuthenticated && user) {
      // Prefill email
      setEmail(user.email);
      setIsEmailConfirmed(true);
      setStep('address');

      // Load saved addresses
      loadAddresses();
    } else {
      // Guest checkout
      setIsGuestCheckout(true);
    }
  }, [isAuthenticated, user]);

  useEffect(() => {
    if (isAuthenticated) return;
    const stateEmail = (location.state as any)?.guestEmail as string | undefined;
    const storedEmail = sessionStorage.getItem('shopsoma_guest_email') || undefined;
    const params = new URLSearchParams(location.search);
    const hasGuestFlag = params.get('guest') === '1';
    const prefillEmail = stateEmail || storedEmail;

    if (prefillEmail) {
      setEmail(prefillEmail);
      setIsGuestCheckout(true);
    }

    if (hasGuestFlag) {
      setIsGuestCheckout(true);
    }
  }, [isAuthenticated, location.search, location.state]);

  const loadAddresses = async () => {
    setIsLoadingAddresses(true);
    try {
      const data = await checkoutService.getAddresses();
      setAddresses(data.addresses);

      // Auto-select default address if exists
      const defaultAddr = data.addresses.find(addr => addr.is_default && addr.address_type === 'shipping');
      if (defaultAddr) {
        setSelectedAddressId(defaultAddr.id);

        // Prefill new address form with user's name and phone from default address
        if (user) {
          setNewAddress(prev => ({
            ...prev,
            full_name: defaultAddr.full_name,
            phone_number: defaultAddr.phone_number,
          }));
        }
      } else if (user) {
        // If no default address, prefill form with user's basic info
        setNewAddress(prev => ({
          ...prev,
          full_name: user.full_name || '',
          phone_number: user.phone_number || '',
        }));
      }
    } catch (error) {
      console.error('Error loading addresses:', error);
    } finally {
      setIsLoadingAddresses(false);
    }
  };

  const handleCreateAddress = async () => {
    if (isPaymentLocked || !isAddressVerified || isResolvingSuggestion || isCheckoutRequestPending || isSwitchingCurrency) return;
    const normalizedCountry = normalizeCountryName(newAddress.country);
    const normalizedState = isNigerianCountry(normalizedCountry)
      ? normalizeNigerianState(newAddress.state) || newAddress.state.trim()
      : newAddress.state.trim();
    const normalizedPostalCode = (newAddress.postal_code || '').trim().slice(0, 12);
    const normalizedHouseNumber = (newAddress.house_number ?? newAddress.address_line2 ?? '').trim();

    if (enforcedOrder) {
      setIsSavingAddress(true);
      const cancelled = await cancelUnpaidEnforcedOrderForAddressChange();
      if (!cancelled) {
        setIsSavingAddress(false);
        return;
      }
    }

    // For guest checkout, just use the address locally without saving to backend
    if (isGuestCheckout) {
      const guestAddress: Address = {
        id: editingAddressId || 'guest-address',
        user_id: 'guest',
        full_name: newAddress.full_name.trim(),
        phone_number: newAddress.phone_number.trim(),
        address_line1: newAddress.address_line1.trim(),
        address_line2: normalizedHouseNumber,
        house_number: normalizedHouseNumber,
        city: newAddress.city.trim(),
        state: normalizedState,
        postal_code: normalizedPostalCode,
        country: normalizedCountry,
        address_type: newAddress.address_type,
        is_default: newAddress.is_default,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };

      setAddresses([guestAddress]);
      setSelectedAddressId(guestAddress.id);
      setShowNewAddressForm(false);
      setEditingAddressId(null);
      resetShippingAndReviewState(true);
      setStep('address');
      setIsSavingAddress(false);
      resetAutocompleteState();
      return;
    }

    // For logged-in users, save to backend
    setIsSavingAddress(true);
    try {
      const addressData: CreateAddressData = {
        full_name: newAddress.full_name.trim(),
        phone_number: newAddress.phone_number.trim(),
        address_line1: newAddress.address_line1.trim(),
        address_line2: normalizedHouseNumber,
        house_number: normalizedHouseNumber,
        city: newAddress.city.trim(),
        state: normalizedState,
        postal_code: normalizedPostalCode,
        country: normalizedCountry,
        address_type: newAddress.address_type,
        is_default: newAddress.is_default,
      };

      if (editingAddressId) {
        const updated = await checkoutService.updateAddress(editingAddressId, addressData);
        const resolvedHouseNumber = (
          updated.house_number !== undefined
            ? updated.house_number
            : updated.address_line2 !== undefined
              ? updated.address_line2
              : normalizedHouseNumber
        ) || '';
        const normalizedUpdated: Address = {
          ...updated,
          address_line2: resolvedHouseNumber,
          house_number: resolvedHouseNumber,
        };
        setAddresses(addresses.map(address => {
          if (address.id === normalizedUpdated.id) return normalizedUpdated;
          if (normalizedUpdated.is_default && address.address_type === normalizedUpdated.address_type) {
            return { ...address, is_default: false };
          }
          return address;
        }));
        setSelectedAddressId(normalizedUpdated.id);
      } else {
        const created = await checkoutService.createAddress(addressData);
        const resolvedHouseNumber = (
          created.house_number !== undefined
            ? created.house_number
            : created.address_line2 !== undefined
              ? created.address_line2
              : normalizedHouseNumber
        ) || '';
        const normalizedCreated: Address = {
          ...created,
          address_line2: resolvedHouseNumber,
          house_number: resolvedHouseNumber,
        };
        setAddresses(
          normalizedCreated.is_default
            ? [...addresses.map(address => address.address_type === normalizedCreated.address_type ? { ...address, is_default: false } : address), normalizedCreated]
            : [...addresses, normalizedCreated]
        );
        setSelectedAddressId(normalizedCreated.id);
      }
      // A destination change invalidates all location-derived delivery and review state.
      resetShippingAndReviewState(true);
      setStep('address');
      setShowNewAddressForm(false);
      setEditingAddressId(null);

      // Reset form
      resetNewAddress();
    } catch (error: any) {
      if (error?.response?.status === 401 || error?.response?.status === 403) {
        // Session expired and could not be refreshed; fall back to guest checkout address so the customer can continue
        const guestAddress: Address = {
          id: 'guest-address',
          user_id: 'guest',
          full_name: newAddress.full_name.trim(),
          phone_number: newAddress.phone_number.trim(),
          address_line1: newAddress.address_line1.trim(),
          address_line2: normalizedHouseNumber,
          house_number: normalizedHouseNumber,
          city: newAddress.city.trim(),
          state: normalizedState,
          postal_code: normalizedPostalCode,
          country: normalizedCountry,
          address_type: newAddress.address_type,
          is_default: newAddress.is_default,
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        };
        setIsGuestCheckout(true);
        setAddresses([guestAddress]);
        setSelectedAddressId(guestAddress.id);
        setShowNewAddressForm(false);
        setEditingAddressId(null);
        resetShippingAndReviewState(true);
        setStep('address');
        resetAutocompleteState();
        return;
      }
      console.error('Error creating address:', error);
      alert(error.response?.data?.detail || 'Failed to create address. Please try again.');
    } finally {
      setIsSavingAddress(false);
    }
  };

  const handleCalculateShipping = async (): Promise<boolean> => {
    const selectedAddress = addresses.find(addr => addr.id === selectedAddressId);
    if (!selectedAddress) return false;

    setIsLoadingShipping(true);
    try {
      const data = await checkoutService.calculateShipping({
        country: selectedAddress.country,
        state: selectedAddress.state,
        order_value: cartSubtotalInNgn,
      });

      setShippingRates(data.available_rates);

      // Auto-select recommended or first rate
      if (data.recommended_rate) {
        setSelectedShippingRateId(data.recommended_rate.id);
      } else if (data.available_rates.length > 0) {
        setSelectedShippingRateId(data.available_rates[0].id);
      }
      return true;
    } catch (error: any) {
      console.error('Error calculating shipping:', error);
      const detail = error.response?.data?.detail;
      const errorMessage = typeof detail === 'string'
        ? detail
        : detail?.message || error.message || 'Failed to calculate shipping rates. Please try again.';
      alert(errorMessage);
      return false;
    } finally {
      setIsLoadingShipping(false);
    }
  };

  const isPromoLocked = Boolean(currentPaymentGateway || showStripePaymentModal);

  const resetPrePaymentOrderForPromoChange = async () => {
    if (!enforcedOrder) {
      return;
    }
    try {
      await checkoutService.cancelOrder(
        enforcedOrder.id,
        'Customer updated promo code before payment',
        checkoutCapability,
      );
    } catch (error: any) {
      const terminalAuthorization = error?.response?.status === 404 || error?.response?.status === 410;
      if (!terminalAuthorization) {
        throw error;
      }
    }
    discardExpiredCheckout();
    setOrderReview(null);
    setCheckoutQuote(null);
    setPriceChangeNotice(null);
    setStep(selectedAddressId ? 'shipping' : 'address');
  };

  const handleApplyPromo = async () => {
    if (isPromoLocked) {
      setPromoError('Promo code cannot be changed after payment has been initialized.');
      return;
    }

    const cleanedCode = promo.trim().toUpperCase();
    if (!cleanedCode) {
      setPromoError('Please enter a promo code');
      return;
    }

    setIsApplyingPromo(true);
    setPromoError('');

    // SOMA-34: promo codes never discount sale or clearance lines.
    const promoEligibleSubtotalInNgn = promoEligibleItems(cart.items).reduce(
      (sum, item) =>
        sum + convertCurrencyWithRates(item.subtotal, item.product.currency || 'NGN', 'NGN', exchangeRates),
      0
    );
    if (cart.items.length > 0 && promoEligibleSubtotalInNgn <= 0) {
      setIsApplyingPromo(false);
      setAppliedPromo(null);
      setPromoError(PROMO_EXCLUDES_SALE_MESSAGE);
      return;
    }

    try {
      const subtotalForValidation =
        currency === 'USD'
          ? convertCurrencyWithRates(promoEligibleSubtotalInNgn, 'NGN', 'USD', exchangeRates)
          : promoEligibleSubtotalInNgn;

      const result = await checkoutService.validatePromoCode({
        code: cleanedCode,
        order_subtotal: subtotalForValidation,
        currency,
        customer_email: email.trim() || undefined,
      });

      if (result.valid && result.discount_amount != null) {
        const nextApplied = {
          code: result.code!,
          discount_type: result.discount_type!,
          discount_value: result.discount_value!,
          discount_amount: result.discount_amount,
          currency: result.currency || currency,
        };
        if (enforcedOrder) {
          await resetPrePaymentOrderForPromoChange();
        } else if (!orderReview || secureShipping) {
          setCheckoutQuote(null);
        }
        setPromo(nextApplied.code);
        setAppliedPromo(nextApplied);
        setPromoError('');
        if (!enforcedOrder && orderReview && !secureShipping) {
          await handleReviewOrder(nextApplied.code);
        }
      } else {
        setAppliedPromo(null);
        setPromoError(result.message || 'Invalid promo code');
      }
    } catch (error: any) {
      console.error('Error validating promo code:', error);
      setAppliedPromo(null);
      setPromoError(error.response?.data?.detail || error.message || 'Failed to validate promo code');
    } finally {
      setIsApplyingPromo(false);
    }
  };

  const handleRemovePromo = async () => {
    if (isPromoLocked) {
      setPromoError('Promo code cannot be removed after payment has been initialized.');
      return;
    }

    setIsApplyingPromo(true);
    setPromoError('');
    try {
      if (enforcedOrder) {
        await resetPrePaymentOrderForPromoChange();
      } else if (!orderReview || secureShipping) {
        setCheckoutQuote(null);
      }
      setAppliedPromo(null);
      setPromo('');
      if (!enforcedOrder && orderReview && !secureShipping) {
        await handleReviewOrder(null);
      }
    } catch (error: any) {
      console.error('Error removing promo code:', error);
      setPromoError(error.response?.data?.detail || error.message || 'Failed to remove promo code');
    } finally {
      setIsApplyingPromo(false);
    }
  };

  const getExpectedUnitPrice = (item: (typeof cart.items)[number]): number => {
    const normalizedVariantId =
      !item.variant?.id || item.variant.id.startsWith('default-') ? null : item.variant.id;
    const quotedItem = checkoutQuote?.items?.find(
      (qi) =>
        qi.product_id === item.product_id &&
        (qi.variant_id || null) === normalizedVariantId
    );
    if (quotedItem && checkoutQuote?.currency === currency) {
      return Number(quotedItem.unit_price);
    }
    const reviewedItem = orderReview?.items?.find(
      (ri) =>
        ri.product_id === item.product_id &&
        (ri.variant_id || null) === normalizedVariantId
    );
    if (reviewedItem && orderReview?.summary?.currency === currency) {
      return Number(reviewedItem.unit_price);
    }
    return convertCurrencyWithRates(
      Number(item.price),
      item.product?.currency || 'NGN',
      currency,
      exchangeRates
    );
  };

  const syncCartFromQuote = (quote: CheckoutQuote) => {
    if (!quote?.items?.length || !syncItemPrices) return;
    const updates = cart.items
      .map((cartItem) => {
        const normalizedVariantId =
          !cartItem.variant?.id || cartItem.variant.id.startsWith('default-')
            ? null
            : cartItem.variant.id;
        const match = quote.items.find(
          (qi) =>
            qi.product_id === cartItem.product_id &&
            (qi.variant_id || null) === normalizedVariantId
        );
        if (!match) return null;
        const itemCurrency = cartItem.product?.currency || 'NGN';
        const priceInItemCurrency = convertCurrencyWithRates(
          Number(match.unit_price),
          quote.currency,
          itemCurrency,
          exchangeRates
        );
        return {
          product_id: cartItem.product_id,
          variant_id: cartItem.variant?.id,
          unit_price: priceInItemCurrency,
        };
      })
      .filter((u): u is NonNullable<typeof u> => u !== null);
    syncItemPrices(updates);
  };

  const handleConfirmUpdatedPrice = () => {
    if (!priceChangeNotice) return;
    const acceptedQuote = priceChangeNotice.quote;
    setCheckoutQuote({
      ...acceptedQuote,
      has_price_changes: false,
      price_change_message: null,
    });
    syncCartFromQuote(acceptedQuote);
    if (orderReview || !secureShipping) {
      setOrderReview((prev) => ({
        summary: {
          currency: acceptedQuote.currency,
          subtotal: Number(acceptedQuote.subtotal),
          shipping_cost: Number(acceptedQuote.shipping_cost),
          tax_amount: Number(acceptedQuote.tax_amount),
          discount_amount: Number(acceptedQuote.discount_amount),
          total_amount: Number(acceptedQuote.total_amount),
          items_count: acceptedQuote.items.reduce((sum, i) => sum + i.quantity, 0),
          estimated_delivery_days: prev?.summary.estimated_delivery_days,
        },
        items: acceptedQuote.items.map((item) => ({
          product_id: item.product_id,
          product_title: item.product_title,
          variant_id: item.variant_id ?? undefined,
          variant_details: item.variant_details ?? undefined,
          unit_price: Number(item.unit_price),
          currency: acceptedQuote.currency,
          quantity: item.quantity,
          subtotal: Number(item.subtotal),
          vendor_name: '',
          previous_unit_price:
            item.previous_unit_price !== null && item.previous_unit_price !== undefined
              ? Number(item.previous_unit_price)
              : null,
          price_changed: false,
        })),
        shipping_rate: prev?.shipping_rate,
        applied_promo: prev?.applied_promo,
        checkout_quote: {
          ...acceptedQuote,
          has_price_changes: false,
          price_change_message: null,
        },
      }));
    }
    setPriceChangeNotice(null);
  };

  const handleReviewOrder = async (promoOverride?: string | null): Promise<OrderReview | null> => {
    if (!selectedAddressId) return null;

    try {
      const items = cart.items.map(item => ({
        product_id: item.product_id,
        variant_id: !item.variant?.id || item.variant.id.startsWith('default-') ? null : item.variant.id,
        quantity: item.quantity,
        expected_unit_price: getExpectedUnitPrice(item),
      }));

      // Get selected address
      const selectedAddress = addresses.find(addr => addr.id === selectedAddressId);
      const effectivePromoCode =
        typeof promoOverride === 'string'
          ? promoOverride
          : promoOverride === null
            ? undefined
            : appliedPromo?.code;

      // Prepare request based on guest vs authenticated user
      const reviewRequest: any = {
        items,
        currency,
        customer_email: email.trim() || undefined,
        shipping_rate_id: secureShipping ? undefined : selectedShippingRateId || undefined,
        promo_code: effectivePromoCode,
        ...(checkoutQuote?.quote_token ? { quote_token: checkoutQuote.quote_token } : {}),
      };

      if (isGuestCheckout && selectedAddress && selectedAddress.id === 'guest-address') {
        // For guest checkout, send address data directly
        const guestHouseNumber = (selectedAddress.house_number ?? selectedAddress.address_line2 ?? '').trim();
        reviewRequest.guest_address = {
          full_name: selectedAddress.full_name,
          phone_number: selectedAddress.phone_number,
          address_line1: selectedAddress.address_line1,
          address_line2: guestHouseNumber,
          house_number: guestHouseNumber,
          city: selectedAddress.city,
          state: selectedAddress.state,
          postal_code: selectedAddress.postal_code,
          country: selectedAddress.country,
        };
      } else {
        // For authenticated users, send address ID
        reviewRequest.shipping_address_id = selectedAddressId;
      }

      const review = await checkoutService.reviewOrder(reviewRequest);

      if (review?.checkout_quote) {
        setCheckoutQuote(review.checkout_quote);
        syncCartFromQuote(review.checkout_quote);
        if (review.checkout_quote.has_price_changes) {
          setPriceChangeNotice({
            message:
              review.checkout_quote.price_change_message ||
              'Item prices have changed since you last reviewed your bag. Please review and confirm the updated prices before placing your order.',
            quote: review.checkout_quote,
          });
        } else {
          setPriceChangeNotice(null);
        }
      } else {
        setPriceChangeNotice(null);
      }

      setOrderReview(review);
      return review;
    } catch (error) {
      console.error('Error reviewing order:', error);
      alert('Failed to review order. Please try again.');
      return null;
    }
  };

  const clearCheckoutCapability = () => {
    clearStoredCheckoutCapability(enforcedOrder?.id || currentOrderId);
    setCheckoutCapability(undefined);
    setPaymentRetryAvailable(false);
  };

  const preserveCheckoutCapabilityForReadback = (orderId: string, capability?: string) => {
    if (capability) saveCheckoutCapability(orderId, capability);
    setCheckoutCapability(undefined);
    setPaymentRetryAvailable(false);
  };

  const discardExpiredCheckout = () => {
    clearCheckoutCapability();
    selectionKeys.clear();
    setEnforcedOrder(null);
    setLegacyOrderNeedsConfirmation(false);
    setCheckoutEstimate(null);
    setCheckoutQuote(null);
    setPriceChangeNotice(null);
    setShowStripePaymentModal(false);
    setStripeClientSecret('');
    setStripePaymentIntentId('');
    setCurrentPaymentGateway(null);
    setCurrentOrderId('');
  };

  const resetShippingAndReviewState = (markAddressChanged = false) => {
    if (
      markAddressChanged &&
      (step !== 'address' ||
        shippingRates.length > 0 ||
        Boolean(orderReview) ||
        Boolean(checkoutEstimate) ||
        Boolean(enforcedOrder))
    ) {
      setAddressChangedAfterShipping(true);
    }
    setSelectedShippingRateId('');
    setShippingRates([]);
    setOrderReview(null);
    setCheckoutQuote(null);
    setPriceChangeNotice(null);
    setCurrentOrderId('');
  };

  const cancelUnpaidEnforcedOrderForAddressChange = async (): Promise<boolean> => {
    if (!enforcedOrder) return true;
    try {
      await checkoutService.cancelOrder(
        enforcedOrder.id,
        'Customer changed delivery address before payment',
        checkoutCapability,
      );
      discardExpiredCheckout();
      return true;
    } catch (error: any) {
      const terminalAuthorization = error.response?.status === 404 || error.response?.status === 410;
      if (terminalAuthorization) {
        discardExpiredCheckout();
        return true;
      }
      alert(error.response?.data?.detail || error.message || 'We could not safely change the delivery address. Please retry.');
      return false;
    }
  };

  const handleSelectSavedAddress = async (addressId: string) => {
    if (isPaymentLocked || isCheckoutRequestPending || isSwitchingCurrency) return;
    if (addressId === selectedAddressId && step === 'address' && !showNewAddressForm) return;

    if (enforcedOrder) {
      setIsCreatingOrder(true);
      try {
        const cancelled = await cancelUnpaidEnforcedOrderForAddressChange();
        if (!cancelled) return;
      } finally {
        setIsCreatingOrder(false);
      }
    }

    setShowNewAddressForm(false);
    setEditingAddressId(null);
    resetAutocompleteState();
    if (addressId !== selectedAddressId) {
      setSelectedAddressId(addressId);
      resetShippingAndReviewState(true);
      setStep('address');
    } else if (step !== 'address') {
      resetShippingAndReviewState(true);
      setStep('address');
    }
  };

  const handleReturnToAddressSelection = async () => {
    if (isPaymentLocked || isCheckoutRequestPending || isSwitchingCurrency) return;

    if (enforcedOrder) {
      setIsCreatingOrder(true);
      try {
        const cancelled = await cancelUnpaidEnforcedOrderForAddressChange();
        if (!cancelled) return;
      } finally {
        setIsCreatingOrder(false);
      }
    }

    setShowNewAddressForm(false);
    setEditingAddressId(null);
    resetAutocompleteState();
    resetShippingAndReviewState(true);
    setStep('address');
  };

  const changeCheckoutCurrency = async (nextCurrency: Currency) => {
    if (nextCurrency === currency || isCreatingOrder || isSwitchingCurrency) return;
    if (currentPaymentGateway || showStripePaymentModal) {
      alert('Currency cannot be changed after payment has been initialized. Cancel this payment attempt and start checkout again.');
      return;
    }

    setIsSwitchingCurrency(true);
    try {
      if (enforcedOrder) {
        await checkoutService.cancelOrder(
          enforcedOrder.id,
          'Customer changed checkout currency before payment',
          checkoutCapability,
        );
      }
      discardExpiredCheckout();
      setOrderReview(null);
      setCheckoutQuote(null);
      setPriceChangeNotice(null);
      setSelectedShippingRateId('');
      setCurrency(nextCurrency);
      setStep(selectedAddressId ? 'shipping' : 'address');
    } catch (error: any) {
      const terminalAuthorization = error.response?.status === 404 || error.response?.status === 410;
      if (terminalAuthorization) {
        discardExpiredCheckout();
        setOrderReview(null);
        setCheckoutQuote(null);
        setPriceChangeNotice(null);
        setSelectedShippingRateId('');
        setCurrency(nextCurrency);
        setStep(selectedAddressId ? 'shipping' : 'address');
      } else {
        alert(error.response?.data?.detail || error.message || 'We could not safely change currency. Please retry.');
      }
    } finally {
      setIsSwitchingCurrency(false);
    }
  };

  const isTerminalGuestCheckoutConflict = (error: any) => {
    const detail = String(error?.response?.data?.detail || '').toLowerCase();
    return error?.response?.status === 409 && (
      detail === 'payment attempt subject binding is invalid'
      || detail === 'payment attempt prerequisites are stale'
    );
  };

  const extractPaymentInitDetail = (error: any): { code: string; message: string } => {
    const detail = error?.response?.data?.detail;
    if (typeof detail === 'string') {
      return { code: '', message: detail.trim() };
    }
    if (detail && typeof detail === 'object') {
      const code = typeof detail.code === 'string' ? detail.code.trim().toLowerCase() : '';
      const message = typeof detail.message === 'string' ? detail.message.trim() : '';
      return { code, message };
    }
    return { code: '', message: '' };
  };

  const isCancelledOrderError = (error: any) => {
    const status = error?.response?.status;
    if (status !== 400 && status !== 409) return false;
    const { code, message } = extractPaymentInitDetail(error);
    return `${code} ${message}`.toLowerCase().includes('order has been cancelled');
  };

  const isPaymentInitStockConflict = (error: any) => {
    const status = error?.response?.status;
    if (status !== 400 && status !== 409) return false;
    const { code, message } = extractPaymentInitDetail(error);
    if (code === 'insufficient_stock' || code === 'inventory_subject_unavailable') {
      return true;
    }
    return /insufficient stock|out of stock|inventory subject unavailable/i.test(message);
  };

  const isAlreadyPaidConflict = (error: any) => {
    const detail = String(error?.response?.data?.detail || '').toLowerCase();
    return error?.response?.status === 400 && detail === 'order has already been paid';
  };

  const openInitializedPayment = (
    order: Order,
    paymentData: InitializePaymentResponse,
  ) => {
    const gateway = paymentData.payment_gateway;
    const supportedCurrency = paymentData.currency === 'NGN' || paymentData.currency === 'USD';
    const hasCanonicalTruth = paymentData.status === true
      && typeof paymentData.reference === 'string'
      && paymentData.reference.trim().length > 0
      && typeof paymentData.amount === 'string'
      && supportedCurrency
      && hasExactMinorUnitTruth(
        paymentData.amount,
        paymentData.amount_minor,
        paymentData.currency,
      );
    if (!hasCanonicalTruth) {
      throw new Error('Payment initialization response is incomplete');
    }
    const gatewaySupportsCurrency = gateway === 'paystack'
      ? paymentData.currency === 'NGN'
      : gateway === 'stripe' && (paymentData.currency === 'NGN' || paymentData.currency === 'USD');
    if (!gatewaySupportsCurrency) {
      throw new Error('Unsupported payment gateway/currency combination');
    }

    if (gateway === 'paystack') {
      const payload = paymentData.provider_payload;
      if (
        !payload
        || typeof payload.access_code !== 'string'
        || !payload.access_code.trim()
        || typeof payload.authorization_url !== 'string'
        || !payload.authorization_url.trim()
      ) {
        throw new Error('Payment initialization response is incomplete');
      }
      const widgetTruth = buildPaystackWidgetConfig(paymentData, {
        key: import.meta.env.VITE_PAYSTACK_PUBLIC_KEY,
        email: email || 'guest@shopsoma.com',
      });
      // Keep the committed currency immutable through close/retry windows;
      // Paystack callbacks may arrive after the iframe is dismissed.
      setCurrentPaymentGateway('paystack');
      if (typeof window !== 'undefined' && window.PaystackPop?.setup) {
        let paystackCallbackHandled = false;
        const finishCancelled = () => {
          setIsCreatingOrder(false);
          if (order.checkout_access_mode === 'guest_capability') {
            setPaymentRetryAvailable(true);
            alert('Payment cancelled. Your order is saved; retry payment when you are ready.');
            return;
          }
          clearCheckoutCapability();
          alert('Payment cancelled. You can retry payment from your orders page.');
          navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${order.id}&payment=cancelled`);
        };
        const handler = window.PaystackPop.setup({
          ...widgetTruth,
          callback: (response: { reference: string }) => {
            paystackCallbackHandled = true;
            paymentService.verifyPayment({
              reference: response.reference,
              payment_gateway: gateway,
            }).then((verification) => {
              if (
                verification?.status === false
                || (verification?.data?.status && verification.data.status !== 'success')
              ) {
                throw new Error(verification?.message || 'Payment verification failed');
              }
              preserveCheckoutCapabilityForReadback(order.id, checkoutCapability);
              CartService.clearCart();
              navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${order.id}&payment=success`);
            }).catch((error) => {
              console.error('Payment verification error:', error);
              if (order.checkout_access_mode === 'guest_capability' && checkoutCapability) {
                const terminalAuthorization = error.response?.status === 404 || error.response?.status === 410;
                setIsCreatingOrder(false);
                if (terminalAuthorization) {
                  discardExpiredCheckout();
                  alert('Checkout access expired. Payment recovery is no longer available.');
                } else {
                  setPaymentRetryAvailable(true);
                  alert('We could not confirm your payment yet. Your saved order is still available; retry payment to reconcile it.');
                }
                return;
              }
              navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${order.id}&payment=verification_failed`);
            });
          },
          onClose: () => {
            if (paystackCallbackHandled) return;
            if (checkoutHoldSettings.release_on_payment_close && paymentData.reference) {
              paymentService.verifyPayment({
                reference: paymentData.reference,
                payment_gateway: gateway,
              }).then((verification) => {
                if (verification?.status === true && verification?.data?.status === 'success') {
                  preserveCheckoutCapabilityForReadback(order.id, checkoutCapability);
                  CartService.clearCart();
                  navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${order.id}&payment=success`);
                  return;
                }
                finishCancelled();
              }).catch(() => {
                finishCancelled();
              });
              return;
            }
            finishCancelled();
          },
        });
        handler.openIframe();
      } else if (payload.authorization_url) {
        window.location.href = payload.authorization_url;
      } else {
        throw new Error('Payment gateway could not be loaded. Please disable ad-blockers and try again.');
      }
    } else if (gateway === 'stripe') {
      const payload = paymentData.provider_payload;
      if (
        !payload
        || typeof payload.client_secret !== 'string'
        || !payload.client_secret.trim()
        || typeof payload.payment_intent_id !== 'string'
        || !payload.payment_intent_id.trim()
      ) {
        throw new Error('Payment initialization response is incomplete');
      }
      setStripeClientSecret(payload.client_secret);
      setStripePaymentIntentId(payload.payment_intent_id);
      setCurrentPaymentGateway(gateway);
      setCurrentOrderId(order.id);
      setShowStripePaymentModal(true);
      setIsCreatingOrder(false);
    } else {
      throw new Error(`Unsupported payment gateway: ${gateway}`);
    }
  };

  const initializeOrderPayment = async (order: Order, capability?: string) => {
    if (isCreatingOrder) return;
    const existingPayment = currentOrderId === order.id && currentPaymentGateway;
    const gateway = existingPayment || paymentMethod;
    if (!commerceFeatures.stripe_enabled && existingPayment === 'stripe' && stripeClientSecret) {
      setPaymentRetryAvailable(false);
      setShowStripePaymentModal(true);
      return;
    }
    if (gateway === 'stripe' && !commerceFeatures.stripe_enabled && !existingPayment) {
      alert('Stripe payments are currently disabled. Choose another payment method.');
      return;
    }
    setPaymentRetryAvailable(false);
    setIsCreatingOrder(true);
    try {
      const enforced = order.workflow_cohort === 'domestic_checkout_v1';
      const paymentData = await paymentService.initializePayment({
        order_id: order.id,
        email: email || 'guest@shopsoma.com',
        payment_gateway: gateway,
        // Legacy orders were priced before the current preference could change;
        // payment initialization must use the server-committed currency.
        ...(enforced ? {} : { currency: order.currency }),
        callback_url: `${window.location.origin}/payment/verify`,
      }, enforced ? capability : undefined);
      openInitializedPayment(order, paymentData);
    } catch (error: any) {
      if (isAlreadyPaidConflict(error)) {
        // A provider callback may have completed payment after the original
        // response was lost. Treat the committed order as the recovery source
        // instead of leaving the customer in a retry loop.
        preserveCheckoutCapabilityForReadback(order.id, capability);
        CartService.clearCart();
        navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${order.id}&payment=success`);
        setIsCreatingOrder(false);
        return;
      }
      if (isCancelledOrderError(error) || isPaymentInitStockConflict(error)) {
        const stockConflict = isPaymentInitStockConflict(error);
        discardExpiredCheckout();
        setStep(selectedAddressId ? 'shipping' : 'address');
        setIsCreatingOrder(false);
        const issues = await validateCheckoutStock();
        if (issues.length === 0) {
          if (stockConflict) {
            setStockConflictMessage(
              'One or more items in your bag are out of stock or no longer available. Return to your bag to remove or update unavailable items.',
            );
          } else {
            alert('Your previous checkout reservation expired or was superseded. Please select a delivery option again to continue.');
          }
        }
        return;
      }
      const terminalCheckout = error.response?.status === 404
        || error.response?.status === 410
        || isTerminalGuestCheckoutConflict(error);
      if (terminalCheckout) {
        discardExpiredCheckout();
      } else if (!terminalCheckout) {
        setPaymentRetryAvailable(true);
      }
      const retryable = error.response?.status === 503;
      alert(retryable
        ? 'Payment setup is temporarily unavailable. Your order is not complete; please retry.'
        : error.response?.data?.detail || error.message || 'Failed to initialize payment.');
      setIsCreatingOrder(false);
    }
  };

  const buildCurrentOrderRequest = () => {
    const items = cart.items.map(item => ({
      product_id: item.product_id,
      variant_id: !item.variant?.id || item.variant.id.startsWith('default-') ? null : item.variant.id,
      quantity: item.quantity,
      expected_unit_price: getExpectedUnitPrice(item),
    }));
    const selectedAddress = addresses.find(addr => addr.id === selectedAddressId);
    const quoteToken = checkoutQuote?.quote_token || orderReview?.checkout_quote?.quote_token;
    const orderRequest: any = {
      items,
      currency,
      shipping_rate_id: secureShipping ? undefined : selectedShippingRateId || undefined,
      promo_code: appliedPromo?.code,
      ...(quoteToken ? { checkout_quote_token: quoteToken } : {}),
    };

    if (isGuestCheckout && selectedAddress?.id === 'guest-address') {
      const guestHouseNumber = (selectedAddress.house_number ?? selectedAddress.address_line2 ?? '').trim();
      orderRequest.guest_address = {
        full_name: selectedAddress.full_name,
        phone_number: selectedAddress.phone_number,
        address_line1: selectedAddress.address_line1,
        address_line2: guestHouseNumber,
        house_number: guestHouseNumber,
        city: selectedAddress.city,
        state: selectedAddress.state,
        postal_code: selectedAddress.postal_code,
        country: selectedAddress.country,
      };
      orderRequest.customer_email = email;
    } else {
      orderRequest.shipping_address_id = selectedAddressId;
      orderRequest.billing_address_id = selectedAddressId;
    }
    return orderRequest;
  };

  const handlePurchase = async () => {
    if (!selectedAddressId || showNewAddressForm || (!secureShipping && !orderReview) || priceChangeNotice || hasStockIssues) return;

    if (enforcedOrder) {
      if (enforcedOrder.workflow_cohort === 'domestic_checkout_v1' && checkoutEstimate?.selected_option) {
        const selectedOption = checkoutEstimate.selected_option;
        const validSelectedTruth = Boolean(
          selectedOption
          && (checkoutEstimate.currency === 'NGN' || checkoutEstimate.currency === 'USD')
          && selectedOption.currency === checkoutEstimate.currency
          && typeof selectedOption.service_label === 'string'
          && selectedOption.service_label.trim()
          && isValidServerMoney(selectedOption.amount, true)
          && isValidServerMoney(checkoutEstimate.server_payable_total, false)
        );
        if (!validSelectedTruth) {
          alert('Selected delivery pricing is invalid. Please refresh and select again.');
          return;
        }
        await initializeOrderPayment(enforcedOrder, checkoutCapability);
      }
      return;
    }

    setIsCreatingOrder(true);
    try {
      const latestStockIssues = await validateCheckoutStock();
      if (latestStockIssues.length > 0) {
        setIsCreatingOrder(false);
        return;
      }
      const orderRequest = buildCurrentOrderRequest();

      const order = await checkoutService.createOrder(orderRequest);
      if (order.workflow_cohort !== 'domestic_checkout_v1') {
        // The order endpoint is authoritative. A configuration race may have
        // committed a legacy order after this page advertised secure estimates;
        // continue with that server-priced order rather than discarding its ID
        // and creating duplicate inventory/notification side effects on retry.
        setEnforcedOrder(order);
        setLegacyOrderNeedsConfirmation(true);
        setStep('payment');
        setIsCreatingOrder(false);
        return;
      }

      const capability = order.checkout_capability ?? undefined;
      setCheckoutCapability(capability);
      saveCheckoutCapability(order.id, capability);
      saveCheckoutCapability(order.order_number, capability);
      setEnforcedOrder(order);
      const requestKey = newIdempotencyKey('estimate');
      setEstimateRequestKey(requestKey);
      const estimate = await checkoutService.createCheckoutEstimate(order.id, requestKey, capability);
      setCheckoutEstimate(estimate);
      // The estimate is server-owned. Only expose payment after its delivery
      // options are available for the newly created checkout order.
      setStep('payment');
      setIsCreatingOrder(false);
    } catch (error: any) {
      if (error.response?.status === 404 || error.response?.status === 410) {
        discardExpiredCheckout();
      }
      const detail = error.response?.data?.detail;
      if (error.response?.status === 409 && detail && typeof detail === 'object' && detail.checkout_quote) {
        const quote = detail.checkout_quote as CheckoutQuote;
        setCheckoutQuote(quote);
        syncCartFromQuote(quote);
        if (orderReview || !secureShipping) {
          setOrderReview((prev) => ({
            summary: {
              currency: quote.currency,
              subtotal: Number(quote.subtotal),
              shipping_cost: Number(quote.shipping_cost),
              tax_amount: Number(quote.tax_amount),
              discount_amount: Number(quote.discount_amount),
              total_amount: Number(quote.total_amount),
              items_count: quote.items.reduce((sum, i) => sum + i.quantity, 0),
              estimated_delivery_days: prev?.summary.estimated_delivery_days,
            },
            items: quote.items.map((item) => ({
              product_id: item.product_id,
              product_title: item.product_title,
              variant_id: item.variant_id ?? undefined,
              variant_details: item.variant_details ?? undefined,
              unit_price: Number(item.unit_price),
              currency: quote.currency,
              quantity: item.quantity,
              subtotal: Number(item.subtotal),
              vendor_name: '',
              previous_unit_price:
                item.previous_unit_price !== null && item.previous_unit_price !== undefined
                  ? Number(item.previous_unit_price)
                  : null,
              price_changed: Boolean(item.price_changed),
            })),
            shipping_rate: prev?.shipping_rate,
            applied_promo: prev?.applied_promo,
            checkout_quote: quote,
          }));
        }
        setPriceChangeNotice({
          message:
            detail.message ||
            quote.price_change_message ||
            'Item prices have changed since you last reviewed your bag. Please review and confirm the updated prices before placing your order.',
          quote,
        });
        setIsCreatingOrder(false);
        return;
      }
      const errorMessage = typeof detail === 'string'
        ? detail
        : detail?.message || error.message || 'Failed to create order. Please try again.';
      if (/insufficient stock|out of stock|not available/i.test(errorMessage)) {
        setStockConflictMessage(errorMessage);
        void validateCheckoutStock();
        setIsCreatingOrder(false);
        return;
      }
      alert(errorMessage);
      setIsCreatingOrder(false);
    }
  };

  const confirmLegacyOrderTotal = async () => {
    if (!enforcedOrder || !legacyOrderNeedsConfirmation) return;
    setLegacyOrderNeedsConfirmation(false);
    await initializeOrderPayment(enforcedOrder);
  };

  const refreshCheckoutEstimate = async () => {
    if (!enforcedOrder) throw new Error('Checkout order is unavailable');
    const requestKey = newIdempotencyKey('estimate');
    setEstimateRequestKey(requestKey);
    try {
      const replacement = await checkoutService.createCheckoutEstimate(enforcedOrder.id, requestKey, checkoutCapability);
      setCheckoutEstimate(replacement);
      return replacement;
    } catch (error: any) {
      if (error.response?.status === 404 || error.response?.status === 410) {
        discardExpiredCheckout();
      }
      throw error;
    }
  };

  const recoverCheckoutEstimate = async () => {
    setIsCreatingOrder(true);
    try {
      const estimate = await refreshCheckoutEstimate();
      setCheckoutEstimate(estimate);
      // A successful retry has restored server-owned delivery truth; expose
      // the option selector and payment stage without creating another order.
      setStep('payment');
    } catch (error: any) {
      if (error.response?.status === 404 || error.response?.status === 410) {
        discardExpiredCheckout();
      }
      alert(error.response?.data?.detail || 'Delivery options are still unavailable. Please retry.');
    } finally {
      setIsCreatingOrder(false);
    }
  };

  const restartCheckout = async () => {
    if (!enforcedOrder || isCreatingOrder) return;
    setIsCreatingOrder(true);
    try {
      await checkoutService.cancelOrder(
        enforcedOrder.id,
        'Customer restarted checkout before payment',
        checkoutCapability,
      );
      discardExpiredCheckout();
      setOrderReview(null);
      setCheckoutQuote(null);
      setPriceChangeNotice(null);
      setSelectedShippingRateId('');
      setStep('address');
    } catch (error: any) {
      const terminalAuthorization = error.response?.status === 404 || error.response?.status === 410;
      if (terminalAuthorization) {
        discardExpiredCheckout();
        setOrderReview(null);
        setCheckoutQuote(null);
        setPriceChangeNotice(null);
        setSelectedShippingRateId('');
        setStep('address');
      }
      alert(error.response?.data?.detail || error.message || 'We could not safely restart checkout. Please retry.');
    } finally {
      setIsCreatingOrder(false);
    }
  };

  const selectCheckoutOption = async (estimateId: string, optionId: string) => {
    if (!enforcedOrder) throw new Error('Checkout order is unavailable');

    if (checkoutEstimate?.selected_option && checkoutEstimate.selected_option.id !== optionId) {
      const targetOption = checkoutEstimate.options.find(opt => opt.id === optionId);
      try {
        try {
          await checkoutService.cancelOrder(
            enforcedOrder.id,
            'Customer changed delivery option before payment',
            checkoutCapability,
          );
        } catch (cancelError: any) {
          const terminalCancel = cancelError.response?.status === 404 || cancelError.response?.status === 410;
          if (!terminalCancel) throw cancelError;
        }
        clearCheckoutCapability();
        selectionKeys.clear();
        const replacementOrder = await checkoutService.createOrder(buildCurrentOrderRequest());
        const replacementCapability = replacementOrder.checkout_capability ?? undefined;
        setCheckoutCapability(replacementCapability);
        saveCheckoutCapability(replacementOrder.id, replacementCapability);
        saveCheckoutCapability(replacementOrder.order_number, replacementCapability);
        setEnforcedOrder(replacementOrder);
        const requestKey = newIdempotencyKey('estimate');
        setEstimateRequestKey(requestKey);
        const replacementEstimate = await checkoutService.createCheckoutEstimate(
          replacementOrder.id,
          requestKey,
          replacementCapability,
        );
        const matchedOption = replacementEstimate.options.find(
          opt =>
            opt.id === optionId ||
            (targetOption &&
              (opt.option_key === targetOption.option_key ||
                (opt.service_code === targetOption.service_code &&
                  opt.service_label === targetOption.service_label))),
        );
        if (!matchedOption) {
          setCheckoutEstimate(replacementEstimate);
          return replacementEstimate;
        }
        const replacementIdentity = `${replacementEstimate.id}:${matchedOption.id}`;
        const replacementSelectionKey = newIdempotencyKey('selection');
        selectionKeys.set(replacementIdentity, replacementSelectionKey);
        const selectedEstimate = await checkoutService.selectCheckoutEstimateOption(
          replacementOrder.id,
          replacementEstimate.id,
          matchedOption.id,
          replacementSelectionKey,
          replacementCapability,
        );
        setAddressChangedAfterShipping(false);
        setCheckoutEstimate(selectedEstimate);
        return selectedEstimate;
      } catch (error: any) {
        if (error.response?.status === 404 || error.response?.status === 410) {
          discardExpiredCheckout();
        }
        throw error;
      }
    }

    const identity = `${estimateId}:${optionId}`;
    const selectionKey = selectionKeys.get(identity) ?? newIdempotencyKey('selection');
    selectionKeys.set(identity, selectionKey);
    try {
      const selectedEstimate = await checkoutService.selectCheckoutEstimateOption(
        enforcedOrder.id,
        estimateId,
        optionId,
        selectionKey,
        checkoutCapability,
      );
      setAddressChangedAfterShipping(false);
      setCheckoutEstimate(selectedEstimate);
      return selectedEstimate;
    } catch (error: any) {
      if (error.response?.status === 404 || error.response?.status === 410) {
        discardExpiredCheckout();
      }
      throw error;
    }
  };

  const handleStripePaymentSuccess = async () => {
    try {
      if (currentPaymentGateway !== 'stripe') {
        throw new Error('Payment initialization response is incomplete');
      }
      // Verify payment with backend
      const verification = await paymentService.verifyPayment({
        payment_intent_id: stripePaymentIntentId,
        payment_gateway: currentPaymentGateway,
      });
      if (verification.status !== true) {
        throw new Error('Payment verification is not complete');
      }

      // Clear cart and navigate to success
      preserveCheckoutCapabilityForReadback(currentOrderId, checkoutCapability);
      CartService.clearCart();
      setShowStripePaymentModal(false);
      navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${currentOrderId}&payment=success`);
    } catch (error: any) {
      console.error('Payment verification error:', error);
      setShowStripePaymentModal(false);
      if (enforcedOrder?.checkout_access_mode === 'guest_capability' && checkoutCapability) {
        const terminalAuthorization = error.response?.status === 404 || error.response?.status === 410;
        setIsCreatingOrder(false);
        if (terminalAuthorization) {
          discardExpiredCheckout();
          alert('Checkout access expired. Payment recovery is no longer available.');
        } else {
          setPaymentRetryAvailable(true);
          alert('We could not confirm your payment yet. Your saved order is still available; retry payment to reconcile it.');
        }
        return;
      }
      navigate(`${ROUTES.ORDER_SUCCESS}?orderId=${currentOrderId}&payment=verification_failed`);
    }
  };

  const handleStripePaymentError = (error: string) => {
    console.error('Stripe payment error:', error);
    alert(`Payment failed: ${error}`);
    setIsCreatingOrder(false);
  };

  const handleStripePaymentClose = () => {
    setShowStripePaymentModal(false);
    setIsCreatingOrder(false);
    if (enforcedOrder && currentOrderId === enforcedOrder.id) {
      setPaymentRetryAvailable(true);
      alert('Payment cancelled. Your order is saved; retry payment when you are ready.');
    }
  };

  // Email validation regex
  const isValidEmail = (email: string): boolean => {
    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    return emailRegex.test(email);
  };

  const isValidNigerianPhone = (value: string): boolean => {
    const digits = value.replace(/\D/g, '');
    return /^(0|234)[789]\d{9}$/.test(digits);
  };

  const isValidCheckoutPhone = (value: string): boolean => {
    if (isDraftNigeria) return isValidNigerianPhone(value);
    const digits = value.replace(/\D/g, '');
    return digits.length >= 7 && digits.length <= 15;
  };

  const hasEmail = email.trim().length > 3 && isValidEmail(email);
  const isAddressVerified = isDraftNigeria
    ? Boolean(
        verifiedAddressSelection &&
        newAddress.address_line1.trim() === verifiedAddressSelection.addressLine1.trim() &&
        newAddress.city.trim().toLowerCase() === verifiedAddressSelection.city.trim().toLowerCase() &&
        newAddress.state.trim() === verifiedAddressSelection.state.trim()
      )
    : Boolean(
        newAddress.address_line1.trim() &&
        newAddress.city.trim() &&
        newAddress.state.trim()
      );
  const isAddressComplete = Boolean(
    newAddress.full_name.trim() &&
    newAddress.phone_number.trim() &&
    isValidCheckoutPhone(newAddress.phone_number) &&
    newAddress.address_line1.trim() &&
    isAddressVerified &&
    !isResolvingSuggestion &&
    newAddress.city.trim() &&
    newAddress.state.trim() &&
    (!postalCodeRequired || isValidDhlPostalCode(newAddress.postal_code)) &&
    (!newAddress.postal_code?.trim() || newAddress.postal_code.trim().length <= 12) &&
    newAddress.country.trim()
  );
  const missingAddressFields = [
    !newAddress.full_name.trim() ? 'full name' : '',
    !newAddress.address_line1.trim() ? 'street address' : '',
    !newAddress.city.trim() ? 'city' : '',
    !newAddress.state.trim() ? 'state' : '',
    postalCodeRequired && !newAddress.postal_code?.trim() ? 'postal code' : '',
    !newAddress.country.trim() ? 'country' : '',
  ].filter(Boolean);
  const phoneSaveGuidance = !newAddress.phone_number.trim()
    ? 'Enter a phone number so delivery partners can reach you.'
    : !isValidCheckoutPhone(newAddress.phone_number)
      ? isDraftNigeria
        ? 'Complete the phone number in Nigerian format, e.g. 08012345678.'
        : 'Enter a valid international phone number (7–15 digits, e.g. +14155550100).'
      : '';
  const postalCodeSaveGuidance = postalCodeRequired && !isValidDhlPostalCode(newAddress.postal_code)
    ? newAddress.postal_code?.trim()
      ? 'Enter a postal code with 12 characters or fewer for DHL delivery estimates.'
      : ''
    : '';
  const addressVerificationGuidance = !isAddressVerified
    ? 'Select a verified address suggestion from Google Maps to save this address.'
    : '';
  const addressSaveGuidance = !shippingConfigLoaded
    ? 'Loading delivery configuration before this address can be saved.'
    : shippingConfigError
      ? 'Delivery configuration could not be loaded. Retry before saving this address.'
      : phoneSaveGuidance || postalCodeSaveGuidance || (
    missingAddressFields.length
      ? `Complete ${missingAddressFields.join(', ')} to save this address.`
      : addressVerificationGuidance
  );
  const hasSelectedAddress = !!selectedAddressId;
  const hasSelectedShipping = !!selectedShippingRateId;
  const hasSelectedEstimateOption = Boolean(checkoutEstimate?.selected_option);
  const canPurchase = paymentOptions.length > 0 && step === 'payment' && hasEmail && hasSelectedAddress && !showNewAddressForm && (secureShipping || (hasSelectedShipping && orderReview)) && (!enforcedOrder || (enforcedOrder.workflow_cohort === 'domestic_checkout_v1' && hasSelectedEstimateOption)) && !priceChangeNotice && !hasStockIssues && !isValidatingStock;

  const selectedShippingRate = shippingRates.find(rate => rate.id === selectedShippingRateId);
  const shippingRateInSelectedCurrency = selectedShippingRate
    ? convertCurrencyWithRates(Number(selectedShippingRate.base_rate), 'NGN', currency, exchangeRates)
    : 0;
  const promoDiscountInSelectedCurrency = appliedPromo
    ? convertCurrencyWithRates(
        Number(appliedPromo.discount_amount || 0),
        appliedPromo.currency || 'NGN',
        currency,
        exchangeRates,
      )
    : 0;
  const reviewSummaryCurrency = orderReview?.summary.currency ?? checkoutQuote?.currency ?? 'NGN';
  const committedLegacyOrder = enforcedOrder?.workflow_cohort !== 'domestic_checkout_v1'
    ? enforcedOrder
    : null;
  const quotedLineItems = checkoutQuote?.items?.length
    ? checkoutQuote.items
    : orderReview?.items?.length
      ? orderReview.items
      : [];

  // Calculate tax and total for checkout display (before order review is available)
  const TAX_RATE = 0.075; // 7.5% VAT
  const calculateCheckoutTax = () => {
    if (checkoutEstimate?.selected_option && isValidServerMoney(checkoutEstimate.server_tax_amount, true)) {
      return Number(checkoutEstimate.server_tax_amount);
    }
    if (orderReview) return orderReview.summary.tax_amount;
    if (checkoutQuote) return Number(checkoutQuote.tax_amount);
    // Calculate tax on subtotal (before order review is created)
    const subtotal = cartSubtotalInSelectedCurrency;
    return Math.round(subtotal * TAX_RATE * 100) / 100;
  };

  const calculateCheckoutTotal = () => {
    if (orderReview) return orderReview.summary.total_amount;
    if (checkoutQuote) return Number(checkoutQuote.total_amount);
    // Calculate total (before order review is created)
    const subtotal = Number(cartSubtotalInSelectedCurrency);
    const shipping = Number(shippingRateInSelectedCurrency);
    const tax = calculateCheckoutTax();
    const discount = Number(promoDiscountInSelectedCurrency);
    return subtotal + shipping + tax - discount;
  };

  const goBackToBag = () => navigate(ROUTES.CART);

  const handleEmailConfirm = () => {
    if (hasStockIssues || isValidatingStock) return;
    setEmailError('');

    if (!email.trim()) {
      setEmailError('Please enter your email address');
      return;
    }

    if (!isValidEmail(email)) {
      setEmailError('Please enter a valid email address');
      return;
    }

    setIsEmailConfirmed(true);
    setIsEditingEmail(false);
    setStep('address');

    if (isGuestCheckout) {
      sessionStorage.setItem('shopsoma_guest_email', email.trim());
    }
  };

  const handleEditEmail = () => {
    setIsEditingEmail(true);
    setIsEmailConfirmed(false);
  };

  const handleAddressSave = async () => {
    if (showNewAddressForm || hasStockIssues || isValidatingStock) return;
    if (hasSelectedAddress && !selectedAddressNeedsPostalCode) {
      if (secureShipping) {
        // Domestic server-owned estimates require a durable order, but the
        // customer must see a delivery step before any payment controls.
        setStep('shipping');
      } else {
        const success = await handleCalculateShipping();
        if (success) {
          setStep('shipping');
        }
      }
    }
  };

  const handleShippingSave = async () => {
    if (showNewAddressForm || hasStockIssues || isValidatingStock) return;
    setIsReviewingOrder(true);
    try {
      const review = await handleReviewOrder();
      if (review) {
        setAddressChangedAfterShipping(false);
        setStep('payment');
      }
    } finally {
      setIsReviewingOrder(false);
    }
  };

  const renderStepTitle = (label: string, active: boolean) => (
    <p className={`text-sm font-semibold uppercase tracking-[0.2em] ${active ? 'text-dark' : 'text-gray-300'}`}>
      {label}
    </p>
  );

  // Helper function to format price in selected currency
  const formatPrice = (amount: number, sourceCurrency: Currency = 'NGN') => {
    return formatPriceWithConversion(amount, sourceCurrency, displayCurrency, exchangeRates);
  };

  return (
    <Layout showHeader={false}>
      <header className="bg-white border-b border-gray-100">
        <div className="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-3 sm:py-4 flex sm:grid sm:grid-cols-3 items-center justify-between gap-2 sm:gap-4">
          <button
            onClick={goBackToBag}
            className="text-xs sm:text-sm text-primary font-semibold justify-self-start hover:underline order-1"
          >
            ← <span className="hidden sm:inline">Back to </span>Bag
          </button>
          <div className="flex items-center justify-center order-2">
            <Link to="/" className="flex items-center justify-center">
              <img src="/images/somalogo.svg" alt="Shopsoma" className="h-7 sm:h-10 w-auto" />
            </Link>
          </div>
          <div className="flex items-center justify-end gap-2 sm:gap-4 order-3">
            {/* Currency Switcher */}
            {commerceFeatures.usd_switching_enabled && <div className="flex items-center gap-1.5 sm:gap-2 border border-gray-300 rounded-sm px-2 sm:px-3 py-1 sm:py-1.5">
              <button
                onClick={() => void changeCheckoutCurrency('NGN')}
                disabled={isCreatingOrder || isSwitchingCurrency || Boolean(currentPaymentGateway) || showStripePaymentModal}
                className={`text-xs font-semibold transition ${
                  currency === 'NGN'
                    ? 'text-primary'
                    : 'text-gray-400 hover:text-gray-600 disabled:cursor-not-allowed'
                }`}
              >
                NGN
              </button>
              <span className="text-gray-300">|</span>
              <button
                onClick={() => void changeCheckoutCurrency('USD')}
                disabled={isCreatingOrder || isSwitchingCurrency || Boolean(currentPaymentGateway) || showStripePaymentModal}
                className={`text-xs font-semibold transition ${
                  currency === 'USD'
                    ? 'text-primary'
                    : 'text-gray-400 hover:text-gray-600 disabled:cursor-not-allowed'
                }`}
              >
                USD
              </button>
            </div>}
            <span className="hidden md:inline text-xs sm:text-sm text-gray-700">Secure Checkout</span>
          </div>
        </div>
      </header>
      <section className="bg-white py-8 lg:py-12">
        <div className="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8">

          <div className="grid grid-cols-1 lg:grid-cols-[2fr_1fr] gap-10">
            <div className="space-y-6">
              <div className="border-b pb-4">
                <h2 className="text-center text-lg font-semibold uppercase tracking-[0.2em] text-gray-700">Checkout</h2>
              </div>

              {hasStockIssues && stockModalDismissed && (
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-sm border border-red-300 bg-red-50 px-4 py-2.5 text-red-900">
                  <p className="text-xs sm:text-sm font-medium">
                    Checkout is paused while unavailable items are in your bag.
                  </p>
                  <button
                    type="button"
                    onClick={() => setStockModalDismissed(false)}
                    className="px-3 py-1 rounded-sm bg-red-700 text-white text-xs font-semibold hover:bg-red-800 transition"
                  >
                    View unavailable items
                  </button>
                </div>
              )}

              <div className="space-y-8">
                {/* Email Step */}
                <div className="space-y-3">
                  {renderStepTitle('Your Email', true)}
                  <div className="max-w-2xl space-y-2">
                    {isEmailConfirmed && !isEditingEmail ? (
                      // Confirmed email display
                      <div className="flex items-center justify-between py-2 border-b border-gray-200">
                        <div className="flex items-center gap-2">
                          <span className="text-sm text-gray-700">{email}</span>
                          <span className="text-xs text-green-600 bg-green-50 px-2 py-0.5 rounded">✓ Confirmed</span>
                          {isGuestCheckout && (
                            <span className="text-xs text-gray-500 bg-gray-50 px-2 py-0.5 rounded">Guest</span>
                          )}
                        </div>
                        <button
                          type="button"
                          onClick={handleEditEmail}
                          className="text-xs text-primary underline hover:text-primary-dark"
                        >
                          Edit
                        </button>
                      </div>
                    ) : (
                      // Email input mode
                      <>
                        <div className="flex flex-col sm:flex-row items-stretch sm:items-end gap-3 sm:gap-4">
                          <div className="flex-1">
                            <label className="text-xs text-gray-500">Email</label>
                            <input
                              type="email"
                              value={email}
                              onChange={(e) => {
                                setEmail(e.target.value);
                                setEmailError('');
                              }}
                              onKeyPress={(e) => {
                                if (e.key === 'Enter') {
                                  handleEmailConfirm();
                                }
                              }}
                              className={`w-full px-3 py-2 text-sm rounded-sm border ${emailError ? 'border-red-500' : 'border-gray-300'} focus:border-primary focus:outline-none`}
                              placeholder="you@example.com"
                              autoFocus={isEditingEmail}
                            />
                          </div>
                          <button
                            type="button"
                            onClick={handleEmailConfirm}
                            disabled={!hasEmail || hasStockIssues || isValidatingStock}
                            className="px-6 py-2 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50 hover:bg-primary-dark transition"
                          >
                            Confirm
                          </button>
                        </div>
                        {emailError && (
                          <p className="text-xs text-red-500">{emailError}</p>
                        )}
                        {!isEmailConfirmed && isGuestCheckout && (
                          <div className="pt-3 flex items-center justify-between text-xs">
                            <span className="text-gray-600">
                              Already have an account?{' '}
                              <Link
                                to="/login"
                                state={{ from: { pathname: '/checkout' } }}
                                className="text-primary font-semibold hover:underline"
                              >
                                Sign in
                              </Link>
                            </span>
                            <span className="text-gray-400">enter your email to continue as a guest</span>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                </div>

                {/* Address Step */}
                <div className="space-y-4">
                  {renderStepTitle('Addresses', step !== 'email')}
                  {step === 'address' || step === 'shipping' || step === 'payment' ? (
                    <div className="space-y-3 max-w-2xl">
                      {isGuestCheckout && !showNewAddressForm && addresses.length === 0 && (
                        <div className="bg-gray-50 border border-gray-200 p-4 rounded-sm space-y-2">
                          <p className="text-xs text-gray-600">
                            <span className="font-semibold">Guest Checkout</span>
                            {' - '}You're checking out as a guest.
                            <Link
                              to={ROUTES.REGISTER}
                              state={{
                                from: { pathname: ROUTES.CHECKOUT },
                                prefillEmail: email,
                              }}
                              className="text-primary font-semibold hover:underline ml-1"
                            >
                              Create an account
                            </Link>
                            {' '}to save your address for faster checkout next time.
                          </p>
                        </div>
                      )}
                      {isLoadingAddresses ? (
                        <p className="text-sm text-gray-500">Loading addresses...</p>
                      ) : (
                        <>
                          {/* Existing Addresses */}
                          {addresses.filter(addr => addr.address_type === 'shipping').map((addr) => (
                            <div
                              key={addr.id}
                              className={`w-full border border-gray-200 px-4 py-3 rounded-sm flex items-start gap-4 ${
                                selectedAddressId === addr.id ? 'bg-gray-50 border-primary' : ''
                              }`}
                            >
                              <button
                                type="button"
                                disabled={isPaymentLocked || isCheckoutRequestPending || isSwitchingCurrency}
                                onClick={() => void handleSelectSavedAddress(addr.id)}
                                className="flex-1 text-left"
                              >
                                <p className="text-sm font-semibold text-gray-800">{addr.full_name}</p>
                                <p className="text-xs text-gray-600">
                                  {(addr.house_number || addr.address_line2) ? `${addr.house_number || addr.address_line2}, ${addr.address_line1}` : addr.address_line1}, {addr.city}, {addr.state}, {addr.country}
                                </p>
                                <p className="text-xs text-gray-500">{addr.phone_number}</p>
                              </button>
                              <button
                                type="button"
                                aria-label="Edit delivery address"
                                disabled={isPaymentLocked || isCheckoutRequestPending || isSwitchingCurrency}
                                onClick={() => {
                                  const normalizedAddrCountry = normalizeCountryName(addr.country);
                                  const normalizedAddrState = isNigerianCountry(normalizedAddrCountry)
                                    ? normalizeNigerianState(addr.state) || addr.state
                                    : addr.state;
                                  const existingHouseNumber = addr.house_number ?? addr.address_line2 ?? '';
                                  resetAutocompleteState();
                                  setNewAddress({
                                    full_name: addr.full_name,
                                    phone_number: addr.phone_number,
                                    address_line1: addr.address_line1,
                                    address_line2: existingHouseNumber,
                                    house_number: existingHouseNumber,
                                    city: addr.city,
                                    state: normalizedAddrState,
                                    postal_code: addr.postal_code || '',
                                    country: normalizedAddrCountry,
                                    address_type: addr.address_type,
                                    is_default: addr.is_default,
                                  });
                                  if (addr.address_line1.trim()) {
                                    setVerifiedAddressSelection({
                                      placeId: `saved-${addr.id}`,
                                      formattedAddress: [addr.address_line1, addr.city, normalizedAddrState, normalizedAddrCountry].filter(Boolean).join(', '),
                                      addressLine1: addr.address_line1,
                                      addressLine2: existingHouseNumber || undefined,
                                      city: addr.city,
                                      state: normalizedAddrState,
                                      postalCode: addr.postal_code || '',
                                      country: normalizedAddrCountry,
                                    });
                                  }
                                  setEditingAddressId(addr.id);
                                  setShowNewAddressForm(true);
                                }}
                                className="text-xs font-ui uppercase tracking-[0.2em] text-primary hover:text-primary-dark"
                              >
                                Edit
                              </button>
                            </div>
                          ))}

                          {/* New Address Form */}
                          {showNewAddressForm ? (
                            <div className="border border-gray-200 p-4 rounded-sm space-y-3">
                              <h3 className="text-sm font-semibold text-gray-800">{editingAddressId ? 'Edit Address' : 'New Address'}</h3>
                              <div>
                                <label className="text-xs text-gray-500">Full Name</label>
                                <input
                                  type="text"
                                  aria-label="Full Name"
                                    value={newAddress.full_name}
                                  onChange={(e) => setNewAddress({ ...newAddress, full_name: e.target.value })}
                                  className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 text-sm"
                                  required
                                />
                              </div>
                              <div>
                                <label className="text-xs text-gray-500">Country</label>
                                <select
                                  aria-label="Country"
                                  value={newAddress.country || 'Nigeria'}
                                  onChange={(e) => {
                                    const nextCountry = e.target.value;
                                    const currentNormalizedCountry = normalizeCountryName(newAddress.country).toLowerCase();
                                    const nextNormalizedCountry = normalizeCountryName(nextCountry).toLowerCase();
                                    const countryChanged = currentNormalizedCountry !== nextNormalizedCountry;
                                    const editingAddr = editingAddressId ? addresses.find(a => a.id === editingAddressId) : null;
                                    const hadPreviousCountryAddress = Boolean(
                                      countryChanged && (
                                        (editingAddr &&
                                          newAddress.address_line1.trim() === editingAddr.address_line1.trim() &&
                                          normalizeCountryName(editingAddr.country).toLowerCase() !== nextNormalizedCountry) ||
                                        (verifiedAddressSelection &&
                                          normalizeCountryName(verifiedAddressSelection.country).toLowerCase() !== nextNormalizedCountry)
                                      )
                                    );
                                    const currentStreetInput = newAddress.address_line1;
                                    resetAutocompleteState();
                                    setNewAddress(prev => ({
                                      ...prev,
                                      country: nextCountry,
                                      address_line1: hadPreviousCountryAddress ? '' : prev.address_line1,
                                      city: hadPreviousCountryAddress ? '' : prev.city,
                                      state: countryChanged ? '' : prev.state,
                                      postal_code: hadPreviousCountryAddress ? '' : prev.postal_code,
                                    }));
                                    if (countryChanged && !hadPreviousCountryAddress && currentStreetInput.trim().length >= 2) {
                                      triggerAddressAutocomplete(currentStreetInput, true, nextCountry);
                                    }
                                  }}
                                  className="w-full border-b border-gray-300 bg-white focus:border-primary focus:outline-none py-2 text-sm"
                                  required
                                >
                                  {SUPPORTED_CHECKOUT_COUNTRIES.map((c) => (
                                    <option key={c.iso2} value={c.name}>{c.name}</option>
                                  ))}
                                </select>
                              </div>
                              <div>
                                <label className="text-xs text-gray-500">Phone number <span className="text-red-500">*</span></label>
                                <div className="flex items-center gap-2 border-b border-gray-300 focus-within:border-primary py-2">
                                  {isDraftNigeria && (
                                    <span className="inline-flex items-center gap-2 text-xs font-ui text-gray-500">
                                      <span className="inline-flex h-4 w-6 overflow-hidden rounded-sm border border-gray-200">
                                        <span className="h-full w-2 bg-[#137a3a]" />
                                        <span className="h-full w-2 bg-white" />
                                        <span className="h-full w-2 bg-[#137a3a]" />
                                      </span>
                                      +234
                                    </span>
                                  )}
                                  <input
                                    type="tel"
                                    value={newAddress.phone_number}
                                    onChange={(e) => setNewAddress({ ...newAddress, phone_number: e.target.value })}
                                    className="w-full bg-transparent focus:outline-none text-sm"
                                    inputMode="tel"
                                    pattern={isDraftNigeria ? '^(0|234)[789]\\d{9}$' : '^\\+?[0-9\\s\\-()]{7,20}$'}
                                    title={
                                      isDraftNigeria
                                        ? 'Enter a valid Nigerian phone number (e.g. 08012345678 or 2348012345678)'
                                        : 'Enter a valid international phone number (e.g. +14155550100)'
                                    }
                                    placeholder={isDraftNigeria ? '08012345678' : '+14155550100'}
                                    required
                                  />
                                </div>
                                <p className={`mt-1 text-xs ${phoneSaveGuidance ? 'text-amber-700' : 'text-gray-500'}`}>
                                  {phoneSaveGuidance || (isDraftNigeria
                                    ? 'Required for delivery updates. Use 08012345678 or 2348012345678.'
                                    : 'Required for DHL international delivery updates (include country code, e.g. +14155550100).')}
                                </p>
                              </div>
                              <div className="relative">
                                <div className="flex items-center justify-between gap-2">
                                  <label className="text-xs text-gray-500" htmlFor="checkout-street-address">
                                    Street Address <span className="text-red-500">*</span>
                                  </label>
                                  {isAddressVerified && !verifiedAddressSelection?.placeId.startsWith('saved-') && (
                                    <span className="inline-flex items-center gap-1 rounded bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                                      ✓ Verified address
                                    </span>
                                  )}
                                </div>
                                <div className="relative">
                                  <input
                                    id="checkout-street-address"
                                    type="text"
                                    role="combobox"
                                    aria-label="Street Address"
                                    aria-autocomplete="list"
                                    aria-expanded={isSuggestionsOpen && (isLoadingSuggestions || addressSuggestions.length > 0)}
                                    aria-controls="checkout-address-suggestions"
                                    aria-activedescendant={
                                      activeSuggestionIndex >= 0
                                        ? `checkout-address-suggestion-${activeSuggestionIndex}`
                                        : undefined
                                    }
                                    autoComplete="off"
                                    value={newAddress.address_line1}
                                    placeholder="Start typing your street address..."
                                    onFocus={() => {
                                      if (addressSuggestions.length > 0 && (!isAddressVerified || verifiedAddressSelection?.placeId.startsWith('saved-'))) {
                                        setIsSuggestionsOpen(true);
                                      } else if (
                                        newAddress.address_line1.trim().length >= 2 &&
                                        (!isAddressVerified || verifiedAddressSelection?.placeId.startsWith('saved-'))
                                      ) {
                                        triggerAddressAutocomplete(newAddress.address_line1);
                                      }
                                    }}
                                    onChange={(e) => {
                                      const nextValue = e.target.value;
                                      setNewAddress(prev => ({ ...prev, address_line1: nextValue }));
                                      const editingAddr = editingAddressId ? addresses.find(a => a.id === editingAddressId) : null;
                                      const normalizedEditCountry = normalizeCountryName(newAddress.country);
                                      if (
                                        editingAddr &&
                                        nextValue.trim() === editingAddr.address_line1.trim() &&
                                        normalizeCountryName(editingAddr.country).toLowerCase() === normalizedEditCountry.toLowerCase()
                                      ) {
                                        const normalizedEditState = isNigerianCountry(normalizedEditCountry)
                                          ? normalizeNigerianState(newAddress.state) || newAddress.state
                                          : newAddress.state;
                                        setVerifiedAddressSelection({
                                          placeId: `saved-${editingAddr.id}`,
                                          formattedAddress: [editingAddr.address_line1, newAddress.city, normalizedEditState, normalizedEditCountry].filter(Boolean).join(', '),
                                          addressLine1: editingAddr.address_line1,
                                          addressLine2: newAddress.address_line2 || undefined,
                                          city: newAddress.city,
                                          state: normalizedEditState,
                                          postalCode: newAddress.postal_code || '',
                                          country: normalizedEditCountry,
                                        });
                                      } else {
                                        setVerifiedAddressSelection(null);
                                      }
                                      triggerAddressAutocomplete(nextValue);
                                    }}
                                    onKeyDown={(e) => {
                                      if (!isSuggestionsOpen || addressSuggestions.length === 0) {
                                        if (e.key === 'Escape') {
                                          setIsSuggestionsOpen(false);
                                        }
                                        return;
                                      }
                                      if (e.key === 'ArrowDown') {
                                        e.preventDefault();
                                        setActiveSuggestionIndex(prev =>
                                          prev < addressSuggestions.length - 1 ? prev + 1 : 0
                                        );
                                      } else if (e.key === 'ArrowUp') {
                                        e.preventDefault();
                                        setActiveSuggestionIndex(prev =>
                                          prev > 0 ? prev - 1 : addressSuggestions.length - 1
                                        );
                                      } else if (e.key === 'Enter' && activeSuggestionIndex >= 0) {
                                        e.preventDefault();
                                        void handleSelectAddressSuggestion(addressSuggestions[activeSuggestionIndex]);
                                      } else if (e.key === 'Escape') {
                                        e.preventDefault();
                                        setIsSuggestionsOpen(false);
                                      }
                                    }}
                                    className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 pr-8 text-sm"
                                    required
                                  />
                                  {(isLoadingSuggestions || isResolvingSuggestion) && (
                                    <span
                                      aria-hidden="true"
                                      className="pointer-events-none absolute right-1 top-1/2 -translate-y-1/2 inline-block h-4 w-4 animate-spin rounded-full border-2 border-gray-300 border-t-primary"
                                    />
                                  )}
                                </div>

                                {isSuggestionsOpen && (isLoadingSuggestions || addressSuggestions.length > 0 || (hasSearchedSuggestions && !addressAutocompleteError && newAddress.address_line1.trim().length >= 2)) && (
                                  <div className="mt-1 w-full max-h-60 overflow-y-auto rounded-sm border border-gray-200 bg-white shadow-lg z-30">
                                    {isLoadingSuggestions && (
                                      <div
                                        role="status"
                                        aria-live="polite"
                                        className="flex items-center gap-2 px-3 py-3 text-xs sm:text-sm text-gray-600"
                                      >
                                        <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-gray-300 border-t-primary" />
                                        <span>Searching Google Maps addresses...</span>
                                      </div>
                                    )}
                                    {!isLoadingSuggestions && addressSuggestions.length > 0 && (
                                      <>
                                        <ul
                                          id="checkout-address-suggestions"
                                          role="listbox"
                                          aria-label="Google Maps address suggestions"
                                          className="divide-y divide-gray-100"
                                        >
                                          {addressSuggestions.map((suggestion, index) => (
                                            <li
                                              key={suggestion.placeId}
                                              id={`checkout-address-suggestion-${index}`}
                                              role="option"
                                              aria-selected={index === activeSuggestionIndex}
                                            >
                                              <button
                                                type="button"
                                                onMouseDown={(e) => e.preventDefault()}
                                                onClick={() => void handleSelectAddressSuggestion(suggestion)}
                                                className={`w-full text-left px-3 py-2.5 sm:py-2 min-h-[44px] flex flex-col justify-center transition ${
                                                  index === activeSuggestionIndex
                                                    ? 'bg-gray-100 text-gray-900'
                                                    : 'hover:bg-gray-50 text-gray-800'
                                                }`}
                                              >
                                                <span className="text-xs sm:text-sm font-medium text-gray-900 break-words">
                                                  {suggestion.mainText}
                                                </span>
                                                {suggestion.secondaryText && (
                                                  <span className="text-[11px] sm:text-xs text-gray-500 break-words">
                                                    {suggestion.secondaryText}
                                                  </span>
                                                )}
                                              </button>
                                            </li>
                                          ))}
                                        </ul>
                                        <div className="px-3 py-1.5 bg-gray-50 border-t border-gray-100 flex items-center justify-end">
                                          <span className="text-[10px] uppercase tracking-wider text-gray-400">
                                            Powered by Google Maps
                                          </span>
                                        </div>
                                      </>
                                    )}
                                    {!isLoadingSuggestions && hasSearchedSuggestions && addressSuggestions.length === 0 && !addressAutocompleteError && (
                                      <div className="px-3 py-3 text-xs sm:text-sm text-gray-500" role="status">
                                        No matching Google Maps addresses found. Try entering a nearby street or landmark.
                                      </div>
                                    )}
                                  </div>
                                )}

                                {isResolvingSuggestion && (
                                  <p className="mt-1.5 text-xs text-gray-600" role="status" aria-live="polite">
                                    Verifying selected address with Google Maps...
                                  </p>
                                )}

                                {addressAutocompleteError && (
                                  <div
                                    role="alert"
                                    className="mt-2 rounded-sm border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2"
                                  >
                                    <span>{addressAutocompleteError}</span>
                                    <button
                                      type="button"
                                      onClick={() => void triggerAddressAutocomplete(newAddress.address_line1, true)}
                                      className="self-start sm:self-auto font-semibold text-primary underline hover:text-primary-dark whitespace-nowrap"
                                    >
                                      Retry address search
                                    </button>
                                  </div>
                                )}

                                {!isLoadingSuggestions && !isResolvingSuggestion && !addressAutocompleteError && (
                                  isAddressVerified && verifiedAddressSelection ? (
                                    verifiedAddressSelection.placeId.startsWith('saved-') ? (
                                      <p className="mt-1 text-xs text-gray-500">
                                        Click Street Address or type to select a verified Google Maps suggestion.
                                      </p>
                                    ) : (
                                      <p className="mt-1 text-xs text-emerald-700">
                                        Verified with Google Maps: {verifiedAddressSelection.formattedAddress}
                                      </p>
                                    )
                                  ) : !isDraftNigeria && newAddress.address_line1.trim() ? (
                                    <p className="mt-1 text-xs text-gray-500">
                                      {isAddressVerified
                                        ? 'International delivery address ready.'
                                        : 'Select a Google Maps suggestion above or complete your city and state/province below.'}
                                    </p>
                                  ) : newAddress.address_line1.trim() ? (
                                    <p className="mt-1 text-xs text-amber-700">
                                      Select a Google Maps suggestion above to verify your delivery location.
                                    </p>
                                  ) : (
                                    <p className="mt-1 text-xs text-gray-500">
                                      Start typing and choose a verified Google Maps suggestion for accurate shipping.
                                    </p>
                                  )
                                )}
                              </div>
                              <div>
                                <label className="text-xs text-gray-500" htmlFor="checkout-house-number">
                                  House number
                                </label>
                                <input
                                  id="checkout-house-number"
                                  type="text"
                                  aria-label="House number"
                                  value={newAddress.house_number ?? newAddress.address_line2 ?? ''}
                                  onChange={(e) => {
                                    const nextHouseNumber = e.target.value;
                                    setNewAddress(prev => ({
                                      ...prev,
                                      house_number: nextHouseNumber,
                                      address_line2: nextHouseNumber,
                                    }));
                                  }}
                                  className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 text-sm"
                                  placeholder="Optional (e.g. 12B, Plot 4, Flat 2)"
                                />
                              </div>
                              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 sm:gap-4">
                                <div>
                                  <label className="text-xs text-gray-500">City</label>
                                  <input
                                    type="text"
                                    aria-label="City"
                                    value={newAddress.city}
                                    onChange={(e) => {
                                      const nextCity = e.target.value;
                                      setNewAddress({ ...newAddress, city: nextCity });
                                      if (verifiedAddressSelection) {
                                        setVerifiedAddressSelection({
                                          ...verifiedAddressSelection,
                                          city: nextCity,
                                        });
                                      }
                                    }}
                                    className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 text-sm"
                                    required
                                  />
                                </div>
                                <div>
                                  <label className="text-xs text-gray-500">State</label>
                                  {isDraftNigeria ? (
                                    <select
                                      aria-label="State"
                                      value={newAddress.state}
                                      onChange={(e) => {
                                        const nextState = e.target.value;
                                        setNewAddress({ ...newAddress, state: nextState });
                                        if (verifiedAddressSelection) {
                                          setVerifiedAddressSelection({
                                            ...verifiedAddressSelection,
                                            state: nextState,
                                          });
                                        }
                                      }}
                                      className="w-full border-b border-gray-300 bg-white focus:border-primary focus:outline-none py-2 text-sm"
                                      required
                                    >
                                      <option value="" disabled>Select state</option>
                                      {NIGERIA_STATES.map((state) => <option key={state} value={state}>{state}</option>)}
                                    </select>
                                  ) : (
                                    <input
                                      type="text"
                                      aria-label="State"
                                      value={newAddress.state}
                                      onChange={(e) => {
                                        const nextState = e.target.value;
                                        setNewAddress({ ...newAddress, state: nextState });
                                        if (verifiedAddressSelection) {
                                          setVerifiedAddressSelection({
                                            ...verifiedAddressSelection,
                                            state: nextState,
                                          });
                                        }
                                      }}
                                      placeholder="State / Province / Region"
                                      className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 text-sm"
                                      required
                                    />
                                  )}
                                </div>
                              </div>
                              <div>
                                <label className="text-xs text-gray-500" htmlFor="checkout-postal-code">
                                  Postal code {postalCodeRequired && <span className="text-red-500">*</span>}
                                </label>
                                <input
                                  id="checkout-postal-code"
                                  type="text"
                                  aria-label="Postal code"
                                  autoComplete="postal-code"
                                  inputMode={isDraftNigeria ? 'numeric' : 'text'}
                                  maxLength={12}
                                  value={newAddress.postal_code || ''}
                                  onChange={(e) => setNewAddress({ ...newAddress, postal_code: e.target.value })}
                                  className="w-full border-b border-gray-300 focus:border-primary focus:outline-none py-2 text-sm"
                                  placeholder={isDraftNigeria ? '100001' : 'Postal / ZIP code'}
                                  required={postalCodeRequired}
                                />
                                {postalCodeRequired && (
                                  <p className="mt-1 text-xs text-gray-500">
                                    Required for DHL delivery estimates.
                                  </p>
                                )}
                              </div>
                              <div className="pt-2">
                                <label className="inline-flex items-center gap-2 text-sm text-gray-600 cursor-pointer">
                                  <input
                                    type="checkbox"
                                    checked={newAddress.is_default}
                                    onChange={(e) => setNewAddress({ ...newAddress, is_default: e.target.checked })}
                                    className="h-4 w-4 border-gray-400 text-primary focus:ring-primary"
                                  />
                                  Set as default shipping address
                                </label>
                              </div>
                              <div className="flex flex-col sm:flex-row gap-2">
                                <button
                                  type="button"
                                  onClick={handleCreateAddress}
                                  disabled={!isAddressComplete || !shippingConfigLoaded || shippingConfigError || isCheckoutRequestPending}
                                  className="flex-1 py-2.5 sm:py-2 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50"
                                >
                                  {editingAddressId ? 'Save changes' : 'Save Address'}
                                </button>
                                <button
                                  type="button"
                                  onClick={() => {
                                    resetAutocompleteState();
                                    setShowNewAddressForm(false);
                                    setEditingAddressId(null);
                                  }}
                                  disabled={isCheckoutRequestPending}
                                  className="px-4 py-2.5 sm:py-2 rounded-sm border border-gray-300 text-sm disabled:opacity-50"
                                >
                                  Cancel
                                </button>
                              </div>
                              {(!isAddressComplete || !shippingConfigLoaded || shippingConfigError) && addressSaveGuidance && (
                                <p className="text-xs text-amber-700">
                                  {addressSaveGuidance}
                                </p>
                              )}
                            </div>
                          ) : !isGuestCheckout || addresses.length === 0 ? (
                            <button
                              type="button"
                              disabled={isPaymentLocked || isCheckoutRequestPending || isSwitchingCurrency}
                              onClick={() => {
                                setEditingAddressId(null);
                                resetNewAddress();
                                setShowNewAddressForm(true);
                              }}
                              className="w-full py-3 border border-dashed border-gray-300 rounded-sm text-sm text-gray-600 hover:border-primary hover:text-primary"
                            >
                              + Add New Address
                            </button>
                          ) : null}

                          <div className="pt-4">
                            {shippingConfigError && (
                              <div className="mb-3 space-y-2" role="alert">
                                <p className="text-sm text-red-700">
                                  Delivery configuration could not be loaded. Retry before continuing.
                                </p>
                                <button
                                  type="button"
                                  onClick={() => setShippingConfigRetry(value => value + 1)}
                                  className="text-sm font-semibold text-primary underline"
                                >
                                  Retry delivery configuration
                                </button>
                              </div>
                            )}
                            {selectedAddressNeedsPostalCode && (
                              <p className="mb-3 text-sm text-amber-700" role="alert">
                                {selectedAddressPostalCodeGuidance}
                              </p>
                            )}
                            {step === 'address' && addressChangedAfterShipping && !showNewAddressForm && !selectedAddressNeedsPostalCode && (
                              <p className="mb-3 text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-sm px-3 py-2" role="status">
                                Delivery address updated. Continue to recalculate shipping options for this address.
                              </p>
                            )}
                            <button
                              type="button"
                              onClick={handleAddressSave}
                              disabled={step !== 'address' || showNewAddressForm || !hasSelectedAddress || selectedAddressNeedsPostalCode || isCheckoutRequestPending || !shippingConfigLoaded || shippingConfigError || isPaymentLocked || isSwitchingCurrency || hasStockIssues || isValidatingStock}
                              className="w-full py-3 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50"
                            >
                              {isLoadingShipping ? 'Calculating Shipping...' : 'Continue'}
                            </button>
                          </div>
                        </>
                      )}
                    </div>
                  ) : (
                    <p className="text-gray-300 text-sm">Addresses</p>
                  )}
                </div>

                {/* Shipping Step */}
                <div className="space-y-4">
                  <div className="flex items-center justify-between gap-2 max-w-2xl">
                    {renderStepTitle('Shipping Method', step === 'shipping' || step === 'payment')}
                    {(step === 'shipping' || step === 'payment') && !isPaymentLocked && (
                      <button
                        type="button"
                        onClick={() => void handleReturnToAddressSelection()}
                        disabled={isCheckoutRequestPending || isSwitchingCurrency}
                        className="text-xs font-semibold text-primary underline hover:text-primary-dark disabled:opacity-50"
                      >
                        Change delivery address
                      </button>
                    )}
                  </div>
                  {secureShipping ? step === 'shipping' ? (
                    <div className="space-y-3 rounded-sm border border-gray-200 p-4">
                      {addressChangedAfterShipping && (
                        <p className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-sm px-3 py-2" role="status">
                          Shipping options must be recalculated for your updated delivery address.
                        </p>
                      )}
                      {shippingProvider === 'combined' ? (
                        <div>
                          <div className="flex items-center gap-2 mb-1.5">
                            <span className="font-semibold text-sm text-gray-900">DHL Express & Live Couriers</span>
                            <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-emerald-100 text-emerald-800 border border-emerald-200">
                              Live Rates
                            </span>
                          </div>
                          <p className="text-sm text-gray-600">
                            We will calculate live rates from DHL Express and Nigerian couriers (GIG Logistics, Topship, etc.) so you can select the best delivery choice.
                          </p>
                        </div>
                      ) : shippingProvider === 'dhl' ? (
                        <div>
                          <div className="flex items-center gap-2 mb-1.5">
                            <span className="font-semibold text-sm text-gray-900">DHL Express</span>
                            <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-amber-100 text-amber-800 border border-amber-200">
                              Live Rates
                            </span>
                          </div>
                          <p className="text-sm text-gray-600">
                            We will calculate live rates and estimated delivery dates directly from DHL Express for this address.
                          </p>
                        </div>
                      ) : shippingProvider === 'shipbubble' ? (
                        <div>
                          <div className="flex items-center gap-2 mb-1.5">
                            <span className="font-semibold text-sm text-gray-900">ShipBubble Couriers</span>
                            <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold bg-emerald-100 text-emerald-800 border border-emerald-200">
                              Live Rates
                            </span>
                          </div>
                          <p className="text-sm text-gray-600">
                            We will calculate live rates from Nigerian couriers (GIG Logistics, Topship, DHL, etc.) for this address.
                          </p>
                        </div>
                      ) : (
                        <p className="text-sm text-gray-700">We will prepare your order securely, then show the delivery options available for this address before payment.</p>
                      )}
                      {!enforcedOrder ? (
                        <button
                          type="button"
                          onClick={() => void handlePurchase()}
                          disabled={isCreatingOrder || showNewAddressForm || !hasEmail || !isEmailConfirmed || Boolean(priceChangeNotice) || hasStockIssues || isValidatingStock}
                          className="w-full py-3 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50"
                        >
                          {shippingProvider === 'combined'
                            ? (isCreatingOrder ? 'Calculating live delivery rates…' : 'Calculate live delivery rates')
                            : shippingProvider === 'shipbubble'
                            ? (isCreatingOrder ? 'Calculating live courier rates…' : 'Calculate live courier rates')
                            : (isCreatingOrder ? 'Preparing delivery options…' : 'Continue to delivery options')}
                        </button>
                      ) : !checkoutEstimate ? (
                        isCreatingOrder ? (
                          <div className="flex items-center gap-2 text-sm text-gray-700" role="status">
                            <span className="h-4 w-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
                            Loading delivery options…
                          </div>
                        ) : (
                          <div className="space-y-2">
                            <p role="status" className="text-sm text-amber-700">Your order was saved, but delivery options are not ready. Retry without creating another order.</p>
                            <button
                              type="button"
                              onClick={() => void recoverCheckoutEstimate()}
                              disabled={isCreatingOrder}
                              className="w-full py-2 border border-primary text-primary text-sm font-semibold disabled:opacity-50"
                            >
                              {isCreatingOrder ? 'Retrying delivery options…' : 'Retry delivery options'}
                            </button>
                            <button
                              type="button"
                              onClick={() => void restartCheckout()}
                              disabled={isCreatingOrder}
                              className="text-sm underline disabled:opacity-50"
                            >
                              Start again with another address
                            </button>
                          </div>
                        )
                      ) : null}
                    </div>
                  ) : (
                    <p className="text-sm text-gray-600">Choose a delivery option below before payment.</p>
                  ) : step === 'shipping' || step === 'payment' ? (
                    <div className="space-y-3">
                      {addressChangedAfterShipping && step === 'shipping' && (
                        <p className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-sm px-3 py-2" role="status">
                          Shipping options have been recalculated for your updated delivery address. Please select a shipping option to continue.
                        </p>
                      )}
                      {shippingRates.map((rate) => (
                        <button
                          key={rate.id}
                          type="button"
                          onClick={() => {
                            setSelectedShippingRateId(rate.id);
                            if (step === 'payment') {
                              setOrderReview(null);
                              setStep('shipping');
                            }
                          }}
                          className={`w-full text-left border border-gray-200 px-4 py-3 flex items-center gap-4 ${
                            selectedShippingRateId === rate.id ? 'bg-gray-50 border-primary' : ''
                          }`}
                        >
                          <div className="w-12 h-12 border border-gray-300 rounded flex items-center justify-center text-gray-500 text-sm">
                            📦
                          </div>
                          <div className="flex-1">
                            <div className="flex items-center gap-2">
                              <p className="text-sm font-semibold text-gray-800">{rate.name}</p>
                              {(rate.name?.toLowerCase().includes('dhl') || rate.description?.toLowerCase().includes('dhl')) && (
                                <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-100 text-amber-800 border border-amber-200">
                                  Coming Soon
                                </span>
                              )}
                            </div>
                            <p className="text-xs text-gray-500">
                              {rate.description} ({rate.min_delivery_days} - {rate.max_delivery_days} business days)
                            </p>
                          </div>
                          <p className="text-sm font-semibold text-gray-800">{formatPrice(rate.base_rate, 'NGN')}</p>
                        </button>
                      ))}
                      <button
                        type="button"
                        onClick={handleShippingSave}
                        disabled={!hasSelectedShipping || isReviewingOrder || step !== 'shipping' || showNewAddressForm || hasStockIssues || isValidatingStock}
                        aria-busy={isReviewingOrder}
                        className="px-6 py-2 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50 flex items-center justify-center gap-2"
                      >
                        {isReviewingOrder ? (
                          <>
                            <span className="h-4 w-4 animate-spin rounded-full border-2 border-white border-t-transparent" />
                            Reviewing...
                          </>
                        ) : (
                          'Continue'
                        )}
                      </button>
                    </div>
                  ) : (
                    <p className="text-gray-300 text-sm">Shipping Method</p>
                  )}
                </div>

                {priceChangeNotice && (
                  <div className="space-y-3 rounded-sm border border-amber-300 bg-amber-50 p-4" role="alert">
                    <p className="text-sm font-semibold text-amber-900">
                      {priceChangeNotice.message}
                    </p>
                    <ul className="space-y-1.5 text-sm text-gray-800">
                      {priceChangeNotice.quote.items.map((item) => (
                        <li
                          key={`${item.product_id}-${item.variant_id || 'base'}`}
                          className="flex items-center justify-between gap-2"
                        >
                          <span>
                            {item.product_title} × {item.quantity}
                          </span>
                          <span className="font-medium">
                            {item.previous_unit_price !== null &&
                              item.previous_unit_price !== undefined && (
                                <span className="mr-2 line-through text-gray-500">
                                  {formatPrice(
                                    Number(item.previous_unit_price),
                                    priceChangeNotice.quote.currency
                                  )}
                                </span>
                              )}
                            <span>
                              {formatPrice(
                                Number(item.unit_price),
                                priceChangeNotice.quote.currency
                              )}
                            </span>
                          </span>
                        </li>
                      ))}
                    </ul>
                    <div className="flex items-center justify-between border-t border-amber-200 pt-2 text-sm font-semibold text-gray-900">
                      <span>Updated subtotal</span>
                      <span>
                        {formatPrice(
                          Number(priceChangeNotice.quote.subtotal),
                          priceChangeNotice.quote.currency
                        )}
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={handleConfirmUpdatedPrice}
                      className="w-full py-2.5 rounded-sm bg-primary text-white text-sm font-semibold"
                    >
                      Confirm updated price
                    </button>
                  </div>
                )}

                {/* Payment Step */}
                <div className="space-y-4">
                  {renderStepTitle('Payment Method', step === 'payment')}
                  {step === 'payment' ? (
                    <div className="space-y-3">
                      {enforcedOrder && checkoutEstimate && (
                        <CheckoutEstimateSelector
                          estimate={checkoutEstimate}
                          selectOption={selectCheckoutOption}
                          refreshEstimate={refreshCheckoutEstimate}
                          isSubmitting={isCreatingOrder || showNewAddressForm}
                          disabled={hasStockIssues}
                          onReturnToBag={goBackToBag}
                          onStockConflict={() => {
                            void (async () => {
                              setStockConflictMessage(
                                'One or more items in your bag are out of stock or no longer available. Return to your bag to remove or update unavailable items.',
                              );
                              await validateCheckoutStock();
                              if (enforcedOrder) {
                                try {
                                  await checkoutService.cancelOrder(
                                    enforcedOrder.id,
                                    'Cancelled after stock conflict during delivery selection',
                                    checkoutCapability,
                                  );
                                } catch {
                                  // Best-effort cleanup of unpaid order; keep customer on clear stock error state
                                }
                                discardExpiredCheckout();
                                setStep(selectedAddressId ? 'shipping' : 'address');
                              }
                            })();
                          }}
                          onSelectionConfirmed={(selectedEstimate) => {
                            if (isCreatingOrder || showNewAddressForm) return;
                            const selectedOption = selectedEstimate.selected_option;
                            const validSelectedTruth = Boolean(
                              selectedOption
                              && (selectedEstimate.currency === 'NGN' || selectedEstimate.currency === 'USD')
                              && selectedOption.currency === selectedEstimate.currency
                              && typeof selectedOption.service_label === 'string'
                              && selectedOption.service_label.trim()
                              && isValidServerMoney(selectedOption.amount, true)
                              && isValidServerMoney(selectedEstimate.server_payable_total, false)
                            );
                            if (!validSelectedTruth) {
                              alert('Selected delivery pricing is invalid. Please refresh and select again.');
                              return;
                            }
                            flushSync(() => setCheckoutEstimate(selectedEstimate));
                            void initializeOrderPayment(enforcedOrder, checkoutCapability);
                          }}
                        />
                      )}
                      {enforcedOrder?.workflow_cohort === 'domestic_checkout_v1' && !checkoutEstimate && (
                        <div className="space-y-2">
                          <p role="status" className="text-sm text-amber-700">
                            Your order was saved, but delivery options are not ready. Retry without creating another order.
                          </p>
                          <button
                            type="button"
                            onClick={() => void recoverCheckoutEstimate()}
                            disabled={isCreatingOrder}
                            className="w-full py-2 border border-primary text-primary text-sm font-semibold disabled:opacity-50"
                          >
                            {isCreatingOrder ? 'Retrying delivery options…' : 'Retry delivery options'}
                          </button>
                          <button type="button" disabled={isCreatingOrder} className="text-sm underline"
                            onClick={() => void restartCheckout()}>
                            Start again with another address
                          </button>
                        </div>
                      )}
                      {legacyOrderNeedsConfirmation && enforcedOrder && (
                        <div className="space-y-3 rounded-sm border border-amber-200 bg-amber-50 p-4" role="alert">
                          <p className="text-sm text-amber-900">
                            Delivery configuration changed while your order was being prepared. Please confirm the server-priced total before payment.
                          </p>
                          <dl className="space-y-1 text-sm text-gray-700">
                            <div className="flex justify-between"><dt>Shipping</dt><dd>{formatPriceWithConversion(enforcedOrder.shipping_cost, enforcedOrder.currency || 'NGN', enforcedOrder.currency || 'NGN', exchangeRates)}</dd></div>
                            <div className="flex justify-between font-semibold"><dt>Total</dt><dd>{formatPriceWithConversion(enforcedOrder.total_amount, enforcedOrder.currency || 'NGN', enforcedOrder.currency || 'NGN', exchangeRates)}</dd></div>
                          </dl>
                          <button
                            type="button"
                            onClick={() => void confirmLegacyOrderTotal()}
                            disabled={isCreatingOrder}
                            className="w-full py-2 bg-primary text-white text-sm font-semibold disabled:opacity-50"
                          >
                            {isCreatingOrder ? 'Preparing payment…' : 'Confirm total and continue to payment'}
                          </button>
                        </div>
                      )}
                      {paymentRetryAvailable && enforcedOrder && (
                        <div className="space-y-2" role="status">
                          <p className="text-sm text-amber-700">
                            Payment was not completed, or we could not confirm your payment yet. Your order is saved and ready to retry.
                          </p>
                          <button
                            type="button"
                            onClick={() => void initializeOrderPayment(enforcedOrder, checkoutCapability)}
                            disabled={isCreatingOrder}
                            className="w-full py-2 border border-primary text-primary text-sm font-semibold disabled:opacity-50"
                          >
                            {isCreatingOrder ? 'Retrying payment…' : 'Retry payment'}
                          </button>
                        </div>
                      )}
                      {paymentOptions.length === 0 && !currentPaymentGateway && <p role="alert" className="text-sm text-amber-800">No payment method is available for {displayCurrency}. Choose NGN to pay with Paystack.</p>}
                      {ALL_PAYMENT_OPTIONS.filter(option => option.id !== 'stripe' || commerceFeatures.stripe_enabled).map((option) => {
                        const isSupported = option.supportedCurrencies.includes(displayCurrency);
                        return (
                          <label
                            key={option.id}
                            className={`flex items-center justify-between border px-4 py-3 ${
                              isSupported
                                ? `cursor-pointer border-gray-200 ${
                                    paymentMethod === option.id ? 'bg-gray-50 border-primary' : ''
                                  }`
                                : 'cursor-not-allowed border-gray-100 bg-gray-50 opacity-50'
                            }`}
                          >
                            <span className="flex items-center gap-3 text-sm">
                              <input
                                type="radio"
                                name="payment"
                                checked={paymentMethod === option.id}
                                onChange={() => isSupported && setPaymentMethod(option.id)}
                                disabled={!isSupported}
                                className="text-primary disabled:cursor-not-allowed disabled:opacity-50"
                              />
                              <span className={isSupported ? 'text-gray-800' : 'text-gray-400'}>
                                {option.name}
                                {!isSupported && (
                                  <span className="ml-2 text-xs text-gray-400">
                                    (Not available for {displayCurrency})
                                  </span>
                                )}
                              </span>
                            </span>
                            {option.icon && (
                              <img
                                src={option.icon}
                                alt={option.name}
                                className={`h-6 ${!isSupported ? 'grayscale' : ''}`}
                              />
                            )}
                          </label>
                        );
                      })}
                      <button
                        type="button"
                        onClick={handlePurchase}
                        disabled={!canPurchase || isCreatingOrder || legacyOrderNeedsConfirmation}
                        className="w-full py-3 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50"
                      >
                        {isCreatingOrder ? 'Processing...' : 'Purchase'}
                      </button>
                    </div>
                  ) : (
                    <p className="text-gray-300 text-sm">Payment Method</p>
                  )}
                </div>
              </div>
            </div>

            {/* Order Summary Sidebar */}
            <aside className="border border-gray-200 rounded-sm p-5 space-y-4 sticky top-6 h-fit">
              <div className="flex items-center justify-between text-sm font-semibold text-gray-800">
                <span>Order</span>
                <span className="text-xs text-gray-500">Currency: {displayCurrency}</span>
              </div>
              {cart.items.some(isFinalSaleItem) && (
                <p
                  className="rounded-sm border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900"
                  data-testid="checkout-final-sale-notice"
                >
                  Your bag includes clearance items. Clearance items are final sale – no returns.
                </p>
              )}
              {quotedLineItems.length > 0 && (
                <div className="space-y-2 border-b border-gray-100 pb-3 text-xs text-gray-700" data-testid="quoted-line-items">
                  {quotedLineItems.map((item) => (
                    <div
                      key={`${item.product_id}-${item.variant_id || 'base'}`}
                      className="flex items-start justify-between gap-2"
                    >
                      <span className="min-w-0 break-words">
                        {item.product_title} × {item.quantity}
                      </span>
                      <span className="shrink-0 whitespace-nowrap font-medium">
                        {formatPrice(
                          Number(item.unit_price),
                          (item.currency as Currency) || reviewSummaryCurrency
                        )}
                      </span>
                    </div>
                  ))}
                </div>
              )}
              <div className="text-sm text-gray-700 space-y-2">
                <div className="flex items-center justify-between">
                  <span>Subtotal</span>
                  <span>{formatPrice(
                    enforcedOrder?.subtotal
                      ?? committedLegacyOrder?.subtotal
                      ?? orderReview?.summary.subtotal
                      ?? (checkoutQuote ? Number(checkoutQuote.subtotal) : undefined)
                      ?? cartSubtotalInSelectedCurrency,
                    enforcedOrder?.currency
                      ?? committedLegacyOrder?.currency
                      ?? (orderReview || checkoutQuote ? reviewSummaryCurrency : currency),
                  )}</span>
                </div>
                <div className="flex items-start justify-between gap-3">
                  <span className="min-w-0 break-words">{checkoutEstimate?.selected_option?.service_label ?? 'Shipping cost'}</span>
                  <span className="shrink-0 whitespace-nowrap">{checkoutEstimate?.selected_option
                    ? formatServerMoney(checkoutEstimate.selected_option.amount, checkoutEstimate.selected_option.currency)
                    : committedLegacyOrder
                      ? formatPrice(committedLegacyOrder.shipping_cost, committedLegacyOrder.currency)
                      : secureShipping ? 'Select delivery option' : formatPrice(orderReview?.summary.shipping_cost ?? Number(shippingRateInSelectedCurrency), orderReview ? reviewSummaryCurrency : currency)}</span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Tax (VAT 7.5%)</span>
                  <span>{formatPrice(
                    committedLegacyOrder?.tax_amount ?? calculateCheckoutTax(),
                    committedLegacyOrder?.currency ?? (orderReview ? reviewSummaryCurrency : currency),
                  )}</span>
                </div>
                {(appliedPromo || (orderReview?.summary.discount_amount ?? 0) > 0) && (
                  <div className="flex items-center justify-between text-primary">
                    <span>Promo {appliedPromo && `(${appliedPromo.code})`}</span>
                    <span>-{formatPrice(
                      committedLegacyOrder?.discount_amount
                        ?? orderReview?.summary.discount_amount
                        ?? promoDiscountInSelectedCurrency,
                      committedLegacyOrder?.currency ?? (orderReview ? reviewSummaryCurrency : currency),
                    )}</span>
                  </div>
                )}
                <div className="flex items-center gap-2 pt-2">
                  <input
                    type="text"
                    value={promo}
                    disabled={isPromoLocked}
                    onChange={(e) => setPromo(e.target.value)}
                    placeholder="Promo code"
                    className="flex-1 border border-gray-300 rounded-sm px-3 py-2 text-sm focus:outline-none focus:border-primary disabled:bg-gray-100"
                  />
                  {appliedPromo ? (
                    <button
                      type="button"
                      onClick={handleRemovePromo}
                      disabled={isApplyingPromo || isPromoLocked}
                      className="px-4 py-2 rounded-sm border border-gray-300 text-gray-700 text-sm font-semibold hover:bg-gray-50 disabled:opacity-50"
                    >
                      {isApplyingPromo ? '...' : 'Remove'}
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={handleApplyPromo}
                      disabled={isApplyingPromo || isPromoLocked}
                      className="px-4 py-2 rounded-sm bg-primary text-white text-sm font-semibold disabled:opacity-50"
                    >
                      {isApplyingPromo ? '...' : 'Apply'}
                    </button>
                  )}
                </div>
                {promoError && (
                  <p className="text-xs text-red-500">{promoError}</p>
                )}
                {appliedPromo && !promoError && (
                  <p className="text-xs text-green-600">
                    Promo applied! {appliedPromo.discount_type === 'percentage'
                      ? `${appliedPromo.discount_value}% off`
                      : `${formatPrice(convertCurrencyWithRates(appliedPromo.discount_value, 'NGN', currency, exchangeRates))} off`}
                  </p>
                )}
              </div>
              <div className="flex items-center justify-between text-sm font-semibold text-gray-800 border-t border-gray-200 pt-3">
                <span>Total</span>
                <span>{checkoutEstimate?.selected_option
                  ? formatServerMoney(checkoutEstimate.server_payable_total, checkoutEstimate.currency)
                  : formatPrice(
                    committedLegacyOrder?.total_amount ?? calculateCheckoutTotal(),
                    committedLegacyOrder?.currency ?? (orderReview ? reviewSummaryCurrency : currency),
                  )}</span>
              </div>
              <button
                className={`w-full py-3 rounded-sm text-sm font-semibold ${
                  canPurchase ? 'bg-primary text-white hover:bg-primary-dark transition' : 'bg-gray-200 text-gray-500'
                }`}
                disabled={!canPurchase || isCreatingOrder}
                onClick={handlePurchase}
              >
                {isCreatingOrder ? 'Processing...' : 'Purchase'}
              </button>
            </aside>
          </div>
        </div>
      </section>

      {/* Stock Conflict / Unavailable Items Modal */}
      {hasStockIssues && !stockModalDismissed && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="stock-conflict-modal-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
          onClick={(event) => {
            if (event.target === event.currentTarget) {
              setStockModalDismissed(true);
            }
          }}
        >
          <div
            role="alert"
            className="w-full max-w-md rounded-sm border border-red-200 bg-white p-6 shadow-xl space-y-4"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex items-center gap-2.5 text-red-800">
                <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-red-100 text-red-700">
                  <AlertTriangle className="h-4 w-4" />
                </span>
                <h2 id="stock-conflict-modal-title" className="text-base font-semibold text-gray-900">
                  Item unavailable
                </h2>
              </div>
              <button
                type="button"
                aria-label="Close stock notice"
                onClick={() => setStockModalDismissed(true)}
                className="text-gray-400 hover:text-gray-600 transition"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <p className="text-sm font-medium text-red-900">
              {stockIssues.length > 0
                ? 'Some items in your bag are out of stock or no longer available.'
                : stockConflictMessage}
            </p>

            {stockIssues.length > 0 && (
              <ul className="list-disc rounded-sm border border-red-200 bg-red-50 py-2.5 pl-8 pr-4 text-sm text-red-900 space-y-1">
                {stockIssues.map((issue) => (
                  <li key={`${issue.product_id}-${issue.variant_id || 'base'}`}>
                    {issue.message || `${issue.product_title || 'Item'} is out of stock.`}
                  </li>
                ))}
              </ul>
            )}

            <div className="flex flex-wrap items-center justify-end gap-3 pt-2">
              <button
                type="button"
                onClick={goBackToBag}
                className="px-4 py-2 rounded-sm border border-red-300 bg-white text-red-900 text-xs font-semibold hover:bg-red-50 transition"
              >
                Return to Bag
              </button>
              {stockIssues.length > 0 && typeof removeItem === 'function' && (
                <button
                  type="button"
                  onClick={handleRemoveUnavailableItems}
                  className="px-4 py-2 rounded-sm bg-red-700 text-white text-xs font-semibold hover:bg-red-800 transition"
                >
                  Remove unavailable items
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Stripe Payment Modal */}
      {showStripePaymentModal && stripeClientSecret && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
          <div className="bg-white rounded-sm p-6 max-w-md w-full mx-4">
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-semibold">Complete Payment</h2>
              <button
                aria-label="Close payment"
                onClick={() => {
                  handleStripePaymentClose();
                }}
                className="text-gray-400 hover:text-gray-600"
              >
                ✕
              </button>
            </div>
            <Elements stripe={stripePromise} options={{ clientSecret: stripeClientSecret }}>
              <StripePaymentForm
                onSuccess={handleStripePaymentSuccess}
                onError={handleStripePaymentError}
                isProcessing={isCreatingOrder}
                setIsProcessing={setIsCreatingOrder}
              />
            </Elements>
          </div>
        </div>
      )}
    </Layout>
  );
}
