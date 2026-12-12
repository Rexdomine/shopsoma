/**
 * Admin Order Management Service
 * API calls for super user order management
 */
import api from './api';

// ============================================================================
// TYPES
// ============================================================================

export type PaymentStatus = 'pending' | 'paid' | 'failed' | 'refunded';
export type PaymentStatusScope = PaymentStatus | 'all';
export type FulfillmentStatus =
  | 'order_received'
  | 'preparing_for_pickup'
  | 'pickup_scheduled'
  | 'picked_up'
  | 'in_transit'
  | 'out_for_delivery'
  | 'delivered'
  | 'delivery_failed'
  | 'returned'
  | 'cancelled';
export type PickupStatus =
  | 'scheduled'
  | 'in_transit'
  | 'delivered_to_qc'
  | 'qc_approved'
  | 'qc_rejected'
  | 'shipped_to_customer'
  | 'completed'
  | 'cancelled';
/** Derived per-item made-to-order lifecycle; null for ready-to-wear items. */
export type ReadinessState =
  | 'being_prepared'
  | 'ready_for_pickup'
  | 'pickup_scheduled'
  | 'picked_up'
  | 'cancelled';

export interface CustomerInfo {
  id: string;
  first_name?: string;
  last_name?: string;
  email: string;
  phone?: string;
}

export interface VendorInfo {
  id: string;
  business_name: string;
  contact_email?: string;
  contact_phone?: string;
}

export interface AddressInfo {
  id: string;
  full_name: string;
  phone: string;
  street_address: string;
  address_line1?: string | null;
  address_line2?: string | null;
  house_number?: string | null;
  city: string;
  state: string;
  country: string;
  postal_code: string;
}

export interface OrderItemDetail {
  id: string;
  product_id: string;
  product_title: string;
  product_image_url?: string;
  variant_details?: Record<string, any>;
  unit_price: number;
  currency: 'NGN' | 'USD';
  quantity: number;
  subtotal: number;
  commission_rate: number;
  commission_amount: number;
  vendor_payout: number;
  fulfillment_status: FulfillmentStatus;
  vendor: VendorInfo;
  /** True when the item is made to order (vendor must mark it ready first). */
  made_to_order?: boolean;
  ready_for_pickup_at?: string | null;
  readiness_state?: ReadinessState | null;
  /** The per-item vendor pickup this item is collected through. */
  pickup?: PickupInfo | null;
  /** Classification: 'made_to_order', 'rtw', or 'custom' */
  order_type?: 'made_to_order' | 'rtw' | 'custom' | string;
  /** Configured production duration string, e.g. '5-7 business days' */
  production_duration?: string | null;
  /** Configured production days as an integer */
  estimated_production_days?: number | null;
  /** Production start date (confirmed_at or created_at) */
  production_start_date?: string | null;
  /** Production target due date based on platform working-day calendar */
  production_due_date?: string | null;
  /** Automatically calculated working days remaining (negative if overdue) */
  working_days_left?: number | null;
  /** True if the current date is past the production due date */
  is_production_overdue?: boolean | null;
  /** True if vendor has completed production (ready_for_pickup_at is set) */
  is_production_completed?: boolean | null;
}

export interface PickupInfo {
  id: string;
  order_item_id?: string;
  vendor_id?: string;
  status: PickupStatus;
  scheduled_pickup_date?: string;
  actual_pickup_date?: string;
  pickup_window_start?: string;
  pickup_window_end?: string;
  logistics_partner?: string;
  courier_name?: string;
  rider_id?: string;
  tracking_number?: string;
  qc_center_arrival_date?: string;
  qc_approved_date?: string;
  qc_rejected_date?: string;
  qc_notes?: string;
  vendor_notes?: string;
  admin_notes?: string;
  ready_for_pickup_at?: string | null;
  estimated_production_days?: number | null;
}

export interface ReadyPackageInfo {
  id: string;
  current_version: number;
  hub_id: string;
  ready_at: string;
}

export interface OrderListItem {
  id: string;
  order_number: string;
  customer: CustomerInfo;
  total_amount: number;
  currency: 'NGN' | 'USD';
  payment_status: PaymentStatus;
  fulfillment_status: FulfillmentStatus;
  created_at: string;
  vendor_count: number;
  item_count: number;
}

export interface OrderDetail {
  id: string;
  order_number: string;
  customer: CustomerInfo;
  currency: 'NGN' | 'USD';
  shipping_address?: AddressInfo;
  billing_address?: AddressInfo;
  subtotal: number;
  shipping_cost: number;
  tax_amount: number;
  discount_amount: number;
  promo_code?: string | null;
  total_amount: number;
  payment_status: PaymentStatus;
  fulfillment_status: FulfillmentStatus;
  delivery_provider?: string;
  tracking_number?: string;
  estimated_delivery_date?: string;
  delivered_at?: string;
  customer_notes?: string;
  admin_notes?: string;
  created_at: string;
  updated_at: string;
  confirmed_at?: string;
  cancelled_at?: string;
  cancellation_reason?: string;
  items: OrderItemDetail[];
  pickups: PickupInfo[];
  ready_packages: ReadyPackageInfo[];
  dhl_operations?: DhlOperations;
}

export interface OrderStats {
  total_orders: number;
  total_revenue: number;
  pending_orders: number;
  processing_orders: number;
  shipped_orders: number;
  delivered_orders: number;
  cancelled_orders: number;
  pending_payment: number;
  failed_payment: number;
  average_order_value: number;
  orders_today: number;
  revenue_today: number;
}

export interface PaginatedOrders {
  orders: OrderListItem[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface OrderFilterParams {
  page?: number;
  page_size?: number;
  search?: string;
  payment_status?: PaymentStatusScope;
  fulfillment_status?: FulfillmentStatus;
  vendor_id?: string;
  date_from?: string;
  date_to?: string;
}

export interface OrderStatusUpdate {
  fulfillment_status: FulfillmentStatus;
  admin_notes?: string;
  pickup_window_start?: string;
  pickup_window_end?: string;
  courier_name?: string;
  rider_id?: string;
}

export interface ShippingInfoUpdate {
  delivery_provider?: string;
  tracking_number?: string;
  estimated_delivery_date?: string;
  admin_notes?: string;
}

export interface PickupStatusUpdate {
  pickup_status?: PickupStatus;
  scheduled_pickup_date?: string;
  actual_pickup_date?: string;
  pickup_window_start?: string;
  pickup_window_end?: string;
  logistics_partner?: string;
  courier_name?: string;
  rider_id?: string;
  tracking_number?: string;
  qc_notes?: string;
  admin_notes?: string;
}

export interface BulkStatusUpdate {
  order_ids: string[];
  fulfillment_status: FulfillmentStatus;
  admin_notes?: string;
}

export interface RefundRequest {
  reason: string;
  refund_amount?: number;
  refund_type: 'full' | 'partial';
  admin_notes?: string;
}

export interface CancelOrderRequest {
  cancellation_reason: string;
  refund?: boolean;
  admin_notes?: string;
}

export interface ShadowQuoteOffer {
  provider_product_code: string;
  service_label: string;
  currency: string;
  total_amount: number;
}

export interface ShadowQuoteResult {
  order_id: string;
  shadow_quote_id: string;
  result_kind: string;
  environment: string;
  adapter_version: string;
  provider: string;
  offers_count: number;
  offers_redacted: ShadowQuoteOffer[];
  gate_status: Record<string, boolean | string>;
  quoted_at: string;
  note: string;
}

// ============================================================================
// API FUNCTIONS
// ============================================================================

/**
 * Get order statistics
 */
export const getOrderStats = async (): Promise<OrderStats> => {
  const response = await api.get<OrderStats>('/admin/orders/stats');
  return response.data;
};

/**
 * List orders with filters and pagination
 */
export const listOrders = async (params?: OrderFilterParams): Promise<PaginatedOrders> => {
  const response = await api.get<PaginatedOrders>('/admin/orders', { params });
  return response.data;
};

/**
 * Get order detail
 */
export const getOrderDetail = async (orderId: string): Promise<OrderDetail> => {
  const response = await api.get<OrderDetail>(`/admin/orders/${orderId}`);
  return response.data;
};

/**
 * Update order status
 */
export const updateOrderStatus = async (
  orderId: string,
  data: OrderStatusUpdate
): Promise<OrderDetail> => {
  const response = await api.patch<OrderDetail>(
    `/admin/orders/${orderId}/status`,
    data,
    { timeout: 30000 }
  );
  return response.data;
};

export type ManualPaymentMethod =
  | 'bank_transfer'
  | 'card_outside_paystack'
  | 'cash'
  | 'other';

export interface ManualPaymentRecord {
  method: ManualPaymentMethod;
  amount: number;
  reference: string;
  note?: string;
}

/**
 * Record a payment taken outside Paystack and release the order to vendors.
 * The backend refuses (409/400) if the amount differs from the order total,
 * a Paystack checkout is still open, the reference was used before, or stock ran out.
 */
export const markOrderPaid = async (
  orderId: string,
  data: ManualPaymentRecord
): Promise<OrderDetail> => {
  const response = await api.post<OrderDetail>(
    `/admin/orders/${orderId}/mark-paid`,
    data,
    { timeout: 30000 }
  );
  return response.data;
};

/** Read a readable message from an API error (string or {message} detail). */
export const getApiErrorMessage = (err: unknown, fallback: string): string => {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object' && 'message' in detail) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === 'string' && message.trim()) return message;
  }
  return fallback;
};

/**
 * Update shipping information
 */
export const updateShippingInfo = async (
  orderId: string,
  data: ShippingInfoUpdate
): Promise<OrderDetail> => {
  const response = await api.patch<OrderDetail>(
    `/admin/orders/${orderId}/shipping`,
    data,
    { timeout: 30000 }
  );
  return response.data;
};

/**
 * Update pickup status
 */
export const updatePickupStatus = async (
  orderId: string,
  pickupId: string,
  data: PickupStatusUpdate
): Promise<OrderDetail> => {
  const response = await api.patch<OrderDetail>(
    `/admin/orders/${orderId}/pickup/${pickupId}`,
    data,
    { timeout: 30000 }
  );
  return response.data;
};

/**
 * Admin marks an order item ready for pickup on behalf of vendor
 */
export const adminMarkItemReady = async (
  orderId: string,
  itemId: string
): Promise<OrderDetail> => {
  const response = await api.post<OrderDetail>(
    `/admin/orders/${orderId}/items/${itemId}/ready-for-pickup`,
    {},
    { timeout: 30000 }
  );
  return response.data;
};

/**
 * Mark all items ready at the Hub and dispatch ShipBubble courier pickup
 */
export const bookShipbubblePickup = async (
  orderId: string
): Promise<OrderDetail> => {
  const response = await api.post<OrderDetail>(
    `/admin/orders/${orderId}/shipbubble/book-pickup`,
    {},
    { timeout: 45000 }
  );
  return response.data;
};

/**
 * Bulk update order statuses
 */
export const bulkUpdateStatus = async (data: BulkStatusUpdate): Promise<{ success: boolean; updated_count: number; message: string }> => {
  const response = await api.patch('/admin/orders/bulk/status', data, { timeout: 30000 });
  return response.data;
};

/**
 * Cancel order
 */
export const cancelOrder = async (
  orderId: string,
  data: CancelOrderRequest
): Promise<{ success: boolean; message: string; order_id: string; order_number: string }> => {
  const response = await api.post(`/admin/orders/${orderId}/cancel`, data, { timeout: 30000 });
  return response.data;
};

/**
 * Process refund
 */
export const processRefund = async (
  orderId: string,
  data: RefundRequest
): Promise<{ success: boolean; message: string; order_id: string; order_number: string; refund_amount: number }> => {
  const response = await api.post(`/admin/orders/${orderId}/refund`, data);
  return response.data;
};

/**
 * Run admin-only DHL sandbox shadow quote
 */
export const runShadowQuote = async (
  orderId: string,
  packageId?: string
): Promise<ShadowQuoteResult> => {
  const response = await api.post<ShadowQuoteResult>(
    `/admin/orders/${orderId}/shadow-quote`,
    undefined,
    {
      params: packageId ? { package_id: packageId } : undefined,
      timeout: 0,
    }
  );
  return response.data;
};

/**
 * Export orders to CSV
 */
export const exportOrdersCSV = async (params?: {
  payment_status?: PaymentStatusScope;
  fulfillment_status?: FulfillmentStatus;
  date_from?: string;
  date_to?: string;
}): Promise<Blob> => {
  const response = await api.get('/admin/orders/export/csv', {
    params,
    responseType: 'blob',
  });
  return response.data;
};

/**
 * Download CSV file
 */
export const downloadCSV = (blob: Blob, filename: string = 'orders.csv') => {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
};

/** Persisted shipment facts must come from the backend, never browser defaults. */
export interface DhlBookingRequest {
  intent_id: string;
  package_id: string;
  package_version: number;
  seal_id: string;
  idempotency_key: string;
}

export interface DhlBookingResult {
  booking_id: string;
  order_id: string;
  intent_id: string;
  result_kind: 'booked' | 'failure' | 'unknown' | 'pending';
  outbound_state: string;
  provider_reference: string | null;
  tracking_number: string | null;
  label_media_type: string | null;
  label_sha256: string | null;
  booked_at: string | null;
  note: string | null;
  replayed: boolean;
}

export interface DhlHandoffRequest {
  occurred_at: string;
  idempotency_key: string;
  counterparty: string;
  evidence_ref: string;
  evidence_sha256: string;
}

export interface DhlHandoffResult {
  booking_id: string;
  outbound_state: string;
  occurred_at: string;
  custody_event_id: string;
}

export interface DhlTrackingRefreshRequest {
  booking_id: string;
  idempotency_key: string;
}

export interface DhlTrackingRefreshResult {
  booking_id: string;
  tracking_number: string;
  outbound_state: string;
  customer_status: string;
  observations_recorded: number;
  refreshed_at: string;
}

export interface DhlPickupRequest {
  planned_pickup_at?: string | null;
  close_time?: string;
  location?: string;
  special_instruction?: string;
}

export interface DhlPickupResult {
  booking_id: string;
  order_id: string;
  tracking_number: string;
  pickup_confirmation_number: string;
  pickup_scheduled_for: string;
  pickup_requested_at: string;
  replayed: boolean;
}

/** No automatic operation retry: a lost booking response can hide a shipment. */
export const createDhlBooking = async (
  orderId: string,
  data: DhlBookingRequest
): Promise<DhlBookingResult> => {
  const response = await api.post<DhlBookingResult>(
    `/admin/orders/${orderId}/dhl/bookings`, data, { timeout: 30000 }
  );
  return response.data;
};

export const getDhlLabel = async (orderId: string, bookingId: string): Promise<Blob> => {
  const response = await api.get<Blob>(
    `/admin/orders/${orderId}/dhl/bookings/${bookingId}/label`,
    { responseType: 'blob', timeout: 30000 }
  );
  return response.data;
};

/** Private handoff evidence is sent only to the protected API, never logged here. */
export const recordDhlHandoff = async (
  orderId: string,
  bookingId: string,
  data: DhlHandoffRequest
): Promise<DhlHandoffResult> => {
  const response = await api.post<DhlHandoffResult>(
    `/admin/orders/${orderId}/dhl/bookings/${bookingId}/handoff`, data, { timeout: 30000 }
  );
  return response.data;
};

export const refreshDhlTracking = async (
  orderId: string,
  data: DhlTrackingRefreshRequest
): Promise<DhlTrackingRefreshResult> => {
  const response = await api.post<DhlTrackingRefreshResult>(
    `/admin/orders/${orderId}/dhl/tracking-refresh`, data, { timeout: 30000 }
  );
  return response.data;
};

export const requestDhlPickup = async (
  orderId: string,
  bookingId: string,
  data: DhlPickupRequest = {}
): Promise<DhlPickupResult> => {
  const response = await api.post<DhlPickupResult>(
    `/admin/orders/${orderId}/dhl/bookings/${bookingId}/pickup`,
    data,
    { timeout: 30000 }
  );
  return response.data;
};

export type DhlReconciliationState = 'not_required' | 'in_progress' | 'required' | 'expired_claim_requires_recovery' | 'resolved' | 'inconsistent';
export type DhlSelectionBlocker = 'order_cancelled' | 'package_not_ready' | 'custody_handed_off' | 'active_seal_missing' | 'active_intent_missing' | 'selected_dhl_quote_missing' | 'active_booking_exists' | 'reconciliation_required' | 'expired_claim_requires_recovery' | 'inconsistent_persisted_state' | 'parcel_not_measured';
/** Decimal values are serialized by the API as strings. */
export interface DhlParcelMeasurement {
  measurement_source: 'estimated' | 'hub_measured';
  box_preset_code: string | null;
  weight_kg: string;
  length_cm: string;
  width_cm: string;
  height_cm: string;
  volumetric_weight_kg: string;
  billable_weight_kg: string;
  estimated_contents_weight_kg: string | null;
}
export interface DhlOperationPackage {
  package_id: string;
  package_version: number;
  origin_hub_id: string;
  package_state: 'packing' | 'sealed' | 'ready';
  ready_at: string | null;
  seal_id: string | null;
  intent_id: string | null;
  active_booking_id: string | null;
  selection_eligible: boolean;
  selection_blockers: DhlSelectionBlocker[];
  parcel?: DhlParcelMeasurement | null;
}
export interface DhlOperationBooking {
  booking_id: string;
  intent_id: string;
  package_id: string;
  package_version: number;
  seal_id: string;
  origin_hub_id: string;
  created_at: string;
  classification: 'pending' | 'success' | 'failure' | 'unknown';
  outbound_state: string;
  tracking_number: string | null;
  label_available: boolean;
  handoff_recorded_at: string | null;
  last_tracking_refresh_at: string | null;
  reconciliation_state: DhlReconciliationState;
  reconciliation_resolution: 'confirm_success' | 'confirm_failure' | null;
  reconciliation_recorded_at: string | null;
  pickup_confirmation_number?: string | null;
  pickup_scheduled_for?: string | null;
  pickup_requested_at?: string | null;
}
export interface DhlOperations {
  read_at: string;
  packages: DhlOperationPackage[];
  bookings: DhlOperationBooking[];
}
