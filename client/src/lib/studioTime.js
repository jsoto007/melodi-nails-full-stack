import { STUDIO_TIME_ZONE } from '../i18n/index.js';

const NAIVE_DATE_TIME = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?$/;

const STUDIO_PARTS = new Intl.DateTimeFormat('en-US', {
  timeZone: STUDIO_TIME_ZONE,
  hourCycle: 'h23',
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: 'numeric',
  minute: 'numeric',
  second: 'numeric',
});

function studioWallClock(ms) {
  const parts = Object.fromEntries(STUDIO_PARTS.formatToParts(new Date(ms)).map(({ type, value }) => [type, Number(value)]));
  return Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour % 24, parts.minute, parts.second);
}

// The API sends appointment times as studio clock time with no zone
// ("2026-12-29T10:00:00"). `new Date()` would read that in the visitor's own
// zone, so a client in California would be shown 1:00 PM for a 10:00 AM slot.
export function parseStudioDate(value) {
  if (value == null || value === '') return null;
  const match = typeof value === 'string' ? NAIVE_DATE_TIME.exec(value) : null;
  if (!match) {
    const date = value instanceof Date ? value : new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  const [year, month, day, hour, minute, second = 0] = match.slice(1).map((part) => Number(part || 0));
  const wall = Date.UTC(year, month - 1, day, hour, minute, second);
  // The second pass settles times on the far side of a daylight saving change.
  let instant = wall;
  for (let pass = 0; pass < 2; pass += 1) instant += wall - studioWallClock(instant);
  return new Date(instant);
}

// Record timestamps (created_at, last_login_at, ...) also arrive without a zone,
// but they are UTC. Pass them through this before formatting.
export function parseUtcDate(value) {
  if (value == null || value === '') return null;
  const date = new Date(typeof value === 'string' && NAIVE_DATE_TIME.test(value) ? `${value.replace(' ', 'T')}Z` : value);
  return Number.isNaN(date.getTime()) ? null : date;
}

// Today's date at the studio, as YYYY-MM-DD.
export function studioToday() {
  return new Date(studioWallClock(Date.now())).toISOString().slice(0, 10);
}
