import NextAuth from 'next-auth';
import GoogleProvider from 'next-auth/providers/google';

import { type GoogleSignInProfile, isAllowedGoogleAccount } from '@/lib/auth-policy';

const authDomain = process.env.AUTH_DOMAIN?.trim();

const handler = NextAuth({
  providers: [
    GoogleProvider({
      clientId: process.env.GOOGLE_CLIENT_ID!,
      clientSecret: process.env.GOOGLE_CLIENT_SECRET!,
      // Ask Google to show only accounts of the allowed Workspace domain. This is a
      // UI hint; the signIn callback is what enforces the domain.
      ...(authDomain ? { authorization: { params: { hd: authDomain } } } : {}),
    }),
  ],
  callbacks: {
    signIn({ profile }) {
      return isAllowedGoogleAccount(profile as GoogleSignInProfile | undefined);
    },
  },
  pages: {
    signIn: '/auth/signin',
  },
});

export { handler as GET, handler as POST };
