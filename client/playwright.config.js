import { defineConfig, devices } from '@playwright/test';

// Browser tests against the built site and a throwaway server (tests/e2e_server.py)
// with fake Stripe and email. Run `npm run build` first; set E2E_PYTHON to the Python
// that has requirements.txt and pytest installed.
const PORT = process.env.E2E_PORT || '5055';

export default defineConfig({
  testDir: './e2e',
  // One server and one database for all tests, so bookings must not race.
  workers: 1,
  timeout: 30_000,
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    actionTimeout: 8_000,
    trace: 'retain-on-failure',
    // Visitors elsewhere must still see and book New York times.
    timezoneId: 'Asia/Tokyo',
  },
  projects: [{ name: 'phone', use: { ...devices['Pixel 7'] } }],
  webServer: {
    command: `${process.env.E2E_PYTHON || 'python3'} ../tests/e2e_server.py`,
    url: `http://127.0.0.1:${PORT}/api/testimonials`,
    reuseExistingServer: false,
  },
});
