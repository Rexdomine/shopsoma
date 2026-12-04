import api from './api';
import type { User, PaginatedResponse, Product, ProductVariant, ProductImage, Category, Variation, ProductSaleSettings, ProductSaleUpdatePayload } from '../types';
import type { CreateProductVariationPayload } from './productService';

export interface AdminProductUpdatePayload {
  title?: string;
  description?: string;
  category_id?: string | null;
  base_price?: number;
  compare_at_price?: number | null;
  total_stock?: number;
  status?: Product['status'];
  shop_edits?: string[];
}

export interface UserListItem extends User {
  created_at: string;
  last_login?: string;
  is_test_account: boolean;
}

export interface UserListFilters {
  page?: number;
  page_size?: number;
  search?: string;
  role?: 'customer' | 'vendor' | 'admin';
  is_active?: boolean;
}

export interface AdminStats {
  total_users: number;
  active_users: number;
  inactive_users: number;
  verified_emails: number;
  role_breakdown: {
    customer: number;
    vendor: number;
    admin: number;
  };
}

export interface VendorListItem {
  id: string;
  user_id: string;
  business_name: string;
  business_description?: string;
  business_address?: string;
  business_phone?: string;
  email: string;
  full_name: string;
  role: 'customer' | 'vendor' | 'admin';
  approved: boolean;
  approved_at?: string;
  kyc_status?: string;
  kyc_submitted_at?: string;
  commission_rate: number;
  is_active: boolean;
  is_test_account: boolean;
  is_onboarding: boolean;
  brand_info_completed: boolean;
  payout_info_completed: boolean;
  total_products: number;
  total_orders: number;
  total_revenue: number;
  created_at: string;
  store_active?: boolean;
  store_paused_at?: string;
  store_deleted_at?: string;
  is_featured_storefront?: boolean;
  featured_storefront_image_url?: string | null;
  activation_resend_eligible: boolean;
}

export interface VendorListFilters {
  page?: number;
  page_size?: number;
  search?: string;
  approved?: boolean;
  kyc_status?: string;
  is_active?: boolean;
}

export interface VendorApplication {
  id: string;
  first_name: string;
  last_name: string;
  email: string;
  phone_country_code: string;
  phone_number: string;
  business_name: string;
  business_location: string;
  is_business_registered: boolean;
  product_categories: string[];
  local_production_level: string;
  years_in_business: string;
  brand_story?: string;
  website_link?: string;
  social_media_handles?: any;
  status: string;
  admin_notes?: string;
  vendor_id?: string;
  vendor_user_id?: string;
  vendor_user_is_active?: boolean;
  vendor_is_onboarding?: boolean;
  vendor_brand_info_completed?: boolean;
  vendor_payout_info_completed?: boolean;
  activation_email_sent?: boolean;
  activation_resend_eligible?: boolean;
  created_at: string;
  reviewed_at?: string;
}

export interface VendorApplicationFilters {
  page?: number;
  page_size?: number;
  status?: string;
  search?: string;
}

export const adminService = {
  // List all users with pagination and filters
  async listUsers(filters?: UserListFilters): Promise<PaginatedResponse<UserListItem>> {
    const params = new URLSearchParams();

    if (filters?.page) params.append('page', filters.page.toString());
    if (filters?.page_size) params.append('page_size', filters.page_size.toString());
    if (filters?.search) params.append('search', filters.search);
    if (filters?.role) params.append('role', filters.role);
    if (filters?.is_active !== undefined) params.append('is_active', filters.is_active.toString());

    const response = await api.get(`/admin/users?${params.toString()}`);
    return response.data;
  },

  // Get detailed user information
  async getUser(userId: string): Promise<User> {
    const response = await api.get(`/admin/users/${userId}`);
    return response.data;
  },

  // Update user information
  async updateUser(userId: string, data: Partial<User>): Promise<User> {
    const response = await api.put(`/admin/users/${userId}`, data);
    return response.data;
  },

  // Toggle user active status (reversible)
  async toggleUserStatus(userId: string, isActive: boolean): Promise<void> {
    await api.put(`/admin/users/${userId}/status?is_active=${isActive}`);
  },

  async bulkUpdateUserStatus(userIds: string[], isActive: boolean): Promise<{
    requested_count: number;
    updated_count: number;
    results: Array<{ user_id: string; status: string; is_active: boolean }>;
  }> {
    const response = await api.put('/admin/users/status/bulk', { user_ids: userIds, is_active: isActive });
    return response.data;
  },

  // Reset user password (admin only)
  async resetUserPassword(userId: string, newPassword: string): Promise<void> {
    await api.post(`/admin/users/${userId}/reset-password`, {
      new_password: newPassword
    });
  },

  async markUserAsTestAccount(userId: string): Promise<{ tagged: boolean; is_test_account: boolean; user_id: string }> {
    const response = await api.post(`/admin/users/${userId}/test-account`);
    return response.data;
  },

  // Get admin dashboard statistics
  async getStats(): Promise<AdminStats> {
    const response = await api.get('/admin/stats');
    return response.data;
  },

  // ==================== VENDOR MANAGEMENT ====================

  // List all vendors with pagination and filters
  async listVendors(filters?: VendorListFilters): Promise<PaginatedResponse<VendorListItem>> {
    const params = new URLSearchParams();

    if (filters?.page) params.append('page', filters.page.toString());
    if (filters?.page_size) params.append('page_size', filters.page_size.toString());
    if (filters?.search) params.append('search', filters.search);
    if (filters?.approved !== undefined) params.append('approved', filters.approved.toString());
    if (filters?.kyc_status) params.append('kyc_status', filters.kyc_status);
    if (filters?.is_active !== undefined) params.append('is_active', filters.is_active.toString());

    const response = await api.get(`/admin/vendors?${params.toString()}`);
    return response.data;
  },

  // Get detailed vendor information
  async getVendor(vendorId: string): Promise<any> {
    const response = await api.get(`/admin/vendors/${vendorId}`);
    return response.data;
  },

  // Update vendor commission rate
  async updateVendorCommission(vendorId: string, commissionRate: number): Promise<void> {
    await api.put(`/admin/vendors/${vendorId}/commission?commission_rate=${commissionRate}`);
  },

  // Approve vendor account
  async approveVendor(vendorId: string): Promise<void> {
    await api.put(`/admin/vendors/${vendorId}/approve`);
  },

  // Approve vendor KYC
  async approveVendorKYC(vendorId: string): Promise<void> {
    await api.put(`/admin/vendors/${vendorId}/kyc/approve`);
  },

  // Reject vendor KYC
  async rejectVendorKYC(vendorId: string, reason: string): Promise<void> {
    await api.put(`/admin/vendors/${vendorId}/kyc/reject?reason=${encodeURIComponent(reason)}`);
  },

  // Restore deleted vendor store
  async restoreVendorStore(vendorId: string): Promise<any> {
    const response = await api.post(`/admin/vendors/${vendorId}/restore`);
    return response.data;
  },

  async updateVendorFeaturedStorefront(vendorId: string, isFeatured: boolean): Promise<{ is_featured_storefront: boolean }> {
    const response = await api.put(`/admin/vendors/${vendorId}/featured-storefront`, {
      is_featured_storefront: isFeatured,
    });
    return response.data;
  },

  async updateVendorBrandName(vendorId: string, businessName: string): Promise<{ business_name: string }> {
    const response = await api.put(`/admin/vendors/${vendorId}/brand-name`, {
      business_name: businessName,
    });
    return response.data;
  },

  async uploadVendorStorefrontImage(vendorId: string, file: File): Promise<{ featured_storefront_image_url: string }> {
    const formData = new FormData();
    formData.append('file', file);
    const response = await api.post(`/admin/vendors/${vendorId}/storefront-image`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 60000,
    });
    return response.data;
  },

  async removeVendorStorefrontImage(vendorId: string): Promise<{ featured_storefront_image_url: null }> {
    const response = await api.delete(`/admin/vendors/${vendorId}/storefront-image`);
    return response.data;
  },

  // ==================== VENDOR APPLICATIONS ====================

  // List vendor applications
  async listVendorApplications(filters?: VendorApplicationFilters): Promise<PaginatedResponse<VendorApplication>> {
    const params = new URLSearchParams();

    if (filters?.page) params.append('page', filters.page.toString());
    if (filters?.page_size) params.append('page_size', filters.page_size.toString());
    if (filters?.status) params.append('status', filters.status);
    if (filters?.search) params.append('search', filters.search);

    const response = await api.get(`/admin/vendor-applications?${params.toString()}`);
    return response.data;
  },

  // Get detailed vendor application
  async getVendorApplication(applicationId: string): Promise<VendorApplication> {
    const response = await api.get(`/admin/vendor-applications/${applicationId}`);
    return response.data;
  },

  // Update application notes
  async updateApplicationNotes(applicationId: string, notes: string): Promise<void> {
    await api.put(`/admin/vendor-applications/${applicationId}/notes?admin_notes=${encodeURIComponent(notes)}`);
  },

  async resendVendorActivation(
    applicationId: string
  ): Promise<{ message: string; email: string; account_already_setup?: boolean }> {
    const response = await api.post(`/admin/vendor-applications/${applicationId}/resend-activation`);
    return response.data;
  },

  async resendVendorActivationForVendor(vendorId: string): Promise<{ message: string; email: string }> {
    const response = await api.post(`/admin/vendors/${vendorId}/resend-activation`);
    return response.data;
  },

  // Approve vendor application (uses the existing endpoint from vendor_applications.py)
  async approveVendorApplication(applicationId: string, adminNotes?: string): Promise<VendorApplication> {
    const response = await api.post(`/vendor-applications/${applicationId}/approve`, {
      status: 'approved',
      admin_notes: adminNotes
    });
    return response.data;
  },

  // Reject vendor application
  async rejectVendorApplication(applicationId: string, adminNotes?: string): Promise<void> {
    await api.post(`/vendor-applications/${applicationId}/reject`, {
      status: 'rejected',
      admin_notes: adminNotes || '',
    });
  },

  // Delete vendor application (for testing/cleanup)
  async deleteVendorApplication(applicationId: string): Promise<void> {
    await api.delete(`/vendor-applications/${applicationId}`);
  },

  // ==================== PRODUCT MANAGEMENT ====================

  async getProduct(productId: string): Promise<Product> {
    const response = await api.get(`/admin/products/${productId}`);
    return response.data;
  },

  async updateProduct(productId: string, data: AdminProductUpdatePayload): Promise<{ message: string; product_id: string }> {
    const response = await api.put(`/admin/products/${productId}`, data);
    return response.data;
  },

  async createProductImage(productId: string, data: Omit<ProductImage, 'id' | 'product_id' | 'storage_keys'>): Promise<ProductImage> {
    const response = await api.post(`/admin/products/${productId}/images`, data);
    return response.data;
  },

  async uploadProductImage(productId: string, file: File): Promise<ProductImage> {
    const formData = new FormData();
    formData.append('file', file);
    const response = await api.post(`/admin/products/${productId}/images/upload`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },

  async updateProductImage(productId: string, imageId: string, data: Partial<ProductImage>): Promise<ProductImage> {
    const response = await api.patch(`/admin/products/${productId}/images/${imageId}`, data);
    return response.data;
  },

  async deleteProductImage(productId: string, imageId: string): Promise<void> {
    await api.delete(`/admin/products/${productId}/images/${imageId}`);
  },

  async getProductShopEdits(productId: string): Promise<string[]> {
    const response = await api.get(`/admin/products/${productId}/shop-edits`);
    return response.data.shop_edits;
  },

  async updateProductShopEdits(productId: string, shopEdits: string[]): Promise<void> {
    await api.put(`/admin/products/${productId}/shop-edits`, { shop_edits: shopEdits });
  },

  // Sale settings (SOMA-34): live immediately, includes recent sale changes.
  async getProductSaleSettings(productId: string): Promise<ProductSaleSettings> {
    const response = await api.get(`/admin/products/${productId}/sale`);
    return response.data;
  },

  async updateProductSaleSettings(
    productId: string,
    payload: ProductSaleUpdatePayload
  ): Promise<ProductSaleSettings> {
    const response = await api.put(`/admin/products/${productId}/sale`, payload);
    return response.data;
  },

  // List all products with pagination and filters
  async listProducts(filters?: {
    page?: number;
    page_size?: number;
    search?: string;
    status?: 'draft' | 'active' | 'inactive' | 'archived';
    moderation_status?: 'pending' | 'approved' | 'rejected';
    vendor_id?: string;
    category_id?: string;
    collection_id?: string;
    is_featured?: boolean;
  }): Promise<PaginatedResponse<any>> {
    const params = new URLSearchParams();

    if (filters?.page) params.append('page', filters.page.toString());
    if (filters?.page_size) params.append('page_size', filters.page_size.toString());
    if (filters?.search) params.append('search', filters.search);
    if (filters?.status) params.append('status', filters.status);
    if (filters?.moderation_status) params.append('moderation_status', filters.moderation_status);
    if (filters?.vendor_id) params.append('vendor_id', filters.vendor_id);
    if (filters?.category_id) params.append('category_id', filters.category_id);
    if (filters?.collection_id) params.append('collection_id', filters.collection_id);
    if (filters?.is_featured !== undefined) params.append('is_featured', filters.is_featured.toString());

    const response = await api.get(`/admin/products?${params.toString()}`);
    return response.data;
  },

  // Approve a product
  async approveProduct(productId: string, expectedUpdatedAt: string, notes?: string): Promise<any> {
    const response = await api.put(`/admin/products/${productId}/approve`, {
      notes: notes || null,
      expected_updated_at: expectedUpdatedAt
    });
    return response.data;
  },

  // Reject a product
  async rejectProduct(productId: string, reason: string, expectedUpdatedAt: string, notes?: string): Promise<any> {
    const response = await api.put(`/admin/products/${productId}/reject`, {
      reason,
      notes: notes || null,
      expected_updated_at: expectedUpdatedAt
    });
    return response.data;
  },

  // Delete a product (permanently remove from marketplace)
  async deleteProduct(productId: string): Promise<void> {
    await api.delete(`/admin/products/${productId}`);
  },

  // Update featured status
  async updateProductFeatured(productId: string, isFeatured: boolean): Promise<{ is_featured: boolean }> {
    const response = await api.put(`/admin/products/${productId}/feature`, {
      is_featured: isFeatured,
    });
    return response.data;
  },

  // ==================== PRODUCT VARIANTS / SIZE OPTIONS ====================

  async getProductVariants(productId: string): Promise<ProductVariant[]> {
    const response = await api.get(`/admin/products/${productId}/variants`);
    return response.data?.variants || [];
  },

  async createProductVariant(
    productId: string,
    data: {
      size?: string;
      color?: string;
      color_hex?: string;
      price?: number;
      stock?: number;
      sku?: string;
      is_available?: boolean;
    }
  ): Promise<any> {
    const response = await api.post(`/admin/products/${productId}/variants`, data);
    return response.data;
  },

  async updateProductVariant(
    productId: string,
    variantId: string,
    data: {
      size?: string;
      color?: string;
      color_hex?: string;
      price?: number;
      stock?: number;
      sku?: string;
      is_available?: boolean;
    }
  ): Promise<any> {
    const response = await api.put(`/admin/products/${productId}/variants/${variantId}`, data);
    return response.data;
  },

  async deleteProductVariant(productId: string, variantId: string): Promise<any> {
    const response = await api.delete(`/admin/products/${productId}/variants/${variantId}`);
    return response.data;
  },

  // ==================== CATEGORIES MANAGEMENT ====================

  async listCategories(): Promise<Category[]> {
    const response = await api.get('/admin/categories');
    return response.data?.categories || [];
  },

  async listCollections(): Promise<Array<{ id: string; name: string; title?: string; slug?: string; is_active?: boolean }>> {
    const response = await api.get('/admin/collections');
    return response.data?.collections || [];
  },

  async createCategory(data: {
    name: string;
    parent_id?: string | null;
    slug?: string;
    description?: string;
    display_order?: number;
    is_active?: boolean;
  }): Promise<Category> {
    const response = await api.post('/admin/categories', data);
    return response.data?.category;
  },

  async updateCategory(
    categoryId: string,
    data: {
      name?: string;
      parent_id?: string | null;
      slug?: string;
      description?: string;
      display_order?: number;
      is_active?: boolean;
    }
  ): Promise<Category> {
    const response = await api.put(`/admin/categories/${categoryId}`, data);
    return response.data?.category;
  },

  async deleteCategory(categoryId: string): Promise<void> {
    await api.delete(`/admin/categories/${categoryId}`);
  },

  // ==================== PRODUCT VARIATIONS ====================

  async getProductVariations(productId: string): Promise<Variation[]> {
    const response = await api.get(`/admin/products/${productId}/variations`);
    return response.data || [];
  },

  async createProductVariation(
    productId: string,
    data: CreateProductVariationPayload
  ): Promise<Variation> {
    const response = await api.post(`/admin/products/${productId}/variations`, data);
    return response.data;
  },

  async updateProductVariation(
    productId: string,
    variationId: string,
    data: Partial<CreateProductVariationPayload>
  ): Promise<Variation> {
    const response = await api.put(`/admin/products/${productId}/variations/${variationId}`, data);
    return response.data;
  },

  async deleteProductVariation(productId: string, variationId: string): Promise<void> {
    await api.delete(`/admin/products/${productId}/variations/${variationId}`);
  },
};

