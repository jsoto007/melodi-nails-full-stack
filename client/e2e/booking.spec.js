import { expect, test } from '@playwright/test';
import { COPY, fillWizard, openDay, payButton, preparePage } from './helpers.js';

const TIMES = {
  en: { morning: '11:00 AM', afternoon: '2:00 PM' },
  es: { morning: /^11:00\sa\.\s?m\.$/, afternoon: /^2:00\sp\.\s?m\.$/ },
};

for (const [index, language] of ['en', 'es'].entries()) {
  test(`book, pay and get a confirmation (${language})`, async ({ page, request }) => {
    const errors = await preparePage(page, language);
    const date = openDay(index * 2);
    const email = `bea-${language}@e2e.test`;
    await fillWizard(page, language, {
      service: 'Classic manicure',
      category: 'Mani',
      date,
      period: 'morning',
      time: TIMES[language].morning,
      email,
    });
    await payButton(page, language).click();

    await expect(
      page.getByText(COPY[language].booking.checkout.hold.replace('{minutes}', '10'))
    ).toBeVisible();
    await page.getByRole('button', { name: 'Pay now (test)' }).click();

    await expect(
      page.getByText(COPY[language].confirmation.title.confirmed)
    ).toBeVisible();
    await expect(page.getByText(/APT\d{8}-[0-9A-F]{4}/).first()).toBeVisible();
    await expect(page.getByText(TIMES[language].morning).first()).toBeVisible();

    const sent = (await (await request.get('/api/_e2e/outbox')).json()).filter(
      (mail) => mail.text.includes(email) || mail.to.includes(email)
    );
    expect(
      sent.some((mail) => mail.to.includes(email) && mail.text.includes('11:00 AM'))
    ).toBe(true);
    expect(errors).toEqual([]);

    // Nobody else is offered that time.
    const { slots } = await (
      await request.get(`/api/availability?date=${date}&session_option_ids=1`)
    ).json();
    expect(slots.map((slot) => slot.start)).not.toContain(`${date}T11:00:00`);
  });
}

test('a time taken while choosing is explained, and another can be picked', async ({
  browser,
}) => {
  const date = openDay(4);
  const choice = {
    service: 'Classic manicure',
    category: 'Mani',
    date,
    period: 'afternoon',
    time: '2:00 PM',
  };
  const first = await (await browser.newContext()).newPage();
  const second = await (await browser.newContext()).newPage();
  await preparePage(first);
  await preparePage(second);
  await fillWizard(first, 'en', { ...choice, email: 'first@e2e.test' });
  await fillWizard(second, 'en', { ...choice, email: 'second@e2e.test' });

  await payButton(first, 'en').click();
  await expect(first.getByRole('button', { name: 'Pay now (test)' })).toBeVisible();
  await payButton(second, 'en').click();
  await expect(
    second.getByText('The selected time is no longer available.').first()
  ).toBeVisible();
  await second.getByRole('button', { name: /^Afternoon/ }).click();
  await expect(second.getByRole('button', { name: '2:00 PM', exact: true })).toHaveCount(
    0
  );
  await expect(
    second.getByRole('button', { name: '4:00 PM', exact: true })
  ).toBeVisible();

  // Going back does not lose the first customer's own time.
  await first.getByRole('button', { name: COPY.en.booking.checkout.back }).click();
  await payButton(first, 'en').click();
  await first.getByRole('button', { name: 'Pay now (test)' }).click();
  await expect(first.getByText(COPY.en.confirmation.title.confirmed)).toBeVisible();
});

test('the add-on discount reaches the amount charged', async ({ page }) => {
  await preparePage(page);
  await page.goto('/appointments/new');
  await page.getByRole('button', { name: /^Classic manicure/ }).click();
  await page.getByRole('button', { name: /^Continue/ }).click();
  await page.locator('input[name="selected_date"]').fill(openDay(6));
  await page.getByRole('button', { name: /^Morning/ }).click();
  await page.getByRole('button', { name: '10:00 AM', exact: true }).click();
  await page.getByRole('button', { name: /^Continue/ }).click();
  await page
    .getByRole('button', { name: /^Pedicure/ })
    .click()
    .catch(() => {});
  await page.getByRole('button', { name: 'Add Gel pedicure' }).click();
  await page.getByRole('button', { name: /^Continue/ }).click();
  for (const [name, value] of Object.entries({
    first_name: 'Cat',
    last_name: 'Ruiz',
    email: 'cat@e2e.test',
    phone: '1',
  })) {
    await page.locator(`input[name="${name}"]`).fill(value);
  }
  await page.getByRole('button', { name: /^Continue/ }).click();
  const initiated = page.waitForResponse('**/api/payments/stripe/initiate');
  await payButton(page, 'en').click();
  // $50 + $60 less 10% = $104; the deposit is 20% of that.
  expect((await initiated).request().postDataJSON().expected_amount_cents).toBe(2080);
  expect((await initiated).status()).toBe(200);
});
