import fs from "fs";
import path from "path";

test.each(["Intake.jsx", "Intake.css", "IntakeAvailability.jsx"])("intake template %s has no dollar sign or credential claims", (file) => {
  const template = fs.readFileSync(path.join(__dirname, "..", file), "utf8");
  expect(template).not.toContain("$");
  expect(template).not.toMatch(/\b(?:licensed|insured)\b/i);
});
