import type { SaleType } from '../../types';

interface SaleBadgeProps {
  saleType?: SaleType | string | null;
  className?: string;
}

/** "SALE" / "CLEARANCE" badge for products and lines with a live sale price (SOMA-34). */
export default function SaleBadge({ saleType, className = '' }: SaleBadgeProps) {
  const isClearance = saleType === 'clearance';
  return (
    <span
      data-testid="sale-badge"
      className={`inline-block px-1.5 sm:px-2 py-0.5 sm:py-1 text-white text-[9px] sm:text-[10px] font-serif uppercase tracking-[0.15em] rounded shadow-md ${
        isClearance ? 'bg-amber-700' : 'bg-red-700'
      } ${className}`}
    >
      {isClearance ? 'Clearance' : 'Sale'}
    </span>
  );
}

export const FINAL_SALE_NOTICE = 'Final sale – no returns';
