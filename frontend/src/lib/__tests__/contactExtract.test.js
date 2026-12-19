import { extractContact, extractEmail, extractPhone } from "../contactExtract.js";

test("extractPhone skips Ryan's own numbers and returns a real lead number", () => {
  expect(extractPhone("Call 504-264-4919 or (504) 230-0550.")).toBeNull();
  expect(
    extractPhone("Shop line 504-264-4919; owner listed at 504-300-0700.")
  ).toBe("(504) 300-0700");
});

test("extractEmail skips Ryan's own emails and domain and returns a real lead email", () => {
  expect(
    extractEmail(
      "ryanmena@theshirtlesshandyman.com ryanmena504@gmail.com " +
      "theshirtlesshandyman@gmail.com ryanmena@myyahoo.com info@theshirtlesshandyman.com"
    )
  ).toBeNull();
  expect(
    extractEmail("ryanmena@theshirtlesshandyman.com and owner@nolabuilders.com")
  ).toBe("owner@nolabuilders.com");
});

test("extractContact returns both clean values when present", () => {
  expect(
    extractContact("Owner Jes Armitage, (504) 300-0700, jes@reverealtors.com")
  ).toEqual({
    phone: "(504) 300-0700",
    email: "jes@reverealtors.com",
  });
});
