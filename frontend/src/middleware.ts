import { type NextRequest, NextResponse } from 'next/server';
import { getToken } from 'next-auth/jwt';

import { isAuthDisabled } from '@/lib/auth-policy';

// Set AUTH_REQUIRED=false to disable authentication outside production (e.g. local dev
// or staging). Defaults to enabled when unset; a production deployment ignores it.
export async function middleware(request: NextRequest) {
  if (isAuthDisabled()) {
    return NextResponse.next();
  }

  const token = await getToken({ req: request, secret: process.env.NEXTAUTH_SECRET });
  if (!token) {
    const signIn = new URL('/auth/signin', request.url);
    signIn.searchParams.set('callbackUrl', request.url);
    return NextResponse.redirect(signIn);
  }

  return NextResponse.next();
}

// Only the theme stays public under /api/config: the sign-in page needs branding.
// The API proxy enforces the same rule, so this matcher is not the only gate.
export const config = {
  matcher: [
    '/((?!auth/|api/auth|api/config/theme|_next/static|_next/image|images/|branding/|agents/|favicon\\.ico).*)',
  ],
};
