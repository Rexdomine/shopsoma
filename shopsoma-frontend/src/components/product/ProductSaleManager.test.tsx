import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ProductSaleManager from './ProductSaleManager';
import { productService } from '../../services/productService';
import { adminService } from '../../services/adminService';
import type { ProductSaleSettings } from '../../types';

vi.mock('../../services/productService', () => ({
  productService: {
    getSaleSettings: vi.fn(),
    updateSaleSettings: vi.fn(),
  },
}));

vi.mock('../../services/adminService', () => ({
  adminService: {
    getProductSaleSettings: vi.fn(),
    updateProductSaleSettings: vi.fn(),
  },
}));

const settings = (overrides: Partial<ProductSaleSettings> = {}): ProductSaleSettings => ({
  product_id: 'prod-1',
  currency: 'NGN',
  product_type: 'variable',
  base_price: '30000.00',
  compare_at_price: null,
  sale_enabled: true,
  sale_type: 'sale',
  sale_starts_at: null,
  sale_ends_at: null,
  sale_active: true,
  variations: [
    {
      id: 'var-black',
      title: 'Black',
      type: 'color',
      color_hex: '#000000',
      is_active: true,
      regular_price: '30000.00',
      colour_sale_price: null,
      sizes: [
        { size_stock_id: 'ss-m', size: 'M', stock: 4, sale_price: null, effective_price: '30000.00' },
        { size_stock_id: 'ss-l', size: 'L', stock: 2, sale_price: null, effective_price: '30000.00' },
      ],
    },
  ],
  recent_changes: [],
  ...overrides,
});

describe('ProductSaleManager (SOMA-34)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('saves a clearance price for one size only', async () => {
    vi.mocked(productService.getSaleSettings).mockResolvedValue(settings());
    vi.mocked(productService.updateSaleSettings).mockResolvedValue(settings({ sale_type: 'clearance' }));

    render(<ProductSaleManager productId="prod-1" mode="vendor" />);

    const mediumInput = await screen.findByLabelText('Sale price for Black M');
    fireEvent.change(mediumInput, { target: { value: '20000' } });
    fireEvent.change(screen.getByLabelText('Sale type'), { target: { value: 'clearance' } });
    expect(screen.getByText(/Clearance items are final sale/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /save sale settings/i }));

    await waitFor(() => expect(productService.updateSaleSettings).toHaveBeenCalledTimes(1));
    expect(productService.updateSaleSettings).toHaveBeenCalledWith('prod-1', {
      sale_enabled: true,
      sale_type: 'clearance',
      sale_starts_at: null,
      sale_ends_at: null,
      size_prices: [
        { size_stock_id: 'ss-m', sale_price: 20000 },
        { size_stock_id: 'ss-l', sale_price: null },
      ],
    });
    expect(await screen.findByRole('status')).toHaveTextContent(/live on the shop/i);
  });

  it('blocks a sale price at or above the regular price', async () => {
    vi.mocked(productService.getSaleSettings).mockResolvedValue(settings());

    render(<ProductSaleManager productId="prod-1" mode="vendor" />);

    fireEvent.change(await screen.findByLabelText('Sale price for Black L'), { target: { value: '30000' } });

    expect(screen.getByRole('alert')).toHaveTextContent(/must be less than/i);
    expect(screen.getByRole('button', { name: /save sale settings/i })).toBeDisabled();
  });

  it('shows the off status and server errors', async () => {
    vi.mocked(productService.getSaleSettings).mockResolvedValue(settings({ sale_enabled: false }));
    vi.mocked(productService.updateSaleSettings).mockRejectedValue({
      response: { data: { detail: 'Not authorized to update this product' } },
    });

    render(<ProductSaleManager productId="prod-1" mode="vendor" />);

    expect(await screen.findByTestId('sale-status')).toHaveTextContent('Off');
    fireEvent.click(screen.getByRole('button', { name: /save sale settings/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Not authorized to update this product');
  });

  it('uses admin endpoints and lists recent changes for admins', async () => {
    vi.mocked(adminService.getProductSaleSettings).mockResolvedValue(
      settings({
        recent_changes: [
          {
            id: 'chg-1',
            changed_at: '2026-12-03T15:00:00Z',
            actor_role: 'vendor',
            old_values: {},
            new_values: { sale_enabled: true, sale_type: 'clearance', size_sale_prices: { 'ss-m': '20000.00' } },
          },
        ],
      })
    );

    render(<ProductSaleManager productId="prod-1" mode="admin" />);

    const history = await screen.findByTestId('sale-history');
    expect(history).toHaveTextContent('Brand');
    expect(history).toHaveTextContent('Clearance');
    expect(history).toHaveTextContent('1 size price');
    expect(productService.getSaleSettings).not.toHaveBeenCalled();
  });

  it('puts one size of a single product on sale', async () => {
    vi.mocked(productService.getSaleSettings).mockResolvedValue(
      settings({
        product_type: 'single',
        variations: [],
        legacy_sizes: [
          { variant_id: 'v-s', size: 'S', color: null, stock: 3, regular_price: '45000.00', sale_price: null, effective_price: '45000.00' },
          { variant_id: 'v-m', size: 'M', color: null, stock: 1, regular_price: '45000.00', sale_price: null, effective_price: '45000.00' },
        ],
      })
    );
    vi.mocked(productService.updateSaleSettings).mockResolvedValue(settings());

    render(<ProductSaleManager productId="prod-1" mode="vendor" />);

    expect(await screen.findByTestId('legacy-sizes')).toBeInTheDocument();
    const small = screen.getByLabelText('Sale price for size S');
    fireEvent.change(small, { target: { value: '45000' } });
    expect(screen.getByRole('alert')).toHaveTextContent(/size S must be less than/i);

    fireEvent.change(small, { target: { value: '30000' } });
    fireEvent.click(screen.getByRole('button', { name: /save sale settings/i }));

    await waitFor(() => expect(productService.updateSaleSettings).toHaveBeenCalledTimes(1));
    expect(vi.mocked(productService.updateSaleSettings).mock.calls[0][1]).toMatchObject({
      size_prices: [],
      variant_prices: [
        { variant_id: 'v-s', sale_price: 30000 },
        { variant_id: 'v-m', sale_price: null },
      ],
    });
  });

  it('fills every size of a colour from the "All sizes" input', async () => {
    vi.mocked(productService.getSaleSettings).mockResolvedValue(settings());

    render(<ProductSaleManager productId="prod-1" mode="vendor" />);

    const allSizes = await screen.findByLabelText('Sale price for all Black sizes');
    fireEvent.change(allSizes, { target: { value: '25000' } });
    fireEvent.blur(allSizes);

    expect(screen.getByLabelText('Sale price for Black M')).toHaveValue(25000);
    expect(screen.getByLabelText('Sale price for Black L')).toHaveValue(25000);
  });
});
