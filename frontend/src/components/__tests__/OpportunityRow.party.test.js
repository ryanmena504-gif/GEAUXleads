import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

jest.mock("react-router-dom", () => ({
  Link: ({ children }) => children,
}), { virtual: true });

const OpportunityRow = require("../OpportunityRow").default;

test("a contractor-of-record label shows on the project row", () => {
  const html = renderToStaticMarkup(
    React.createElement(OpportunityRow, {
      opp: {
        id: "rec1",
        name: "422 Vallette St, New Orleans, LA",
        project_address: "422 Vallette St, New Orleans, LA",
        project_type: "Bathroom",
        source: "Permit",
        party_label: "Contractor of record",
        priority_score: 82,
        priority_band: "A",
      },
    }),
  );
  expect(html).toContain("Contractor of record");
  expect(html).toContain("422 Vallette St");
});
