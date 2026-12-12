/**
 * Admin Order Detail Page
 * Complete order management and details for admins
 */
import { useState, useEffect, useCallback } from 'react';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import { CheckCircle2, Clock3 } from 'lucide-react';
import AdminSidebar from '../../components/admin/AdminSidebar';
import DhlShipmentOperations from '../../components/admin/DhlShipmentOperations';
import ItemPickupPanel from '../../components/admin/ItemPickupPanel';
import { MadeToOrderTag, ReadyToWearTag } from '../../components/orders/MadeToOrderReadinessBadge';
import { formatReadyAt } from '../../utils/madeToOrderReadiness';
import { useToast } from '../../hooks/useToast';
import CurrencySwitcher from '../../components/common/CurrencySwitcher';
import { useCurrencyStore } from '../../store/currencyStore';
import {
  getOrderDetail,
  updateOrderStatus,
  updateShippingInfo,
  cancelOrder,
  processRefund,
  runShadowQuote,
  adminMarkItemReady,
  bookShipbubblePickup,
  markOrderPaid,
  getApiErrorMessage,
} from '../../services/adminOrderService';
import type {
  OrderDetail,
  FulfillmentStatus,
  ShadowQuoteResult,
  ManualPaymentMethod,
} from '../../services/adminOrderService';
import { getStatusBadgeConfig } from '../../utils/orderStatusMessages';
import { formatPriceWithConversion } from '../../utils/pricing';
import { normalizeProductImageUrl } from '../../utils/productImages';
import { orderService } from '../../services/orderService';
import { ROUTES } from '../../config/constants';

export default function AdminOrderDetail() {
  const { orderId } = useParams<{ orderId: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const backUrl = (location.state as any)?.from || '/admin/orders';
  const { toasts, hideToast, success, error, warning } = useToast();
  const { currentCurrency, setCurrency, exchangeRates, fetchExchangeRate } = useCurrencyStore();

  const [order, setOrder] = useState<OrderDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [updating, setUpdating] = useState(false);
  const [syncingShipbubble, setSyncingShipbubble] = useState(false);
  const [bookingShipbubble, setBookingShipbubble] = useState(false);

  // Edit states
  const [editingStatus, setEditingStatus] = useState(false);
  const [editingShipping, setEditingShipping] = useState(false);
  const [newStatus, setNewStatus] = useState<FulfillmentStatus | ''>('');
  const [statusNotes, setStatusNotes] = useState('');
  const [shippingData, setShippingData] = useState({
    delivery_provider: '',
    tracking_number: '',
    estimated_delivery_date: '',
  });

  // Cancel/Refund modals
  const [showCancelModal, setShowCancelModal] = useState(false);
  const [showRefundModal, setShowRefundModal] = useState(false);
  const [showMarkPaidModal, setShowMarkPaidModal] = useState(false);
  const [markingPaid, setMarkingPaid] = useState(false);
  const [manualPayment, setManualPayment] = useState<{
    method: ManualPaymentMethod;
    amount: string;
    reference: string;
    note: string;
  }>({ method: 'bank_transfer', amount: '', reference: '', note: '' });
  const [cancelReason, setCancelReason] = useState('');
  const [refundReason, setRefundReason] = useState('');
  const [refundType, setRefundType] = useState<'full' | 'partial'>('full');
  const [refundAmount, setRefundAmount] = useState('');

  // Pickup scheduling modal
  const [showPickupScheduleModal, setShowPickupScheduleModal] = useState(false);
  const [shadowQuoteResult, setShadowQuoteResult] = useState<ShadowQuoteResult | null>(null);
  const [runningShadowQuote, setRunningShadowQuote] = useState(false);
  const [selectedShadowPackageId, setSelectedShadowPackageId] = useState('');
  const [pickupWindowData, setPickupWindowData] = useState({
    pickup_window_start: '',
    pickup_window_end: '',
    courier_name: '',
    rider_id: '',
  });

  const formatDisplayPrice = (amount: number, sourceCurrency?: 'NGN' | 'USD') => {
    return formatPriceWithConversion(amount, sourceCurrency || order?.currency || 'NGN', currentCurrency, exchangeRates);
  };

  // Load order details
  const loadOrder = useCallback(async () => {
    if (!orderId) return;

    try {
      setLoading(true);
      const data = await getOrderDetail(orderId);
      setOrder(data);
      setNewStatus(data.fulfillment_status);
      setShippingData({
        delivery_provider: data.delivery_provider || '',
        tracking_number: data.tracking_number || '',
        estimated_delivery_date: data.estimated_delivery_date || '',
      });
      setSelectedShadowPackageId(
        data.ready_packages.length === 1 ? data.ready_packages[0].id : ''
      );
    } catch (err) {
      console.error('Failed to load order:', err);
      error('Failed to load order details');
    } finally {
      setLoading(false);
    }
  }, [orderId, error]);

  useEffect(() => {
    fetchExchangeRate();
  }, [fetchExchangeRate]);

  useEffect(() => {
    loadOrder();
  }, [loadOrder]);

  // Update order status
  const handleUpdateStatus = async () => {
    if (!order || !newStatus || newStatus === order.fulfillment_status) return;

    // If changing to PICKUP_SCHEDULED, show modal first
    if (newStatus === 'pickup_scheduled') {
      setShowPickupScheduleModal(true);
      setEditingStatus(false);
      return;
    }

    try {
      setUpdating(true);
      await updateOrderStatus(order.id, {
        fulfillment_status: newStatus as FulfillmentStatus,
        admin_notes: statusNotes || undefined,
      });
      success('Order status updated successfully');
      setEditingStatus(false);
      setStatusNotes('');
    } catch (err) {
      console.error('Failed to update status:', err);
      error(getApiErrorMessage(err, 'Failed to update order status'));
      return;
    } finally {
      setUpdating(false);
    }
    try {
      await loadOrder();
    } catch (err) {
      console.error('Failed to refresh order:', err);
      warning('Updated status, but failed to refresh order');
    }
  };

  // Update shipping info
  const handleUpdateShipping = async () => {
    if (!order) return;

    try {
      setUpdating(true);
      await updateShippingInfo(order.id, shippingData);
      success('Shipping information updated successfully');
      setEditingShipping(false);
    } catch (err) {
      console.error('Failed to update shipping:', err);
      error('Failed to update shipping information');
      return;
    } finally {
      setUpdating(false);
    }
    try {
      await loadOrder();
    } catch (err) {
      console.error('Failed to refresh order:', err);
      warning('Updated shipping, but failed to refresh order');
    }
  };

  // Schedule pickup with window
  const handleSchedulePickup = async () => {
    if (!order || !pickupWindowData.pickup_window_start || !pickupWindowData.pickup_window_end) {
      error('Please select both start and end times for pickup window');
      return;
    }

    const startDate = new Date(pickupWindowData.pickup_window_start);
    const endDate = new Date(pickupWindowData.pickup_window_end);
    if (Number.isNaN(startDate.getTime()) || Number.isNaN(endDate.getTime())) {
      error('Please select both start and end times for pickup window');
      return;
    }
    if (endDate <= startDate) {
      error('Pickup window end must be after the start');
      return;
    }

    try {
      setUpdating(true);

      // First update the order status to PICKUP_SCHEDULED with pickup window data
      await updateOrderStatus(order.id, {
        fulfillment_status: 'pickup_scheduled',
        admin_notes: `Pickup scheduled: ${startDate.toLocaleString()} - ${endDate.toLocaleTimeString()}${statusNotes ? ` | ${statusNotes}` : ''}`,
        pickup_window_start: startDate.toISOString(),
        pickup_window_end: endDate.toISOString(),
        courier_name: pickupWindowData.courier_name || undefined,
        rider_id: pickupWindowData.rider_id || undefined,
      });

      success('Pickup scheduled successfully');
      setShowPickupScheduleModal(false);
      setPickupWindowData({ pickup_window_start: '', pickup_window_end: '', courier_name: '', rider_id: '' });
      setStatusNotes('');
    } catch (err) {
      console.error('Failed to schedule pickup:', err);
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      error(typeof detail === 'string' && detail ? detail : 'Failed to schedule pickup');
      return;
    } finally {
      setUpdating(false);
    }
    try {
      await loadOrder();
    } catch (err) {
      console.error('Failed to refresh order:', err);
      warning('Pickup scheduled, but failed to refresh order');
    }
  };

  // Cancel order
  const handleCancelOrder = async () => {
    if (!order || !cancelReason.trim()) {
      error('Please provide a cancellation reason');
      return;
    }

    try {
      setUpdating(true);
      await cancelOrder(order.id, {
        cancellation_reason: cancelReason,
        refund: true,
      });
      success('Order cancelled successfully');
      setShowCancelModal(false);
      setCancelReason('');
    } catch (err) {
      console.error('Failed to cancel order:', err);
      error('Failed to cancel order');
      return;
    } finally {
      setUpdating(false);
    }
    try {
      await loadOrder();
    } catch (err) {
      console.error('Failed to refresh order:', err);
      warning('Cancelled order, but failed to refresh order');
    }
  };

  // Process refund
  const handleProcessRefund = async () => {
    if (!order || !refundReason.trim()) {
      error('Please provide a refund reason');
      return;
    }

    if (refundType === 'partial' && (!refundAmount || parseFloat(refundAmount) <= 0)) {
      error('Please enter a valid refund amount');
      return;
    }

    try {
      setUpdating(true);
      await processRefund(order.id, {
        reason: refundReason,
        refund_type: refundType,
        refund_amount: refundType === 'partial' ? parseFloat(refundAmount) : undefined,
      });
      success('Refund processed successfully');
      setShowRefundModal(false);
      setRefundReason('');
      setRefundAmount('');
      await loadOrder();
    } catch (err) {
      console.error('Failed to process refund:', err);
      error('Failed to process refund');
    } finally {
      setUpdating(false);
    }
  };

  const handleRunShadowQuote = async () => {
    if (!order) return;
    if (order.ready_packages.length > 1 && !selectedShadowPackageId) {
      warning('Select a ready package before running the DHL sandbox shadow quote');
      return;
    }

    try {
      setRunningShadowQuote(true);
      const result = await runShadowQuote(order.id, selectedShadowPackageId || undefined);
      setShadowQuoteResult(result);
      if (result.result_kind === 'failed') {
        error(`DHL sandbox shadow quote failed: ${result.note}`);
      } else {
        success(`DHL sandbox shadow quote recorded (${result.result_kind})`);
      }
    } catch (err) {
      console.error('Failed to run shadow quote:', err);
      error('Failed to run DHL sandbox shadow quote');
    } finally {
      setRunningShadowQuote(false);
    }
  };

  const isShipbubbleOrder = Boolean(
    order?.delivery_provider?.toLowerCase().startsWith('shipbubble') ||
    order?.tracking_number?.startsWith('SB-')
  );
  const isShipbubbleBooked = Boolean(order?.tracking_number?.startsWith('SB-'));

  const paymentStatus = (order?.payment_status || '').toLowerCase();
  const isUnpaid = paymentStatus === 'pending' || paymentStatus === 'failed';

  const openMarkPaidModal = () => {
    if (!order) return;
    setManualPayment({
      method: 'bank_transfer',
      amount: String(order.total_amount ?? ''),
      reference: '',
      note: '',
    });
    setShowMarkPaidModal(true);
  };

  const handleMarkPaid = async () => {
    if (!order) return;
    const amount = Number(manualPayment.amount);
    const reference = manualPayment.reference.trim();
    if (!reference) {
      error('Enter the transfer or receipt reference');
      return;
    }
    if (!Number.isFinite(amount) || amount <= 0) {
      error('Enter the amount received');
      return;
    }
    try {
      setMarkingPaid(true);
      const updated = await markOrderPaid(order.id, {
        method: manualPayment.method,
        amount,
        reference,
        note: manualPayment.note.trim() || undefined,
      });
      setOrder(updated);
      setShowMarkPaidModal(false);
      success('Payment recorded. The order is now visible to its vendors.');
    } catch (err) {
      console.error('Failed to record manual payment:', err);
      error(getApiErrorMessage(err, 'Failed to record the payment'));
    } finally {
      setMarkingPaid(false);
    }
  };

  const handleBookShipbubblePickup = async () => {
    if (!order) return;
    try {
      setBookingShipbubble(true);
      const updated = await bookShipbubblePickup(order.id);
      setOrder(updated);
      success('ShipBubble pickup dispatched! Waybill created and courier notified to pick up from Hub.');
    } catch (err: any) {
      console.error('Failed to book ShipBubble pickup:', err);
      const detail = err?.response?.data?.detail || 'Failed to dispatch ShipBubble pickup';
      error(detail);
    } finally {
      setBookingShipbubble(false);
    }
  };

  const handleSyncShipbubble = async () => {
    if (!order) return;
    try {
      setSyncingShipbubble(true);
      await orderService.syncOrderTracking(order.id);
      await loadOrder();
      success('Synced latest shipment status from ShipBubble');
    } catch (err) {
      console.error('Failed to sync from ShipBubble:', err);
      error('Failed to sync shipment status from ShipBubble');
    } finally {
      setSyncingShipbubble(false);
    }
  };


  if (loading) {
    return (
      <div className="flex flex-col md:flex-row min-h-screen bg-[var(--color-page-bg)] w-full overflow-x-hidden">
        <AdminSidebar activeSection="orders" />
        <main className="flex-1 min-w-0 p-4 sm:p-6 lg:p-8 space-y-6">
          <div className="animate-pulse">
            <div className="h-8 bg-gray-200 rounded w-1/4 mb-4"></div>
            <div className="h-64 bg-gray-200 rounded"></div>
          </div>
        </main>
      </div>
    );
  }

  if (!order) {
    return (
      <div className="flex flex-col md:flex-row min-h-screen bg-[var(--color-page-bg)] w-full overflow-x-hidden">
        <AdminSidebar activeSection="orders" />
        <main className="flex-1 min-w-0 p-4 sm:p-6 lg:p-8 space-y-6">
          <div className="text-center py-12">
            <h2 className="text-2xl font-bold text-gray-900">Order not found</h2>
            <button
              onClick={() => navigate(backUrl)}
              className="mt-4 text-[#105E53] hover:text-[#0d4a41]"
            >
              ← Back to orders
            </button>
          </div>
        </main>
      </div>
    );
  }

  return (
    <div className="flex flex-col md:flex-row min-h-screen bg-[var(--color-page-bg)] w-full overflow-x-hidden">
      <AdminSidebar activeSection="orders" />

      <main className="flex-1 min-w-0 p-4 sm:p-6 lg:p-8 space-y-6">
        {/* Toast Notifications */}
        {toasts.map((toast) => (
          <div
            key={toast.id}
            className={`fixed top-4 right-4 z-50 px-6 py-3 rounded-lg shadow-lg ${
              toast.type === 'success' ? 'bg-green-500' : 'bg-red-500'
            } text-white`}
          >
            <div className="flex items-center gap-2">
              <span>{toast.message}</span>
              <button onClick={() => hideToast(toast.id)} className="text-white hover:text-gray-200">
                ×
              </button>
            </div>
          </div>
        ))}

        {/* Header */}
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 mb-6 sm:mb-8">
          <div className="min-w-0">
            <button
              onClick={() => navigate(backUrl)}
              className="text-gray-600 hover:text-gray-900 mb-2 flex items-center gap-1 text-sm"
            >
              ← Back to orders
            </button>
            <h1 className="text-2xl sm:text-3xl font-bold text-gray-900 truncate">Order #{order.order_number}</h1>
            <p className="mt-1 text-xs sm:text-sm text-gray-500">
              Placed {new Date(order.created_at).toLocaleString()}
            </p>
          </div>
          <div className="flex flex-wrap gap-2 sm:gap-3 items-center">
            <CurrencySwitcher value={currentCurrency} onChange={setCurrency} />
            {order.fulfillment_status !== 'cancelled' && (
              <>
                {order.ready_packages.length > 1 && (
                  <select
                    value={selectedShadowPackageId}
                    onChange={(e) => setSelectedShadowPackageId(e.target.value)}
                    disabled={runningShadowQuote || updating}
                    className="px-3 py-2 border border-gray-300 rounded-lg bg-white text-sm disabled:opacity-50"
                  >
                    <option value="">Select ready package</option>
                    {order.ready_packages.map((pkg) => (
                      <option key={pkg.id} value={pkg.id}>
                        {`Package ${pkg.id.slice(0, 8)} · ready ${new Date(pkg.ready_at).toLocaleString()}`}
                      </option>
                    ))}
                  </select>
                )}
                <button
                  onClick={() => setShowCancelModal(true)}
                  disabled={updating}
                  className="px-4 py-2 border border-red-300 text-red-700 rounded-lg hover:bg-red-50 disabled:opacity-50"
                >
                  Cancel Order
                </button>
                {(order.payment_status || '').toLowerCase() === 'paid' && (
                  <button
                    onClick={() => setShowRefundModal(true)}
                    disabled={updating}
                    className="px-4 py-2 border border-gray-300 text-gray-700 rounded-lg hover:bg-gray-50 disabled:opacity-50"
                  >
                    Process Refund
                  </button>
                )}
                <div className="inline-flex items-center gap-2">
                  <button
                    onClick={handleRunShadowQuote}
                    disabled={runningShadowQuote || updating || order.ready_packages.length === 0}
                    className="px-4 py-2 border border-[#105E53] text-[#105E53] rounded-lg hover:bg-[#f1f8f6] disabled:opacity-50"
                  >
                    {runningShadowQuote ? 'Running Shadow Quote...' : 'Run DHL Sandbox Shadow Quote'}
                  </button>
                  <span className="inline-flex items-center px-2 py-1 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-200">
                    Coming Soon
                  </span>
                </div>
              </>
            )}
          </div>
        </div>

        <div className="mb-6"><DhlShipmentOperations key={order.id} order={order} onOrderChange={setOrder} disabled={updating || runningShadowQuote} /></div>

        {/* Main Content */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          {/* Left Column - Order Details */}
          <div className="lg:col-span-2 space-y-6">
            {/* Order Summary */}
            <div className="bg-white rounded-lg shadow p-6">
              <h2 className="text-lg font-semibold text-gray-900 mb-4">Order Summary</h2>
              <div className="space-y-3">
                <div className="flex justify-between">
                  <span className="text-gray-600">Subtotal:</span>
                  <span className="font-medium">{formatDisplayPrice(order.subtotal, order.currency)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-600">Shipping:</span>
                  <span className="font-medium">{formatDisplayPrice(order.shipping_cost, order.currency)}</span>
                </div>
                {order.tax_amount > 0 && (
                  <div className="flex justify-between">
                    <span className="text-gray-600">Tax:</span>
                    <span className="font-medium">{formatDisplayPrice(order.tax_amount, order.currency)}</span>
                  </div>
                )}
                {order.discount_amount > 0 && (
                  <div className="flex justify-between text-green-600">
                    <span>Discount{order.promo_code ? ` (${order.promo_code})` : ''}:</span>
                    <span className="font-medium">-{formatDisplayPrice(order.discount_amount, order.currency)}</span>
                  </div>
                )}
                <div className="border-t pt-3 flex justify-between">
                  <span className="text-lg font-semibold">Total:</span>
                  <span className="text-lg font-bold text-[#105E53]">
                    {formatDisplayPrice(order.total_amount, order.currency)}
                  </span>
                </div>
              </div>
            </div>

            {/* Order Items */}
            <div className="bg-white rounded-lg shadow p-6">
              <h2 className="text-lg font-semibold text-gray-900 mb-4">Order Items</h2>
              <div className="space-y-4">
                {order.items.map((item) => (
                  <div key={item.id} className="flex flex-col sm:flex-row gap-4 pb-4 border-b last:border-b-0">
                    <div className="flex items-start gap-4 flex-1 min-w-0">
                      {/* Product Image */}
                      <div className="flex-shrink-0">
                        {item.product_image_url ? (
                          <img
                            src={normalizeProductImageUrl(item.product_image_url)}
                            alt={item.product_title}
                            className="w-20 h-20 object-cover rounded-lg border border-gray-200"
                            onError={(e) => {
                              // Fallback to placeholder on error
                              e.currentTarget.src = 'data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="80" height="80" viewBox="0 0 80 80"%3E%3Crect fill="%23f3f4f6" width="80" height="80"/%3E%3Ctext x="50%25" y="50%25" dominant-baseline="middle" text-anchor="middle" font-family="sans-serif" font-size="14" fill="%239ca3af"%3ENo Image%3C/text%3E%3C/svg%3E';
                            }}
                          />
                        ) : (
                          <div className="w-20 h-20 bg-gray-100 rounded-lg flex items-center justify-center">
                            <svg className="w-8 h-8 text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16l4.586-4.586a2 2 0 012.828 0L16 16m-2-2l1.586-1.586a2 2 0 012.828 0L20 14m-6-6h.01M6 20h12a2 2 0 002-2V6a2 2 0 00-2-2H6a2 2 0 00-2 2v12a2 2 0 002 2z" />
                            </svg>
                          </div>
                        )}
                      </div>

                      {/* Product Details */}
                      <div className="flex-1 min-w-0">
                        {(() => {
                          const isMto = Boolean(
                            item.made_to_order ||
                            item.order_type === 'made_to_order' ||
                            item.order_type === 'custom'
                          );
                          const isReady = Boolean(
                            item.ready_for_pickup_at ||
                            item.readiness_state === 'ready_for_pickup' ||
                            item.readiness_state === 'pickup_scheduled' ||
                            item.readiness_state === 'picked_up'
                          );
                          const showPickupPanel = Boolean(item.pickup && (isMto || isReady));
                          return (
                            <>
                              <div className="flex flex-wrap items-center gap-2">
                                <h3 className="font-medium text-gray-900 line-clamp-2">{item.product_title}</h3>
                                {isMto ? <MadeToOrderTag /> : <ReadyToWearTag />}
                                {!isMto && (
                                  isReady ? (
                                    <span
                                      className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-700"
                                      data-testid="rtw-admin-ready"
                                    >
                                      <CheckCircle2 className="h-3.5 w-3.5" />
                                      Available & Ready for pickup
                                    </span>
                                  ) : (
                                    <div className="inline-flex items-center gap-2">
                                      <span
                                        className="inline-flex items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs font-semibold text-amber-800"
                                        data-testid="rtw-admin-pending"
                                      >
                                        <Clock3 className="h-3.5 w-3.5" />
                                        Awaiting vendor confirmation
                                      </span>
                                      {item.pickup && (
                                        <button
                                          type="button"
                                          onClick={async () => {
                                            try {
                                              const updated = await adminMarkItemReady(order.id, item.id);
                                              setOrder(updated);
                                              success(`Marked ${item.product_title} as ready for pickup.`);
                                            } catch (err) {
                                              error('Failed to mark item ready for pickup');
                                            }
                                          }}
                                          className="px-2 py-0.5 text-xs font-medium rounded border border-[#105E53] text-[#105E53] bg-white hover:bg-[#f1f8f6]"
                                          data-testid={`rtw-admin-mark-ready-${item.id}`}
                                        >
                                          Mark Ready (Admin)
                                        </button>
                                      )}
                                    </div>
                                  )
                                )}
                              </div>
                              {!isMto && item.ready_for_pickup_at && (
                                <p className="text-xs text-gray-600 mt-1">Confirmed ready: {formatReadyAt(item.ready_for_pickup_at)}</p>
                              )}
                              {formatVariantDetails(item.variant_details) && (
                                <p className="text-sm text-gray-500">
                                  {formatVariantDetails(item.variant_details)}
                                </p>
                              )}
                              <p className="text-sm text-gray-600 mt-1">
                                Vendor: {item.vendor.business_name}
                              </p>
                              {showPickupPanel && (
                                <ItemPickupPanel
                                  orderId={order.id}
                                  item={item}
                                  onUpdated={setOrder}
                                  onSuccess={success}
                                  onError={error}
                                />
                              )}
                            </>
                          );
                        })()}
                      </div>
                    </div>

                    {/* Pricing */}
                    <div className="text-left sm:text-right shrink-0 pl-24 sm:pl-0">
                      <div className="font-medium">{formatDisplayPrice(item.unit_price, item.currency)}</div>
                      <div className="text-sm text-gray-500">Qty: {item.quantity}</div>
                      <div className="text-sm font-medium mt-1">{formatDisplayPrice(item.subtotal, item.currency)}</div>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {/* Shipping Information */}
            <div className="bg-white rounded-lg shadow p-6">
              <div className="flex items-center justify-between mb-4">
                <h2 className="text-lg font-semibold text-gray-900">Shipping Information</h2>
                {!editingShipping && (
                  <button
                    onClick={() => setEditingShipping(true)}
                    className="text-[#105E53] hover:text-[#0d4a41] text-sm"
                  >
                    Edit
                  </button>
                )}
              </div>

              {editingShipping ? (
                <div className="space-y-4">
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">
                      Delivery Provider
                    </label>
                    <input
                      type="text"
                      value={shippingData.delivery_provider}
                      onChange={(e) => setShippingData({ ...shippingData, delivery_provider: e.target.value })}
                      className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                      placeholder="e.g., DHL, FedEx"
                    />
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">
                      Tracking Number
                    </label>
                    <input
                      type="text"
                      value={shippingData.tracking_number}
                      onChange={(e) => setShippingData({ ...shippingData, tracking_number: e.target.value })}
                      className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                      placeholder="Enter tracking number"
                    />
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">
                      Estimated Delivery
                    </label>
                    <input
                      type="date"
                      value={shippingData.estimated_delivery_date}
                      onChange={(e) => setShippingData({ ...shippingData, estimated_delivery_date: e.target.value })}
                      className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    />
                  </div>
                  <div className="flex gap-3">
                    <button
                      onClick={handleUpdateShipping}
                      disabled={updating}
                      className="px-4 py-2 bg-[#105E53] text-white rounded-lg hover:bg-[#0d4a41] disabled:opacity-50"
                    >
                      {updating ? 'Saving...' : 'Save'}
                    </button>
                    <button
                      onClick={() => setEditingShipping(false)}
                      disabled={updating}
                      className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              ) : (
                <div className="space-y-2">
                  <div>
                    <span className="text-sm text-gray-600">Provider:</span>{' '}
                    <span className="font-medium">{order.delivery_provider || 'Not set'}</span>
                  </div>
                  <div>
                    <span className="text-sm text-gray-600">Tracking:</span>{' '}
                    <span className="font-medium">{order.tracking_number || 'Not set'}</span>
                  </div>
                  <div>
                    <span className="text-sm text-gray-600">Est. Delivery:</span>{' '}
                    <span className="font-medium">
                      {order.estimated_delivery_date
                        ? new Date(order.estimated_delivery_date).toLocaleDateString()
                        : 'Not set'}
                    </span>
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Right Column - Status & Customer Info */}
          <div className="space-y-6">
            {/* Order Status */}
            <div className="bg-white rounded-lg shadow p-6">
              <h2 className="text-lg font-semibold text-gray-900 mb-4">Order Status</h2>

              {editingStatus ? (
                <div className="space-y-4">
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">
                      Status
                    </label>
                    <select
                      value={newStatus}
                      onChange={(e) => setNewStatus(e.target.value as FulfillmentStatus)}
                      className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    >
                      <option value="order_received">Order Received</option>
                      <option value="preparing_for_pickup">Preparing for Pickup</option>
                      <option value="pickup_scheduled">Pickup Scheduled</option>
                      <option value="picked_up">Picked Up</option>
                      <option value="in_transit">In Transit</option>
                      <option value="out_for_delivery">Out for Delivery</option>
                      <option value="delivered">Delivered</option>
                      <option value="delivery_failed">Delivery Failed</option>
                      <option value="returned">Returned</option>
                      <option value="cancelled">Cancelled</option>
                    </select>
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">
                      Notes (optional)
                    </label>
                    <textarea
                      value={statusNotes}
                      onChange={(e) => setStatusNotes(e.target.value)}
                      rows={3}
                      className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                      placeholder="Add notes about this status change..."
                    />
                  </div>
                  <div className="flex gap-3">
                    <button
                      onClick={handleUpdateStatus}
                      disabled={updating || newStatus === order.fulfillment_status}
                      className="flex-1 px-4 py-2 bg-[#105E53] text-white rounded-lg hover:bg-[#0d4a41] disabled:opacity-50"
                    >
                      {updating ? 'Updating...' : 'Update'}
                    </button>
                    <button
                      onClick={() => {
                        setEditingStatus(false);
                        setNewStatus(order.fulfillment_status);
                        setStatusNotes('');
                      }}
                      disabled={updating}
                      className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              ) : (
                <div>
                  <div className="flex items-center justify-between mb-4">
                    {(() => {
                      if (paymentStatus === 'pending') {
                        return (
                          <span className="px-3 py-1 rounded-full text-sm font-medium bg-amber-100 text-amber-800 border border-amber-200">
                            Awaiting Payment
                          </span>
                        );
                      }
                      if (paymentStatus === 'failed') {
                        return (
                          <span className="px-3 py-1 rounded-full text-sm font-medium bg-red-100 text-red-800 border border-red-200">
                            Payment Failed
                          </span>
                        );
                      }
                      if (paymentStatus === 'refunded') {
                        return (
                          <span className="px-3 py-1 rounded-full text-sm font-medium bg-gray-100 text-gray-800 border border-gray-200">
                            Payment Refunded
                          </span>
                        );
                      }
                      const badgeConfig = getStatusBadgeConfig(order.fulfillment_status, 'admin');
                      return (
                        <span className={`px-3 py-1 rounded-full text-sm font-medium ${badgeConfig.bgColor} ${badgeConfig.textColor}`}>
                          {badgeConfig.label}
                        </span>
                      );
                    })()}
                    <div className="flex items-center gap-3">
                      {isUnpaid && (
                        <button
                          type="button"
                          onClick={openMarkPaidModal}
                          className="px-3 py-1 rounded-md bg-[#105E53] text-white text-sm hover:bg-[#0d4a41]"
                        >
                          Mark as paid
                        </button>
                      )}
                      <button
                        onClick={() => setEditingStatus(true)}
                        className="text-[#105E53] hover:text-[#0d4a41] text-sm"
                      >
                        {isShipbubbleOrder ? 'Manual Override' : 'Update'}
                      </button>
                    </div>
                  </div>
                  <div className="space-y-2 text-sm">
                    <div>
                      <span className="text-gray-600">Payment:</span>{' '}
                      <span className="font-medium capitalize">{paymentStatus || order.payment_status}</span>
                    </div>
                    {order.delivered_at && (
                      <div>
                        <span className="text-gray-600">Delivered:</span>{' '}
                        <span className="font-medium">{new Date(order.delivered_at).toLocaleDateString()}</span>
                      </div>
                    )}
                  </div>

                  {isShipbubbleOrder && !isShipbubbleBooked && (
                    <div className="mt-4 rounded-md border border-amber-200 bg-amber-50/60 p-3.5 space-y-2.5">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex h-2 w-2 rounded-full bg-amber-500" />
                        <span className="text-xs font-semibold uppercase tracking-wide text-amber-900">
                          Awaiting Hub Readiness — ShipBubble Pickup Not Dispatched
                        </span>
                      </div>
                      <p className="text-xs text-gray-700 leading-relaxed">
                        The customer selected <strong>{order.delivery_provider?.replace(/^shipbubble:/i, '') || 'ShipBubble'}</strong>. Once all items arrive at the <strong>Shopsoma Hub</strong> and pass QC, mark each item ready or click below to create the ShipBubble waybill and dispatch the rider to the Hub.
                      </p>
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        <button
                          type="button"
                          onClick={handleBookShipbubblePickup}
                          disabled={bookingShipbubble || paymentStatus !== 'paid'}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-sm bg-[#105E53] text-white text-xs font-medium hover:bg-[#0d4a41] disabled:opacity-50 transition-colors"
                        >
                          {bookingShipbubble ? 'Dispatching Pickup...' : 'Mark Ready & Request ShipBubble Pickup'}
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            navigate(
                              `${ROUTES.ORDER_MAP_TRACKING.replace(':orderId', order.id)}?from=admin`,
                              { state: { from: location.pathname, fromLabel: 'Back to Admin Order' } }
                            )
                          }
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-sm border border-gray-200 bg-white text-gray-700 text-xs font-medium hover:bg-gray-50 transition-colors"
                        >
                          View Live Map →
                        </button>
                      </div>
                    </div>
                  )}

                  {isShipbubbleOrder && isShipbubbleBooked && (
                    <div className="mt-4 rounded-md border border-[#105E53]/20 bg-[#f1f8f6] p-3.5 space-y-2.5">
                      <div className="flex items-center gap-2">
                        <span className="inline-flex h-2 w-2 rounded-full bg-[#105E53]" />
                        <span className="text-xs font-semibold uppercase tracking-wide text-[#105E53]">
                          Dispatched — Managed Automatically by ShipBubble
                        </span>
                      </div>
                      <p className="text-xs text-gray-600 leading-relaxed">
                        ShipBubble waybill <strong>{order.tracking_number}</strong> has been generated and the courier has been notified to pick up from the <strong>Shopsoma Hub</strong>. Subsequent delivery milestones update automatically via webhooks.
                      </p>
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        <button
                          type="button"
                          onClick={handleSyncShipbubble}
                          disabled={syncingShipbubble}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-sm bg-[#105E53] text-white text-xs font-medium hover:bg-[#0d4a41] disabled:opacity-50 transition-colors"
                        >
                          {syncingShipbubble ? 'Syncing...' : 'Sync from ShipBubble'}
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            navigate(
                              `${ROUTES.ORDER_MAP_TRACKING.replace(':orderId', order.id)}?from=admin`,
                              { state: { from: location.pathname, fromLabel: 'Back to Admin Order' } }
                            )
                          }
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-sm border border-gray-200 bg-white text-gray-700 text-xs font-medium hover:bg-gray-50 transition-colors"
                        >
                          View Live Map →
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Customer Information */}
            <div className="bg-white rounded-lg shadow p-6">
              <div className="flex items-center justify-between mb-4">
                <h2 className="text-lg font-semibold text-gray-900">Delivery Details</h2>
                <button
                  onClick={() => setEditingShipping(true)}
                  className="text-[#105E53] hover:text-[#0d4a41] text-sm"
                >
                  Edit
                </button>
              </div>
              <div className="space-y-3 text-sm">
                {shadowQuoteResult && (() => {
                  const failed = shadowQuoteResult.result_kind === 'failed';
                  const containerClass = failed
                    ? 'rounded-lg border border-red-200 bg-red-50 p-3'
                    : 'rounded-lg border border-emerald-200 bg-emerald-50 p-3';
                  const labelClass = failed
                    ? 'text-xs font-semibold uppercase tracking-wide text-red-700'
                    : 'text-xs font-semibold uppercase tracking-wide text-emerald-700';
                  const bodyClass = failed ? 'text-sm text-red-900' : 'text-sm text-emerald-900';
                  const timeClass = failed ? 'text-xs text-red-700' : 'text-xs text-emerald-700';

                  return (
                    <div className={containerClass}>
                      <div className="flex items-center justify-between gap-3">
                        <div>
                          <div className={`${labelClass} flex items-center gap-2`}>
                            <span>DHL Sandbox Shadow Quote</span>
                            <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-100 text-amber-800 border border-amber-200">
                              Coming Soon
                            </span>
                          </div>
                          <div className={bodyClass}>
                            {shadowQuoteResult.result_kind} · {shadowQuoteResult.offers_count} offer(s)
                          </div>
                        </div>
                        <div className={timeClass}>
                          {new Date(shadowQuoteResult.quoted_at).toLocaleString()}
                        </div>
                      </div>
                      <div className={`mt-2 ${bodyClass}`}>{shadowQuoteResult.note}</div>
                    </div>
                  );
                })()}
                {order.shipping_address && (
                  <div>
                    <div className="text-gray-500">Recipient</div>
                    <div className="font-medium text-gray-900">
                      {order.shipping_address.full_name}
                    </div>
                    <div className="text-gray-600">
                      {order.shipping_address.phone}
                    </div>
                  </div>
                )}
                <div>
                  <div className="text-gray-500">Delivery Provider</div>
                  <div className="font-medium text-gray-900">
                    {order.delivery_provider || 'Not assigned'}
                  </div>
                </div>
                <div>
                  <div className="text-gray-500">Tracking Number</div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-gray-900">
                      {order.tracking_number || 'Not available'}
                    </span>
                    {order.tracking_number?.startsWith('SB-') && (
                      <a
                        href={`https://trackshipment.shipbubble.com/shipment/${order.tracking_number}`}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-xs font-medium text-[#105E53] hover:text-[#0d4a41] underline underline-offset-2"
                      >
                        ShipBubble Portal ↗
                      </a>
                    )}
                  </div>
                </div>
                <div>
                  <div className="text-gray-500">Estimated Delivery</div>
                  <div className="font-medium text-gray-900">
                    {order.estimated_delivery_date
                      ? new Date(order.estimated_delivery_date).toLocaleDateString()
                      : 'Not scheduled'}
                  </div>
                </div>
                {order.shipping_address && (
                  <div>
                    <div className="text-gray-500">Delivery Address</div>
                    <div className="font-medium text-gray-900">
                      {order.shipping_address.street_address}
                    </div>
                    <div className="text-gray-600">
                      {order.shipping_address.city}, {order.shipping_address.state} {order.shipping_address.postal_code}
                    </div>
                    <div className="text-gray-600">{order.shipping_address.country}</div>
                  </div>
                )}
              </div>
            </div>

            {/* Customer Information */}
            <div className="bg-white rounded-lg shadow p-6">
              <h2 className="text-lg font-semibold text-gray-900 mb-4">Customer</h2>
              <div className="space-y-2 text-sm">
                <div className="font-medium">
                  {order.customer.first_name} {order.customer.last_name}
                </div>
                <div className="text-gray-600">{order.customer.email}</div>
                {order.customer.phone && (
                  <div className="text-gray-600">{order.customer.phone}</div>
                )}
              </div>
            </div>

          </div>
        </div>


        {/* Pickup Scheduling Modal */}
        {showPickupScheduleModal && (
          <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
            <div className="bg-white rounded-lg p-6 max-w-md w-full">
              <h3 className="text-lg font-semibold text-gray-900 mb-4">Schedule Pickup</h3>

              {(() => {
                const unreadyCount = order?.items.filter(
                  (item) => item.made_to_order && item.readiness_state === 'being_prepared'
                ).length ?? 0;
                return unreadyCount > 0 ? (
                  <p className="mb-4 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                    {unreadyCount} made-to-order item{unreadyCount === 1 ? ' is' : 's are'} not ready yet and will not be
                    included in this pickup. Schedule {unreadyCount === 1 ? 'it' : 'them'} individually from Order Items once
                    the vendor marks {unreadyCount === 1 ? 'it' : 'them'} ready.
                  </p>
                ) : null;
              })()}

              <div className="space-y-4">
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Pickup Window Start *
                  </label>
                  <input
                    type="datetime-local"
                    value={pickupWindowData.pickup_window_start}
                    onChange={(e) => setPickupWindowData({ ...pickupWindowData, pickup_window_start: e.target.value })}
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    required
                  />
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Pickup Window End *
                  </label>
                  <input
                    type="datetime-local"
                    value={pickupWindowData.pickup_window_end}
                    onChange={(e) => setPickupWindowData({ ...pickupWindowData, pickup_window_end: e.target.value })}
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    required
                  />
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Courier Name (Optional)
                  </label>
                  <input
                    type="text"
                    value={pickupWindowData.courier_name}
                    onChange={(e) => setPickupWindowData({ ...pickupWindowData, courier_name: e.target.value })}
                    placeholder="e.g., DHL Express"
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                  />
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Rider ID (Optional)
                  </label>
                  <input
                    type="text"
                    value={pickupWindowData.rider_id}
                    onChange={(e) => setPickupWindowData({ ...pickupWindowData, rider_id: e.target.value })}
                    placeholder="e.g., RD-12345"
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                  />
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Notes (Optional)
                  </label>
                  <textarea
                    value={statusNotes}
                    onChange={(e) => setStatusNotes(e.target.value)}
                    rows={3}
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    placeholder="Additional notes about the pickup..."
                  />
                </div>
              </div>

              <div className="flex gap-3 mt-6">
                <button
                  onClick={handleSchedulePickup}
                  disabled={updating}
                  className="flex-1 px-4 py-2 bg-[#105E53] text-white rounded-lg hover:bg-[#0d4a41] disabled:opacity-50"
                >
                  {updating ? 'Scheduling...' : 'Schedule Pickup'}
                </button>
                <button
                  onClick={() => {
                    setShowPickupScheduleModal(false);
                    setNewStatus(order?.fulfillment_status || '');
                    setPickupWindowData({ pickup_window_start: '', pickup_window_end: '', courier_name: '', rider_id: '' });
                  }}
                  disabled={updating}
                  className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                >
                  Cancel
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Cancel Order Modal */}
        {showCancelModal && (
          <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
            <div className="bg-white rounded-lg p-6 max-w-md w-full">
              <h3 className="text-lg font-semibold text-gray-900 mb-4">Cancel Order</h3>
              <p className="text-sm text-gray-600 mb-4">
                Please provide a reason for cancelling this order. A refund will be processed automatically.
              </p>
              <textarea
                value={cancelReason}
                onChange={(e) => setCancelReason(e.target.value)}
                rows={4}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg mb-4"
                placeholder="Enter cancellation reason..."
              />
              <div className="flex gap-3">
                <button
                  onClick={handleCancelOrder}
                  disabled={updating || !cancelReason.trim()}
                  className="flex-1 px-4 py-2 bg-red-600 text-white rounded-lg hover:bg-red-700 disabled:opacity-50"
                >
                  {updating ? 'Cancelling...' : 'Cancel Order'}
                </button>
                <button
                  onClick={() => setShowCancelModal(false)}
                  disabled={updating}
                  className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                >
                  Close
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Refund Modal */}
        {showMarkPaidModal && (
          <div
            className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50"
            role="dialog"
            aria-modal="true"
            aria-labelledby="mark-paid-title"
          >
            <div className="bg-white rounded-lg p-6 max-w-md w-full">
              <h3 id="mark-paid-title" className="text-lg font-semibold text-gray-900 mb-1">
                Record payment outside Paystack
              </h3>
              <p className="text-sm text-gray-600 mb-4">
                Only record money that has actually arrived. The order then goes to its vendors.
                Stock is not deducted automatically, so adjust it for these items.
              </p>

              <label htmlFor="manual-payment-method" className="block text-sm font-medium text-gray-700 mb-1">
                Method
              </label>
              <select
                id="manual-payment-method"
                value={manualPayment.method}
                onChange={(e) =>
                  setManualPayment((prev) => ({ ...prev, method: e.target.value as ManualPaymentMethod }))
                }
                className="w-full mb-3 px-3 py-2 border border-gray-300 rounded-lg"
              >
                <option value="bank_transfer">Bank transfer</option>
                <option value="card_outside_paystack">Card (outside Paystack)</option>
                <option value="cash">Cash</option>
                <option value="other">Other</option>
              </select>

              <label htmlFor="manual-payment-amount" className="block text-sm font-medium text-gray-700 mb-1">
                Amount received (order total {formatDisplayPrice(order.total_amount)})
              </label>
              <input
                id="manual-payment-amount"
                type="number"
                step="0.01"
                min="0"
                value={manualPayment.amount}
                onChange={(e) => setManualPayment((prev) => ({ ...prev, amount: e.target.value }))}
                className="w-full mb-3 px-3 py-2 border border-gray-300 rounded-lg"
              />

              <label htmlFor="manual-payment-reference" className="block text-sm font-medium text-gray-700 mb-1">
                Transfer or receipt reference
              </label>
              <input
                id="manual-payment-reference"
                type="text"
                maxLength={100}
                value={manualPayment.reference}
                onChange={(e) => setManualPayment((prev) => ({ ...prev, reference: e.target.value }))}
                className="w-full mb-3 px-3 py-2 border border-gray-300 rounded-lg"
              />

              <label htmlFor="manual-payment-note" className="block text-sm font-medium text-gray-700 mb-1">
                Note (optional)
              </label>
              <textarea
                id="manual-payment-note"
                maxLength={500}
                rows={2}
                value={manualPayment.note}
                onChange={(e) => setManualPayment((prev) => ({ ...prev, note: e.target.value }))}
                className="w-full mb-4 px-3 py-2 border border-gray-300 rounded-lg"
              />

              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={handleMarkPaid}
                  disabled={markingPaid}
                  className="flex-1 px-4 py-2 bg-[#105E53] text-white rounded-lg hover:bg-[#0d4a41] disabled:opacity-50"
                >
                  {markingPaid ? 'Recording...' : 'Record payment'}
                </button>
                <button
                  type="button"
                  onClick={() => setShowMarkPaidModal(false)}
                  disabled={markingPaid}
                  className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                >
                  Cancel
                </button>
              </div>
            </div>
          </div>
        )}

        {showRefundModal && (
          <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
            <div className="bg-white rounded-lg p-6 max-w-md w-full">
              <h3 className="text-lg font-semibold text-gray-900 mb-4">Process Refund</h3>

              <div className="mb-4">
                <label className="block text-sm font-medium text-gray-700 mb-2">Refund Type</label>
                <div className="flex gap-4">
                  <label className="flex items-center">
                    <input
                      type="radio"
                      value="full"
                      checked={refundType === 'full'}
                      onChange={(e) => setRefundType(e.target.value as 'full' | 'partial')}
                      className="mr-2"
                    />
                    Full ({formatDisplayPrice(order.total_amount)})
                  </label>
                  <label className="flex items-center">
                    <input
                      type="radio"
                      value="partial"
                      checked={refundType === 'partial'}
                      onChange={(e) => setRefundType(e.target.value as 'full' | 'partial')}
                      className="mr-2"
                    />
                    Partial
                  </label>
                </div>
              </div>

              {refundType === 'partial' && (
                <div className="mb-4">
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Refund Amount
                  </label>
                  <input
                    type="number"
                    value={refundAmount}
                    onChange={(e) => setRefundAmount(e.target.value)}
                    step="0.01"
                    max={order.total_amount}
                    className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                    placeholder="Enter amount"
                  />
                </div>
              )}

              <div className="mb-4">
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Reason
                </label>
                <textarea
                  value={refundReason}
                  onChange={(e) => setRefundReason(e.target.value)}
                  rows={3}
                  className="w-full px-3 py-2 border border-gray-300 rounded-lg"
                  placeholder="Enter refund reason..."
                />
              </div>

              <div className="flex gap-3">
                <button
                  onClick={handleProcessRefund}
                  disabled={updating || !refundReason.trim()}
                  className="flex-1 px-4 py-2 bg-[#105E53] text-white rounded-lg hover:bg-[#0d4a41] disabled:opacity-50"
                >
                  {updating ? 'Processing...' : 'Process Refund'}
                </button>
                <button
                  onClick={() => setShowRefundModal(false)}
                  disabled={updating}
                  className="px-4 py-2 border border-gray-300 rounded-lg hover:bg-gray-50"
                >
                  Close
                </button>
              </div>
            </div>
          </div>
        )}
      </main>
    </div>
  );
}
  const formatVariantDetails = (variantDetails?: Record<string, any>) => {
    if (!variantDetails) return null;
    const parts: string[] = [];
    if (variantDetails.size) parts.push(`Size: ${variantDetails.size}`);
    if (variantDetails.color) parts.push(`Color: ${variantDetails.color}`);
    if (parts.length === 0) return null;
    return parts.join(' • ');
  };
