/**
 * Catch-all proxy for /api/* → Cloud Run backend.
 *
 * next.config.js rewrites do not forward headers modified by Edge Middleware,
 * so we proxy here in the Node.js runtime where we have full header control.
 * The API_GATEWAY_KEY is injected server-side; any client-supplied x-api-key
 * is stripped to prevent spoofing. The authenticated user identity is injected
 * via x-axis-user-id (sourced from the NextAuth token — never from the client).
 * Requests without a session are refused here, independent of the middleware
 * matcher, except the public reads listed in auth-policy.
 */
import { type NextRequest, NextResponse } from 'next/server';
import { getToken } from 'next-auth/jwt';

import { isAuthDisabled, isPublicApiRequest } from '@/lib/auth-policy';
import { X_AXIS_USER_ID } from '@/lib/constants';

const BACKEND_URL =
  process.env.NODE_ENV === 'development'
    ? (process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8500')
    : (process.env.INTERNAL_API_URL ?? process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8500');

const API_KEY = process.env.API_GATEWAY_KEY;

async function proxy(request: NextRequest): Promise<NextResponse> {
  const { pathname, search } = request.nextUrl;
  const upstream = `${BACKEND_URL}${pathname}${search}`;

  // Resolve authenticated user identity from the NextAuth token (server-side only).
  const token = await getToken({ req: request, secret: process.env.NEXTAUTH_SECRET });
  if (!token && !isAuthDisabled() && !isPublicApiRequest(request.method, pathname)) {
    return NextResponse.json({ detail: 'Authentication required' }, { status: 401 });
  }

  let userId: string | null = null;
  if (token) {
    if (token.email) {
      userId = token.email as string;
    } else if (token.sub) {
      userId = token.sub;
      console.warn('[proxy] NextAuth token missing email, falling back to sub');
    } else {
      console.warn(
        '[proxy] NextAuth token has no email or sub — user_id will be omitted from trace'
      );
    }
  }

  const headers = new Headers(request.headers);
  // Strip any client-supplied spoofed headers before forwarding.
  headers.delete('x-api-key');
  headers.delete(X_AXIS_USER_ID);
  // Inject trusted server-side headers.
  if (API_KEY) headers.set('x-api-key', API_KEY);
  if (userId) headers.set(X_AXIS_USER_ID, userId);
  // Remove headers that cause issues when proxying
  headers.delete('host');
  headers.delete('connection');

  const hasBody = request.method !== 'GET' && request.method !== 'HEAD';

  const fetchInit: RequestInit & { duplex?: string } = {
    method: request.method,
    headers,
    body: hasBody ? request.body : undefined,
    duplex: hasBody ? 'half' : undefined,
  };

  let upstreamResponse: Response;
  try {
    upstreamResponse = await fetch(upstream, fetchInit);
  } catch (error) {
    const detail = error instanceof Error ? error.message : 'Unknown upstream error';
    return NextResponse.json(
      {
        detail: `API proxy request failed for ${request.method} ${pathname}: ${detail}`,
        upstream,
      },
      { status: 502 }
    );
  }

  const responseHeaders = new Headers(upstreamResponse.headers);
  // Remove hop-by-hop headers
  responseHeaders.delete('transfer-encoding');
  responseHeaders.delete('connection');

  return new NextResponse(upstreamResponse.body, {
    status: upstreamResponse.status,
    statusText: upstreamResponse.statusText,
    headers: responseHeaders,
  });
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
export const HEAD = proxy;
export const OPTIONS = proxy;
