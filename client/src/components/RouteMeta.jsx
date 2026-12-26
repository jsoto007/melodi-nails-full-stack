import { useEffect } from 'react';
import { useLocation } from 'react-router-dom';

const SITE_URL = 'https://melodinails.com';
const PRIVATE_ROUTES =
  /^\/(portal|dashboard|auth|forgot-password|reset-password|verify-email|activate-account|booking)(\/|$)/;

// index.html describes the home page. Without this, every other page would tell
// search engines it is a duplicate of the home page.
export default function RouteMeta() {
  const { pathname } = useLocation();

  useEffect(() => {
    const url = `${SITE_URL}${pathname === '/' ? '/' : pathname.replace(/\/+$/, '')}`;
    document.querySelector('link[rel="canonical"]')?.setAttribute('href', url);
    document.querySelector('meta[property="og:url"]')?.setAttribute('content', url);
    document
      .querySelector('meta[name="robots"]')
      ?.setAttribute('content', PRIVATE_ROUTES.test(pathname) ? 'noindex, nofollow' : 'index, follow');
  }, [pathname]);

  return null;
}
