/**
 * Authentication policy shared by the middleware, the API proxy and NextAuth.
 *
 * Every rule here fails closed on a production deployment: a missing or
 * permissive setting must never open the app to anonymous or outside users.
 */

type Env = Record<string, string | undefined>;

/**
 * API paths that anonymous callers may read through the proxy.
 *
 * The sign-in page renders branding from the theme before anyone is logged in,
 * so the theme is the only public endpoint. Everything else needs a session.
 */
export const PUBLIC_API_PATHS: ReadonlySet<string> = new Set(['/api/config/theme']);

const PUBLIC_API_METHODS: ReadonlySet<string> = new Set(['GET', 'HEAD']);

export function isProductionDeployment(env: Env = process.env): boolean {
  return env.VERCEL_ENV === 'production';
}

/**
 * True only when AUTH_REQUIRED is explicitly "false" outside production.
 * A production deployment always requires authentication.
 */
export function isAuthDisabled(env: Env = process.env): boolean {
  if (env.AUTH_REQUIRED !== 'false') return false;
  if (isProductionDeployment(env)) {
    console.error('[auth] AUTH_REQUIRED=false is ignored on a production deployment');
    return false;
  }
  return true;
}

export function isPublicApiRequest(method: string, pathname: string): boolean {
  const normalized = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
  return PUBLIC_API_METHODS.has(method.toUpperCase()) && PUBLIC_API_PATHS.has(normalized);
}

export interface GoogleSignInProfile {
  email?: string | null;
  email_verified?: boolean | null;
  hd?: string | null;
}

/**
 * Decide whether a Google account may sign in.
 *
 * With AUTH_DOMAIN set, the account must be a verified Google Workspace account
 * of that domain: the `hd` claim and the email domain must both match.
 * Without AUTH_DOMAIN, any verified account may sign in outside production;
 * production refuses every sign-in until the domain is configured.
 */
export function isAllowedGoogleAccount(
  profile: GoogleSignInProfile | undefined,
  env: Env = process.env
): boolean {
  const domain = env.AUTH_DOMAIN?.trim().toLowerCase();
  if (!domain) {
    if (isProductionDeployment(env)) {
      console.error('[auth] AUTH_DOMAIN is not set on a production deployment; refusing sign-in');
      return false;
    }
    return profile?.email_verified === true;
  }

  if (!profile || profile.email_verified !== true) return false;
  const email = profile.email?.trim().toLowerCase() ?? '';
  const hostedDomain = profile.hd?.trim().toLowerCase() ?? '';
  return hostedDomain === domain && email.endsWith(`@${domain}`);
}
