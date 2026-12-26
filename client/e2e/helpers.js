import { expect } from '@playwright/test';
import auth from '../src/i18n/messages/auth.js';
import booking from '../src/i18n/messages/booking.js';
import common from '../src/i18n/messages/common.js';
import confirmation from '../src/i18n/messages/confirmation.js';
import portal from '../src/i18n/messages/portal.js';

const STRIPE_STUB = new URL('./stripe-stub.js', import.meta.url).pathname;

/** The site's own copy, so tests check that the right language is on screen. */
export const COPY = Object.fromEntries(
  ['en', 'es'].map((language) => [
    language,
    {
      auth: auth[language],
      booking: booking[language],
      common: common[language],
      confirmation: confirmation[language],
      portal: portal[language],
    },
  ])
);

/** Fake Stripe, block the rest of the internet, and collect every page error. */
export async function preparePage(page, language = 'en') {
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => {
    // Chromium prints every 401 (signed out) and blocked request as an error.
    if (message.type() === 'error' && !/Failed to load resource/.test(message.text()))
      errors.push(message.text());
  });
  await page.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) =>
    route.request().url().startsWith('https://js.stripe.com/')
      ? route.fulfill({ path: STRIPE_STUB, contentType: 'text/javascript' })
      : route.abort()
  );
  await page.addInitScript(
    (code) => window.localStorage.setItem('melodi-nails:language', code),
    language
  );
  return errors;
}

/** The first day from tomorrow on, in New York, that is not a Sunday (closed), plus `extra` days. */
export function openDay(extra = 0) {
  const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(
    new Date()
  );
  const day = new Date(`${today}T12:00:00Z`);
  day.setUTCDate(day.getUTCDate() + 1 + extra);
  if (day.getUTCDay() === 0) day.setUTCDate(day.getUTCDate() + 1);
  return day.toISOString().slice(0, 10);
}

/** From an empty wizard to the review step. */
export async function fillWizard(
  page,
  language,
  { service, category, date, time, period, email }
) {
  const { booking: copy, common: shared, confirmation: picker } = COPY[language];
  const next = page.getByRole('button', {
    name: new RegExp(`${shared.actions.continue}|${copy.buttons.skip}`),
  });

  await page.goto('/appointments/new');
  await expect(page.getByRole('heading', { name: copy.header.title })).toBeVisible();
  const categoryRow = page.getByRole('button', { name: new RegExp(`^${category}`) });
  if ((await categoryRow.getAttribute('aria-expanded')) !== 'true')
    await categoryRow.click();
  await page.getByRole('button', { name: new RegExp(`^${service}`) }).click();
  await next.click();

  await page.locator('input[name="selected_date"]').fill(date);
  await page
    .getByRole('button', { name: new RegExp(`^${picker.timePicker.periods[period]}`) })
    .click();
  await page.getByRole('button', { name: time, exact: true }).click();
  await next.click();

  await expect(page.getByRole('heading', { name: copy.addons.title })).toBeVisible();
  await next.click();

  await page.locator('input[name="first_name"]').fill('Bea');
  await page.locator('input[name="last_name"]').fill('Lopez');
  await page.locator('input[name="email"]').fill(email);
  await page.locator('input[name="phone"]').fill('555-0100');
  await next.click();
  await expect(page.getByRole('heading', { name: copy.review.title })).toBeVisible();
}

export function payButton(page, language) {
  const { buttons } = COPY[language].booking;
  return page.getByRole('button', {
    name: new RegExp(`^(${buttons.continueToPayment}|${buttons.pay.split(' ')[0]} \\$)`),
  });
}

export async function signIn(page, language, email, password) {
  await page.goto('/auth');
  await page.locator('input[type="email"]').fill(email);
  await page.locator('input[type="password"]').fill(password);
  await page.locator('form button[type="submit"]').click();
}
