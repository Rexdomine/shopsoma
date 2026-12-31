import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import VendorProductEdit from '../VendorProductEdit';
import { productService } from '../../../services/productService';

vi.mock('../../../services/productService', () => ({
  productService: {
    getVendorProduct: vi.fn(),
    deleteProductImage: vi.fn(),
    uploadImage: vi.fn(),
    addProductImage: vi.fn(),
    setPrimaryProductImage: vi.fn(),
    updateProduct: vi.fn(),
  },
}));

vi.mock('../../../components/vendor/VendorSidebar', () => ({
  default: () => <nav data-testid="vendor-sidebar">Sidebar</nav>,
}));

vi.mock('../../../components/product/ProductVariationsManager', () => ({
  default: () => null,
}));

vi.mock('../../../components/ui/ToastContainer', () => ({
  default: () => <div data-testid="toast-container" />,
}));

const mockProductBase = {
  id: 'prod-123',
  vendor_id: 'vendor-456',
  title: 'Handmade Silk Blouse',
  description: 'Pure silk blouse',
  base_price: 150,
  compare_price: 180,
  stock_quantity: 10,
  status: 'active' as const,
  is_active: true,
  tags: [],
  made_to_order: false,
  production_timeline: '',
  has_variants: false,
  variants: [],
  category_id: 'cat-1',
  category_name: 'Tops',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  images: [
    {
      id: 'img-1',
      product_id: 'prod-123',
      image_url: 'https://example.com/image1.jpg',
      thumbnail_url: 'https://example.com/thumb1.jpg',
      is_primary: true,
      display_order: 0,
      created_at: '2026-01-01T00:00:00Z',
    },
    {
      id: 'img-2',
      product_id: 'prod-123',
      image_url: 'https://example.com/image2.jpg',
      thumbnail_url: 'https://example.com/thumb2.jpg',
      is_primary: false,
      display_order: 1,
      created_at: '2026-01-01T00:00:00Z',
    },
  ],
};

function renderComponent(productId = 'prod-123') {
  return render(
    <MemoryRouter initialEntries={[`/vendor/products/${productId}/edit`]}>
      <Routes>
        <Route path="/vendor/products/:id/edit" element={<VendorProductEdit />} />
      </Routes>
    </MemoryRouter>
  );
}

describe('VendorProductEdit - Image Management before & after approval', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
  });

  it('allows image deletion and uploading when product is pending approval', async () => {
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase,
      moderation_status: 'pending',
    } as any);
    vi.mocked(productService.deleteProductImage).mockResolvedValue({ message: 'Deleted' } as any);
    vi.mocked(productService.uploadImage).mockResolvedValue({
      original: 'https://example.com/new.jpg',
      thumbnail: 'https://example.com/new-thumb.jpg',
      storage_keys: ['products/new.jpg'],
    } as any);
    vi.mocked(productService.addProductImage).mockResolvedValue({
      id: 'img-3',
      product_id: 'prod-123',
      image_url: 'https://example.com/new.jpg',
      thumbnail_url: 'https://example.com/new-thumb.jpg',
      is_primary: false,
      display_order: 2,
    } as any);

    renderComponent();

    // Wait for product details to load
    await waitFor(() => {
      expect(screen.getByDisplayValue('Handmade Silk Blouse')).toBeInTheDocument();
    });

    // Upload button should be available
    const uploadButton = screen.getByRole('button', { name: /upload images/i });
    expect(uploadButton).toBeInTheDocument();

    // Locked banner should NOT be present
    expect(screen.queryByText(/images are locked/i)).not.toBeInTheDocument();

    // Delete buttons should be present for each image
    const deleteButtons = screen.getAllByRole('button', { name: /delete image/i });
    expect(deleteButtons).toHaveLength(2);

    // Delete the second image
    fireEvent.click(deleteButtons[1]);
    await waitFor(() => {
      expect(productService.deleteProductImage).toHaveBeenCalledWith('prod-123', 'img-2');
    });

    // Upload a new image
    const file = new File(['dummy'], 'blouse.png', { type: 'image/png' });
    const hiddenFileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    expect(hiddenFileInput).toBeInTheDocument();

    fireEvent.change(hiddenFileInput, { target: { files: [file] } });

    await waitFor(() => {
      expect(productService.uploadImage).toHaveBeenCalledWith(file, 'products', true);
      expect(productService.addProductImage).toHaveBeenCalledWith('prod-123', expect.objectContaining({
        image_url: 'https://example.com/new.jpg',
        thumbnail_url: 'https://example.com/new-thumb.jpg',
      }));
    });
  });

  it('lets vendors delete approved images after confirming and shows the review notice', async () => {
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase, moderation_status: 'approved',
    } as any);
    vi.mocked(productService.deleteProductImage).mockResolvedValue(undefined);
    renderComponent();
    const buttons = await screen.findAllByRole('button', { name: /delete image/i });
    expect(screen.getByText(/until reviewed again/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /upload images/i })).toBeEnabled();
    vi.mocked(window.confirm).mockReturnValueOnce(false);
    fireEvent.click(buttons[0]);
    expect(productService.deleteProductImage).not.toHaveBeenCalled();
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(screen.getAllByRole('button', { name: /delete image/i })).toHaveLength(1));
    expect(productService.deleteProductImage).toHaveBeenCalledWith('prod-123', 'img-1');
    expect(screen.getByText('Primary')).toBeInTheDocument();
  });

  it.each(['success', 'upload failed', 'delete failed'])('replaces a single approved photo safely when %s', async outcome => {
    const original = mockProductBase.images[0];
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase, moderation_status: 'approved', images: [original],
    } as any);
    const replacement = { ...original, id: 'img-new', image_url: 'https://example.com/white.jpg', thumbnail_url: 'https://example.com/white-thumb.jpg' };
    vi.mocked(productService.uploadImage).mockResolvedValue({
      original: replacement.image_url, thumbnail: replacement.thumbnail_url, storage_keys: ['products/white.jpg'],
    } as any);
    vi.mocked(productService.addProductImage).mockResolvedValue(replacement);
    vi.mocked(productService.deleteProductImage).mockResolvedValue(undefined);
    if (outcome === 'upload failed') vi.mocked(productService.uploadImage).mockRejectedValueOnce(new Error('Upload failed'));
    if (outcome === 'delete failed') vi.mocked(productService.deleteProductImage).mockRejectedValueOnce(new Error('Delete failed'));
    renderComponent();
    const input = await screen.findByLabelText('Replace image 1');
    fireEvent.change(input, { target: { files: [new File(['photo'], 'white.jpg', { type: 'image/jpeg' })] } });
    await waitFor(() => expect(screen.getByRole('button', { name: /upload images/i })).toBeEnabled());
    if (outcome === 'upload failed') {
      expect(productService.deleteProductImage).not.toHaveBeenCalled();
      expect(screen.getByAltText('Product 1')).toHaveAttribute('src', original.thumbnail_url);
      return;
    }
    expect(productService.addProductImage).toHaveBeenCalledWith('prod-123', expect.objectContaining({
      is_primary: true, display_order: 0, storage_keys: ['products/white.jpg'],
    }));
    expect(productService.deleteProductImage).toHaveBeenCalledWith('prod-123', original.id);
    expect(screen.getByText('Primary')).toBeInTheDocument();
    const photos = screen.getAllByAltText(/^Product \d+$/);
    expect(photos).toHaveLength(outcome === 'success' ? 1 : 2);
    expect(photos.at(-1)).toHaveAttribute('src', replacement.thumbnail_url);
  });

  it('allows setting an image as primary when product is pending approval', async () => {
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase,
      moderation_status: 'pending',
    } as any);
    vi.mocked(productService.setPrimaryProductImage).mockResolvedValue({
      id: 'img-2',
      product_id: 'prod-123',
      image_url: 'https://example.com/image2.jpg',
      thumbnail_url: 'https://example.com/thumb2.jpg',
      is_primary: true,
      display_order: 0,
      created_at: '2026-01-01T00:00:00Z',
    } as any);

    renderComponent();

    await waitFor(() => {
      expect(screen.getByDisplayValue('Handmade Silk Blouse')).toBeInTheDocument();
    });

    // The non-primary image (img-2) should have a 'Set Primary' button
    const setPrimaryBtn = screen.getByRole('button', { name: /set as primary/i });
    expect(setPrimaryBtn).toBeInTheDocument();

    fireEvent.click(setPrimaryBtn);

    await waitFor(() => {
      expect(productService.setPrimaryProductImage).toHaveBeenCalledWith('prod-123', 'img-2');
    });
  });

  it('protects a linked variation photo without blocking edits to other photos', async () => {
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase, product_type: 'variable', moderation_status: 'approved',
      variations: [{ title: 'Green', images: [mockProductBase.images[0].image_url], size_stocks: [] }],
    } as any);
    renderComponent();
    expect(await screen.findByLabelText('Replace image 1')).toBeDisabled();
    expect(screen.getByLabelText('Replace image 2')).toBeEnabled();
    const buttons = screen.getAllByRole('button', { name: /delete image/i });
    expect(buttons[0]).toBeDisabled();
    expect(buttons[1]).toBeEnabled();
  });

  it('allows setting a primary photo on an approved product', async () => {
    vi.mocked(productService.getVendorProduct).mockResolvedValue({
      ...mockProductBase, moderation_status: 'approved',
    } as any);
    renderComponent();
    fireEvent.click(await screen.findByRole('button', { name: /set as primary/i }));
    await waitFor(() => expect(productService.setPrimaryProductImage).toHaveBeenCalledWith('prod-123', 'img-2'));
    expect(screen.getByAltText('Product 1')).toHaveAttribute('src', mockProductBase.images[1].thumbnail_url);
  });
});
