import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const getToken = vi.fn();
vi.mock('next-auth/jwt', () => ({ getToken: (...args: unknown[]) => getToken(...args) }));

const fetchMock = vi.fn();

async function call(method: string, path: string) {
  const { GET, POST } = await import('./route');
  const handler = method === 'POST' ? POST : GET;
  return handler(new NextRequest(`https://axis.test${path}`, { method }));
}

describe('API proxy authentication', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockResolvedValue(new Response('{}', { status: 200 }));
    vi.stubEnv('AUTH_REQUIRED', '');
    vi.stubEnv('VERCEL_ENV', 'production');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    getToken.mockReset();
    fetchMock.mockReset();
  });

  it.each(['/api/config/agents', '/api/config/metric-definitions', '/api/store/query'])(
    'refuses an anonymous request to %s without calling the backend',
    async (path) => {
      getToken.mockResolvedValue(null);
      const res = await call('GET', path);
      expect(res.status).toBe(401);
      expect(fetchMock).not.toHaveBeenCalled();
    }
  );

  it('lets an anonymous caller read the theme', async () => {
    getToken.mockResolvedValue(null);
    const res = await call('GET', '/api/config/theme');
    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('refuses an anonymous write to the theme', async () => {
    getToken.mockResolvedValue(null);
    const res = await call('POST', '/api/config/theme');
    expect(res.status).toBe(401);
  });

  it('forwards a signed-in request with the user identity', async () => {
    getToken.mockResolvedValue({ email: 'ana@example.com' });
    const res = await call('GET', '/api/config/agents');
    expect(res.status).toBe(200);
    const headers = fetchMock.mock.calls[0][1].headers as Headers;
    expect(headers.get('x-axis-user-id')).toBe('ana@example.com');
  });

  it('ignores AUTH_REQUIRED=false on production', async () => {
    vi.stubEnv('AUTH_REQUIRED', 'false');
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getToken.mockResolvedValue(null);
    const res = await call('GET', '/api/config/agents');
    expect(res.status).toBe(401);
  });
});
