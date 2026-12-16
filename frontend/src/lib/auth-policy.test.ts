import { describe, expect, it, vi } from 'vitest';

import { isAllowedGoogleAccount, isAuthDisabled, isPublicApiRequest } from './auth-policy';

vi.spyOn(console, 'error').mockImplementation(() => {});

const workspaceProfile = { email: 'ana@example.com', email_verified: true, hd: 'example.com' };

describe('isAuthDisabled', () => {
  it('requires auth when AUTH_REQUIRED is unset', () => {
    expect(isAuthDisabled({})).toBe(false);
  });

  it('allows disabling auth outside production', () => {
    expect(isAuthDisabled({ AUTH_REQUIRED: 'false', VERCEL_ENV: 'preview' })).toBe(true);
    expect(isAuthDisabled({ AUTH_REQUIRED: 'false' })).toBe(true);
  });

  it('ignores AUTH_REQUIRED=false on a production deployment', () => {
    expect(isAuthDisabled({ AUTH_REQUIRED: 'false', VERCEL_ENV: 'production' })).toBe(false);
  });
});

describe('isPublicApiRequest', () => {
  it('allows only reads of the theme', () => {
    expect(isPublicApiRequest('GET', '/api/config/theme')).toBe(true);
    expect(isPublicApiRequest('head', '/api/config/theme/')).toBe(true);
    expect(isPublicApiRequest('POST', '/api/config/theme')).toBe(false);
  });

  it.each([
    '/api/config/agents',
    '/api/config/features',
    '/api/config/plugins',
    '/api/config/metric-definitions',
    '/api/config/theme-other',
    '/api/config',
  ])('requires a session for %s', (path) => {
    expect(isPublicApiRequest('GET', path)).toBe(false);
  });
});

describe('isAllowedGoogleAccount', () => {
  const env = { AUTH_DOMAIN: 'example.com', VERCEL_ENV: 'production' };

  it('allows a verified Workspace account of the configured domain', () => {
    expect(isAllowedGoogleAccount(workspaceProfile, env)).toBe(true);
    expect(isAllowedGoogleAccount({ ...workspaceProfile, email: 'Ana@Example.com' }, env)).toBe(
      true
    );
  });

  it('refuses an unverified email', () => {
    expect(isAllowedGoogleAccount({ ...workspaceProfile, email_verified: false }, env)).toBe(false);
  });

  it('refuses a matching email without the Workspace hosted-domain claim', () => {
    expect(isAllowedGoogleAccount({ ...workspaceProfile, hd: undefined }, env)).toBe(false);
  });

  it('refuses another domain, including a lookalike suffix', () => {
    expect(
      isAllowedGoogleAccount({ email: 'x@evil.com', email_verified: true, hd: 'evil.com' }, env)
    ).toBe(false);
    expect(
      isAllowedGoogleAccount(
        { email: 'x@notexample.com', email_verified: true, hd: 'notexample.com' },
        env
      )
    ).toBe(false);
  });

  it('refuses every sign-in on production when AUTH_DOMAIN is unset', () => {
    expect(isAllowedGoogleAccount(workspaceProfile, { VERCEL_ENV: 'production' })).toBe(false);
  });

  it('allows any verified account outside production when AUTH_DOMAIN is unset', () => {
    expect(isAllowedGoogleAccount(workspaceProfile, {})).toBe(true);
    expect(isAllowedGoogleAccount({ ...workspaceProfile, email_verified: false }, {})).toBe(false);
  });
});
