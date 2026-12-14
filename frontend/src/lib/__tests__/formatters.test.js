import {
  fmtDate,
  fmtDateShort,
  fmtDateTime,
  isDateOnly,
  parseCalendarDate,
} from "../formatters";

describe("calendar date formatting (no UTC off-by-one)", () => {
  test("isDateOnly distinguishes YYYY-MM-DD from full timestamps", () => {
    expect(isDateOnly("2026-12-17")).toBe(true);
    expect(isDateOnly(" 2026-12-17 ")).toBe(true);
    expect(isDateOnly("2026-12-17T15:11:00Z")).toBe(false);
    expect(isDateOnly("")).toBe(false);
    expect(isDateOnly(null)).toBe(false);
  });

  test("parseCalendarDate keeps YYYY-MM-DD on the exact local calendar day", () => {
    const d = parseCalendarDate("2026-12-17");
    expect(d).not.toBeNull();
    expect(d.getFullYear()).toBe(2026);
    expect(d.getMonth()).toBe(11);
    expect(d.getDate()).toBe(17);
  });

  test("fmtDate renders YYYY-MM-DD without shifting backward in western timezones", () => {
    expect(fmtDate("2026-12-17")).toBe("Dec 17, 2026");
    expect(fmtDate("2026-01-01")).toBe("Jan 1, 2026");
    expect(fmtDate("2026-11-18")).toBe("Nov 18, 2026");
  });

  test("fmtDateShort renders YYYY-MM-DD without shifting backward", () => {
    expect(fmtDateShort("2026-12-17")).toBe("Dec 17");
    expect(fmtDateShort("2026-01-01")).toBe("Jan 1");
  });

  test("fmtDateTime renders date-only values as calendar dates instead of 6:00 PM previous day", () => {
    expect(fmtDateTime("2026-12-14")).toBe("Dec 14, 2026");
  });

  test("invalid or empty inputs return em-dash", () => {
    expect(fmtDate("")).toBe("—");
    expect(fmtDate(null)).toBe("—");
    expect(fmtDate("not-a-date")).toBe("—");
    expect(fmtDateShort("not-a-date")).toBe("—");
    expect(fmtDateTime("not-a-date")).toBe("—");
  });
});
