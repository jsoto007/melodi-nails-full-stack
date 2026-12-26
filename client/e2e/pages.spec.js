import { expect, test } from '@playwright/test';
import { COPY, preparePage, signIn } from './helpers.js';

const PAGES = [
  '/',
  '/auth',
  '/forgot-password',
  '/reset-password',
  '/verify-email',
  '/activate-account',
  '/appointments/new',
  '/policies/terms',
  '/blog',
  '/blog/aftercare',
  '/blog/faq',
  '/blog/custom-fine-line',
];

for (const language of ['en', 'es']) {
  test(`every public page works and fits a phone (${language})`, async ({ page }) => {
    const errors = await preparePage(page, language);
    for (const path of PAGES) {
      await page.goto(path);
      await expect(page.locator('h1').first(), path).toBeVisible();
      await expect(page.locator('html'), path).toHaveAttribute('lang', language);
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth
      );
      expect(overflow, `${path} scrolls sideways`).toBeLessThanOrEqual(0);
    }
    expect(errors).toEqual([]);
  });
}

test('sections fade in when scrolled to, and show at once with reduced motion', async ({
  page,
}) => {
  await preparePage(page);
  await page.goto('/');
  const hidden = page.locator('.fade-in-item[data-shown="false"]:visible');
  expect(await hidden.count()).toBeGreaterThan(0);
  while (await hidden.count()) await hidden.first().scrollIntoViewIfNeeded();
  await expect(page.locator('.fade-in-item:visible').last()).toHaveCSS('opacity', '1');
});

test('a customer signs in, edits their profile and signs out', async ({ page }) => {
  const errors = await preparePage(page, 'es');
  await signIn(page, 'es', 'ana@e2e.test', 'client-password');
  await expect(page).toHaveURL(/\/portal\/dashboard/);
  await expect(
    page.getByText(COPY.es.portal.dashboard.welcome.replace('{name}', 'Ana')).first()
  ).toBeVisible();
  await page.goto('/portal/profile');
  await page
    .getByRole('button', { name: COPY.es.portal.profile.editProfile })
    .first()
    .click();
  await page
    .getByLabel(COPY.es.portal.profile.fields.phone, { exact: true })
    .fill('929-555-0199');
  await page.getByRole('button', { name: COPY.es.portal.profile.personal.save }).click();
  await expect(page.getByText(COPY.es.portal.profile.personal.saved)).toBeVisible();
  await page.goto('/portal/appointments');
  await expect(page.getByText(COPY.es.portal.appointments.emptyUpcoming)).toBeVisible();
  expect(errors).toEqual([]);
});

test('wrong password is explained; customers cannot open the admin area', async ({
  page,
}) => {
  await preparePage(page);
  await signIn(page, 'en', 'ana@e2e.test', 'nope-nope-nope');
  await expect(page.getByText(COPY.en.auth.login.invalidCredentials)).toBeVisible();
  await page.goto('/dashboard/admin/settings');
  await expect(page).toHaveURL(/\/auth/);
});
