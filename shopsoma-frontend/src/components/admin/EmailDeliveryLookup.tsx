import { useState } from 'react';
import type { FormEvent } from 'react';
import { Loader2, Mail } from 'lucide-react';
import {
  lookupEmailDelivery,
  type EmailDeliveryLookup as EmailDeliveryLookupResult,
  type EmailDeliveryMessage,
  type EmailDeliveryStatus,
} from '../../services/settingsService';

const DAY_OPTIONS = [7, 14, 30] as const;
const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

type ApiError = { code?: string; response?: { status?: number; data?: { detail?: unknown } } };

function errorMessage(err: unknown): string {
  const apiError = err as ApiError | undefined;
  if (apiError?.code === 'ECONNABORTED' || apiError?.code === 'ETIMEDOUT') return 'The email provider took too long to answer. Please try again in a minute.';
  const response = apiError?.response;
  const detail = response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (response?.status === 422) return 'Please enter a valid email address.';
  return 'Could not check delivery right now. Please try again.';
}

function formatTime(value: string | null): string {
  if (!value) return 'Time not recorded';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return 'Time not recorded';
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function summaryText(lookup: EmailDeliveryLookupResult): string {
  const count = lookup.messages.length;
  if (count === 0) {
    return `No emails to ${lookup.email} in the last ${lookup.days} days. Check the spelling, or whether the customer used another address.`;
  }
  return `${count} ${count === 1 ? 'email' : 'emails'} to ${lookup.email} in the last ${lookup.days} days, newest first.`;
}

function sentLine(message: EmailDeliveryMessage): string {
  const sent = message.events.find((item) => item.event === 'requests');
  return sent ? `Sent ${formatTime(sent.occurred_at)}` : `First record ${formatTime(message.first_event_at)}`;
}

const STATUS_STYLES: Record<EmailDeliveryStatus, string> = {
  hard_bounced: 'bg-red-50 text-red-800 ring-red-200',
  blocked: 'bg-red-50 text-red-800 ring-red-200',
  invalid: 'bg-red-50 text-red-800 ring-red-200',
  bounced: 'bg-red-50 text-red-800 ring-red-200',
  error: 'bg-red-50 text-red-800 ring-red-200',
  spam: 'bg-amber-50 text-amber-800 ring-amber-200',
  soft_bounced: 'bg-amber-50 text-amber-800 ring-amber-200',
  deferred: 'bg-amber-50 text-amber-800 ring-amber-200',
  opened: 'bg-emerald-50 text-emerald-800 ring-emerald-200',
  delivered: 'bg-emerald-50 text-emerald-800 ring-emerald-200',
  sent: 'bg-slate-100 text-slate-700 ring-slate-200',
  unknown: 'bg-slate-100 text-slate-700 ring-slate-200',
};

export default function EmailDeliveryLookup() {
  const [email, setEmail] = useState('');
  const [days, setDays] = useState<number>(30);
  const [loading, setLoading] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [result, setResult] = useState<EmailDeliveryLookupResult | null>(null);
  const [announcement, setAnnouncement] = useState('');

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = email.trim();
    if (!EMAIL_PATTERN.test(trimmed)) {
      setErrorText('Please enter a valid email address.');
      setResult(null);
      return;
    }
    setLoading(true);
    setErrorText(null);
    setResult(null);
    setAnnouncement('Checking delivery records…');
    try {
      const lookup = await lookupEmailDelivery(trimmed, days);
      setResult(lookup);
      setAnnouncement(summaryText(lookup));
    } catch (err) {
      setErrorText(errorMessage(err));
      setAnnouncement(''); // the alert below announces the error itself
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:p-7">
      <p className="text-xs font-bold uppercase tracking-[0.16em] text-[#105E53]">Customer support</p>
      <h2 className="mt-1 text-2xl font-semibold text-slate-950">Email delivery</h2>
      <p className="mt-1 max-w-2xl text-sm text-slate-600">
        Check whether our emails to a customer were delivered, using the email provider&apos;s own records.
        Nothing is changed or re-sent.
      </p>

      <form onSubmit={handleSubmit} className="mt-6 flex flex-col gap-4 sm:flex-row sm:items-end" noValidate>
        <label htmlFor="email-delivery-address" className="block flex-1 text-sm font-semibold text-slate-800">
          Customer email
          <input
            id="email-delivery-address"
            type="email"
            inputMode="email"
            autoComplete="off"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="customer@example.com"
            className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5 text-slate-900"
          />
        </label>
        <label htmlFor="email-delivery-days" className="block text-sm font-semibold text-slate-800">
          Period
          <select
            id="email-delivery-days"
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
            className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5 text-slate-900 sm:w-40"
          >
            {DAY_OPTIONS.map((option) => (
              <option key={option} value={option}>Last {option} days</option>
            ))}
          </select>
        </label>
        <button
          type="submit"
          disabled={loading}
          className="inline-flex items-center justify-center gap-2 rounded-lg bg-[#105E53] px-4 py-2.5 text-sm font-semibold text-white disabled:cursor-not-allowed disabled:opacity-50"
        >
          {loading ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Mail className="h-4 w-4" aria-hidden="true" />}
          {loading ? 'Checking…' : 'Check delivery'}
        </button>
      </form>

      <p className="sr-only" role="status" aria-live="polite">{announcement}</p>

      {errorText && (
        <div role="alert" className="mt-5 rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800">
          {errorText}
        </div>
      )}

      {result && (
        <div className="mt-6 space-y-4">
          <p className="text-sm text-slate-600">
            {summaryText(result)}
            <span className="block text-xs text-slate-500">Checked {formatTime(result.checked_at)}</span>
          </p>
          {result.truncated && (
            <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
              The provider returned its maximum number of records, so only the most recent ones are shown and older emails may be missing.
            </p>
          )}
          <ul className="space-y-3">
            {result.messages.map((message, index) => (
              <li key={message.message_id ?? `message-${index}`} className="rounded-xl border border-slate-200 p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="break-words text-sm font-semibold text-slate-900">{message.subject || '(no subject recorded)'}</p>
                    <p className="mt-0.5 text-xs text-slate-500">{sentLine(message)}</p>
                  </div>
                  <span className={`shrink-0 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ${STATUS_STYLES[message.status] ?? STATUS_STYLES.unknown}`}>
                    {message.status_label}
                  </span>
                </div>
                <p className="mt-2 text-sm text-slate-700">{message.status_detail}</p>
                {message.reason && (
                  <p className="mt-1 break-words text-xs text-slate-600">Provider&apos;s reason: {message.reason}</p>
                )}
                <details className="mt-3 text-xs text-slate-600">
                  <summary className="cursor-pointer font-semibold text-slate-700">Timeline ({message.events.length})</summary>
                  <ol className="mt-2 space-y-1">
                    {message.events.map((item, eventIndex) => (
                      <li key={`${item.event}-${item.occurred_at ?? eventIndex}-${eventIndex}`}>
                        <span className="font-medium text-slate-800">{formatTime(item.occurred_at)}</span>: {item.label}
                        {item.reason ? ` (${item.reason})` : ''}
                      </li>
                    ))}
                  </ol>
                </details>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
