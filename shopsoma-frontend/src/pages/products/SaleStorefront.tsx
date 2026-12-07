import { useMemo } from 'react';
import ProductList from './ProductList';

/** Storefront Sale section (SOMA-34): products with a live sale or clearance price. */
export default function SaleStorefront() {
  const initialParams = useMemo(
    () => ({ on_sale: true, sort_by: 'created_at', sort_order: 'desc' } as const),
    []
  );

  return (
    <ProductList
      heroOverride={{
        title: 'Sale',
        body: 'Sale and clearance pieces from Shopsoma designers. Clearance items are final sale.',
        imageUrl: '/images/hero/shop-edits-2088.jpg',
        imagePositionClassName: 'object-center sm:object-top',
        ctaLabel: 'Shop the sale',
      }}
      initialParams={initialParams}
    />
  );
}
