import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import EmailDeliveryLookup from '../EmailDeliveryLookup';

const mocks = vi.hoisted(() => ({
  lookupEmailDelivery: vi.fn(),
}));

vi.mock('../../../services/settingsService', () => ({
  lookupEmailDelivery: mocks.lookupEmailDelivery,
}));

const deliveredMessage = {
  message_id: '<receipt@relay>',
  subject: 'Payment Receipt · SHP-1',
  status: 'delivered',
  status_label: 'Delivered',
  status_detail: 'The recipient\'s mail server accepted the email.',
  reason: null,
  first_event_at: '2026-12-14T17:58:44Z',
  last_event_at: '2026-12-14T17:58:46Z',
  events: [
    { event: 'requests', label: 'Sent to the email provider', occurred_at: '2026-12-14T17:58:44Z', reason: null },
    { event: 'delivered', label: 'Delivered to the inbox provider', occurred_at: '2026-12-14T17:58:46Z', reason: null },
  ],
};

const bouncedMessage = {
  ...deliveredMessage,
  message_id: '<confirm@relay>',
  subject: 'Order Confirmation · SHP-1',
  status: 'hard_bounced',
  status_label: 'Bounced',
  status_detail: 'The recipient\'s mail server rejected the address.',
  reason: '550 mailbox unavailable',
};

function search(email: string, days?: string) {
  fireEvent.change(screen.getByLabelText('Customer email'), { target: { value: email } });
  if (days) fireEvent.change(screen.getByLabelText('Period'), { target: { value: days } });
  fireEvent.click(screen.getByRole('button', { name: /check delivery/i }));
}

describe('EmailDeliveryLookup', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows each email with its delivery status and reason', async () => {
    mocks.lookupEmailDelivery.mockResolvedValueOnce({
      email: 'shopper@example.com',
      days: 14,
      checked_at: '2026-12-16T07:00:00Z',
      messages: [bouncedMessage, deliveredMessage],
      total_events: 4,
      truncated: false,
    });

    render(<EmailDeliveryLookup />);
    expect(screen.getByRole('heading', { name: 'Email delivery' })).toBeInTheDocument();
    search('  shopper@example.com ', '14');

    expect(await screen.findByText('Order Confirmation · SHP-1')).toBeInTheDocument();
    expect(mocks.lookupEmailDelivery).toHaveBeenCalledWith('shopper@example.com', 14);
    expect(screen.getByText('Bounced')).toBeInTheDocument();
    expect(screen.getByText('Delivered')).toBeInTheDocument();
    expect(screen.getByText(/550 mailbox unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(/2 emails to shopper@example.com in the last 14 days/);
    expect(screen.getAllByText(/2 emails to shopper@example.com/)).toHaveLength(2);
    expect(screen.getAllByText(/Delivered to the inbox provider/).length).toBeGreaterThan(0);
  });

  it('says so when no emails were found', async () => {
    mocks.lookupEmailDelivery.mockResolvedValueOnce({
      email: 'nobody@example.com',
      days: 30,
      checked_at: '2026-12-16T07:00:00Z',
      messages: [],
      total_events: 0,
      truncated: false,
    });

    render(<EmailDeliveryLookup />);
    search('nobody@example.com');

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/No emails to nobody@example.com in the last 30 days/));
    expect(mocks.lookupEmailDelivery).toHaveBeenCalledWith('nobody@example.com', 30);
  });

  it('does not call the API for an invalid address', async () => {
    render(<EmailDeliveryLookup />);
    search('not-an-email');

    expect(await screen.findByRole('alert')).toHaveTextContent('Please enter a valid email address.');
    expect(mocks.lookupEmailDelivery).not.toHaveBeenCalled();
  });

  it('shows the server message when the provider lookup fails', async () => {
    mocks.lookupEmailDelivery.mockRejectedValueOnce({
      response: { status: 503, data: { detail: "The email provider isn't set up on this server." } },
    });

    render(<EmailDeliveryLookup />);
    search('shopper@example.com');

    expect(await screen.findByRole('alert')).toHaveTextContent("The email provider isn't set up on this server.");
    expect(screen.getByRole('status')).toHaveTextContent('');
    await waitFor(() => expect(screen.getByRole('button', { name: /check delivery/i })).toBeEnabled());
  });

  it('explains a timeout in plain words', async () => {
    mocks.lookupEmailDelivery.mockRejectedValueOnce({ code: 'ECONNABORTED' });

    render(<EmailDeliveryLookup />);
    search('shopper@example.com');

    expect(await screen.findByRole('alert')).toHaveTextContent('took too long');
  });

  it('warns when the provider returned its maximum number of records', async () => {
    mocks.lookupEmailDelivery.mockResolvedValueOnce({
      email: 'busy@example.com',
      days: 30,
      checked_at: '2026-12-16T07:00:00Z',
      messages: [deliveredMessage],
      total_events: 1000,
      truncated: true,
    });

    render(<EmailDeliveryLookup />);
    search('busy@example.com');

    expect(await screen.findByText(/older emails may be missing/)).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(/1 email to busy@example.com/);
  });
});
