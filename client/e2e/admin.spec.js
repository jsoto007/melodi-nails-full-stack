import { expect, test } from '@playwright/test';
import { openDay, preparePage, signIn } from './helpers.js';

test.use({ viewport: { width: 1280, height: 900 }, isMobile: false });

const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  'base64'
);

test.beforeEach(async ({ page }) => {
  page.errors = await preparePage(page);
  await signIn(page, 'en', 'admin@e2e.test', 'admin-password');
  await expect(page).toHaveURL(/\/dashboard\/admin/);
});

test.afterEach(async ({ page }) => {
  expect(page.errors).toEqual([]);
});

test('every admin screen opens, and a new price reaches customers', async ({
  page,
  request,
}) => {
  for (const [path, title] of [
    ['calendar', 'Calendar & availability'],
    ['gallery', 'Gallery management'],
    ['settings', 'Studio configuration'],
  ]) {
    await page.goto(`/dashboard/admin/${path}`);
    await expect(page.getByRole('heading', { level: 1, name: title })).toBeVisible();
  }
  await page.getByRole('button', { name: 'Edit', exact: true }).last().click();
  const name = await page.locator('#service-name').inputValue();
  await page.locator('#service-price').fill('77');
  await page.getByRole('button', { name: 'Guardar cambios' }).click();
  await expect
    .poll(
      async () =>
        (await (await request.get('/api/pricing/session-options')).json()).find(
          (option) => option.name === name
        ).price_cents
    )
    .toBe(7700);
});

test('the calendar shows a booking made long ago, on its day', async ({ page }) => {
  await page.goto('/dashboard/admin/calendar');
  await expect(
    page.getByRole('button', { name: /Early Bird.*8:00 PM – 9:00 PM/ })
  ).toBeVisible();
  await page.getByRole('button', { name: 'week', exact: true }).click();
  await expect(
    page.getByRole('button', { name: /8:00 PM – 9:00 PM.*Early Bird/ })
  ).toBeVisible();
});

// The browser is set to Tokyo: everything must still be New York time.
test('add an appointment, find it on the right day, and edit it without moving it', async ({
  page,
  request,
}) => {
  const day = openDay(8);
  await page.goto('/dashboard/admin/calendar');
  await page.getByRole('button', { name: 'New appointment' }).click();
  await page.locator('#new-appointment-guest-name').fill('Dana Cruz');
  await page.locator('#new-appointment-guest-email').fill('dana@e2e.test');
  await page.locator('#new-appointment-scheduled-start').fill(`${day}T11:45`);
  await page.locator('#new-appointment-duration').fill('75');
  await page.getByRole('button', { name: 'Add to calendar' }).click();
  await expect(page.getByText(/Scheduled start: .*11:45 AM/)).toBeVisible();
  await page
    .getByRole('dialog')
    .last()
    .getByRole('button', { name: /confirm|create|save/i })
    .last()
    .click();
  await expect(page.getByText('Dana Cruz').first()).toBeVisible();

  await expect(page.getByText('Appointment created.')).toBeInViewport();
  await expect(page.getByRole('dialog')).toHaveCount(0);

  const find = async () =>
    (await (await page.request.get('/api/admin/appointments')).json()).items.find(
      (entry) => JSON.stringify(entry).includes('dana@e2e.test')
    );
  await expect.poll(find).toBeTruthy();
  const saved = await find();
  expect([saved.scheduled_start, saved.duration_minutes]).toEqual([
    `${day}T11:45:00`,
    75,
  ]);
  const offered = await (
    await request.get(`/api/availability?date=${day}&session_option_ids=1`)
  ).json();
  expect(offered.slots.map((slot) => slot.start)).not.toContain(`${day}T12:00:00`);

  await page
    .getByRole('row', { name: /Dana Cruz/ })
    .getByRole('button', { name: 'Edit appointment' })
    .click();
  await page.locator(`#appointment-${saved.id}-notes`).fill('Almond shape');
  await page.getByRole('button', { name: 'Save changes' }).first().click();
  await page
    .getByRole('dialog')
    .last()
    .getByRole('button', { name: /confirm|update|save/i })
    .last()
    .click();
  await expect.poll(async () => (await find()).client_description).toBe('Almond shape');
  const edited = await find();
  expect([edited.scheduled_start, edited.duration_minutes]).toEqual([
    `${day}T11:45:00`,
    75,
  ]);

  await page.goto(`/dashboard/admin/calendar/${saved.id}`);
  await expect(page.getByText(/11:45:00 AM/).first()).toBeVisible();

  // An uploaded photo stays, opens in the viewer and closes with Escape or a click outside.
  await page
    .locator('input[type="file"]')
    .first()
    .setInputFiles({ name: 'nails.png', mimeType: 'image/png', buffer: PNG });
  await expect(page.getByText('Asset attached to appointment.')).toBeVisible();
  const open = page.getByRole('button', { name: /^Open .* viewer$/ }).first();
  const viewer = page.getByRole('dialog', { name: 'Asset viewer' });
  await open.click();
  await expect(viewer).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(viewer).toHaveCount(0);
  await open.click();
  await page.mouse.click(5, 450);
  await expect(viewer).toHaveCount(0);

  await page.reload();
  await expect(open).toBeVisible();
});

test("a client's page lists their old bookings and files", async ({ page }) => {
  const users = await (await page.request.get('/api/admin/users')).json();
  await page.goto(
    `/dashboard/admin/user/${users.find((user) => user.email === 'ana@e2e.test').id}`
  );
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await expect(page.getByText('Almond shape, short').first()).toBeVisible();
  await expect(page.getByText(/8:00:00 PM/).first()).toBeVisible();
});
