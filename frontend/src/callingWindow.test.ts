import { describe, expect, it } from "vitest";
import { callingWindowStatus } from "./callingWindow";

// IST = UTC + 05:30, so 12:00 IST is 06:30 UTC.
const utc = (hh: number, mm: number) => new Date(Date.UTC(2026, 11, 9, hh, mm));

describe("callingWindowStatus", () => {
  it("reads the window in IST, including the start and excluding the end", () => {
    expect(callingWindowStatus("12:00-14:00", utc(6, 29))).toEqual({ inside: false, nowIst: "11:59" });
    expect(callingWindowStatus("12:00-14:00", utc(6, 30))).toEqual({ inside: true, nowIst: "12:00" });
    expect(callingWindowStatus("12:00-14:00", utc(8, 29))).toEqual({ inside: true, nowIst: "13:59" });
    expect(callingWindowStatus("12:00-14:00", utc(8, 30))).toEqual({ inside: false, nowIst: "14:00" });
  });

  it("wraps past midnight IST", () => {
    expect(callingWindowStatus("17:00-19:00", utc(19, 0))).toEqual({ inside: false, nowIst: "00:30" });
  });

  it("returns null when there is no usable window", () => {
    expect(callingWindowStatus(null, utc(7, 0))).toBeNull();
    expect(callingWindowStatus("—", utc(7, 0))).toBeNull();
    expect(callingWindowStatus("14:00-12:00", utc(7, 0))).toBeNull();
    expect(callingWindowStatus("25:00-26:00", utc(7, 0))).toBeNull();
  });
});
