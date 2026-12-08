import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import api from '../api';
import {
  authService,
  LOGIN_NETWORK_ERROR_MESSAGE,
  LOGIN_TIMEOUT_MS,
  isNetworkFailure,
} from '../authService';

const timeoutError = () =>
  Object.assign(new Error('timeout of 30000ms exceeded'), { code: 'ECONNABORTED' });
const tokens = { data: { access_token: 'a', refresh_token: 'r', token_type: 'bearer', expires_in: 60 } };
const me = { data: { id: 'u1', email: 'brand@example.com', role: 'vendor' } };
const credentials = { email: 'brand@example.com', password: 'secret' };

describe('authService.login network resilience', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('uses a longer timeout and retries once when the request times out', async () => {
    const post = vi.spyOn(api, 'post').mockRejectedValueOnce(timeoutError()).mockResolvedValueOnce(tokens);
    vi.spyOn(api, 'get').mockResolvedValue(me);

    const pending = authService.login(credentials);
    await vi.runAllTimersAsync();
    const result = await pending;

    expect(post).toHaveBeenCalledTimes(2);
    expect(post).toHaveBeenCalledWith('/auth/login', credentials, { timeout: LOGIN_TIMEOUT_MS });
    expect(result.user.email).toBe('brand@example.com');
  });

  it('shows a friendly message when the server cannot be reached twice', async () => {
    const post = vi.spyOn(api, 'post').mockRejectedValue(timeoutError());

    const pending = authService.login(credentials).catch((error: Error) => error);
    await vi.runAllTimersAsync();
    const error = await pending;

    expect(post).toHaveBeenCalledTimes(2);
    expect((error as Error).message).toBe(LOGIN_NETWORK_ERROR_MESSAGE);
    expect((error as Error).message).not.toMatch(/ms exceeded/);
  });

  it('does not retry a wrong password', async () => {
    const post = vi.spyOn(api, 'post').mockRejectedValue({
      response: { status: 401, data: { detail: 'Incorrect email or password' } },
    });

    await expect(authService.login(credentials)).rejects.toThrow('Incorrect email or password');
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('only treats failures without an HTTP response as network failures', () => {
    expect(isNetworkFailure(timeoutError())).toBe(true);
    expect(isNetworkFailure({ code: 'ERR_NETWORK', message: 'Network Error' })).toBe(true);
    expect(isNetworkFailure({ response: { status: 504 }, code: 'ECONNABORTED' })).toBe(false);
  });
});
