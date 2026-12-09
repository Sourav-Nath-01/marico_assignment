/**
 * Is "now" inside a retailer's usual calling window, such as "12:00-14:00"?
 *
 * Display only. The demo does not enforce calling windows (a production scheduler would dial
 * only inside them); do-not-call is enforced by the backend regardless of this check. The
 * dataset's windows carry no time zone; the retailers are in India, so they are read as Indian
 * Standard Time (UTC+05:30, no daylight saving). A window includes its start and excludes its
 * end, as in the backend's callback-time check.
 */
export interface CallingWindowStatus {
  inside: boolean;
  /** Current time in IST, "HH:MM". */
  nowIst: string;
}

const IST_OFFSET_MINUTES = 5 * 60 + 30;
const WINDOW = /^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$/;

export function callingWindowStatus(window: string | null | undefined, now: Date): CallingWindowStatus | null {
  const match = WINDOW.exec(window ?? "");
  if (!match) return null;
  const start = Number(match[1]) * 60 + Number(match[2]);
  const end = Number(match[3]) * 60 + Number(match[4]);
  if (end <= start) return null; // windows crossing midnight do not occur in the dataset
  const minutes = (now.getUTCHours() * 60 + now.getUTCMinutes() + IST_OFFSET_MINUTES) % (24 * 60);
  const nowIst = `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
  return { inside: minutes >= start && minutes < end, nowIst };
}
