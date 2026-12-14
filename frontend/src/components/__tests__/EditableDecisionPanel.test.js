import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import EditableDecisionPanel from "../EditableDecisionPanel";

test("renders Next follow-up calendar date without UTC off-by-one shift and exposes Notes editor", () => {
  const opp = {
    id: "recTrNqVSx4g0DA5x",
    ryans_decision: "Pursue",
    outcome: "Pending",
    next_follow_up: "2026-12-17",
    notes: "Touch 1 emailed Raymond Armant at Trapolin-Peer.",
  };
  const html = renderToStaticMarkup(<EditableDecisionPanel opp={opp} />);
  expect(html).toContain("Currently: Dec 17, 2026");
  expect(html).not.toContain("Dec 16, 2026");
  expect(html).toContain('data-testid="input-notes"');
  expect(html).toContain('data-testid="save-notes"');
  expect(html).toContain("Touch 1 emailed Raymond Armant at Trapolin-Peer.");
});
