// FTF-0006-F1 -- the real-Chromium half of tests/integration/test_ftf_0006_f1_browser_trace.py.
//
// Opens the production build of the model-catalog journey (served by `next start`), clicks
// "Load projects" (a real `fetch` to the API origin from the built bundle) and prints, as one JSON
// line: every request the page sent to the API origin with its `traceparent`, the API's answers,
// the document's response headers, and the alert the page shows. The orchestrator then matches the
// header against the span the API exported. Usage:
//   node ftf_0006_f1_trace_driver.mjs <page url> <api origin>
/* global process, console, URL */
import { chromium } from "@playwright/test";

const [pageUrl, apiOrigin] = process.argv.slice(2);
if (!pageUrl || !apiOrigin) {
  console.error("usage: ftf_0006_f1_trace_driver.mjs <page url> <api origin>");
  process.exit(2);
}
const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
const browser = await chromium.launch(executablePath ? { executablePath } : {});
try {
  const page = await browser.newPage();
  const requests = [];
  const answers = [];
  page.on("request", (request) => {
    if (new URL(request.url()).origin === apiOrigin) {
      requests.push({
        method: request.method(),
        url: request.url(),
        traceparent: request.headers()["traceparent"] ?? null,
      });
    }
  });
  page.on("response", (response) => {
    if (new URL(response.url()).origin === apiOrigin) {
      answers.push({ url: response.url(), status: response.status() });
    }
  });
  const documentResponse = await page.goto(pageUrl, { waitUntil: "networkidle" });
  const button = page.getByRole("button", { name: "Load projects" });
  await button.click();
  // The first alert with text (an empty live region can precede it).
  const alert = page.getByRole("alert").filter({ hasText: /\S/ }).first();
  await alert.waitFor({ timeout: 30_000 });
  console.log(
    JSON.stringify({
      requests,
      answers,
      documentHeaders: documentResponse ? await documentResponse.allHeaders() : {},
      alert: (await alert.innerText()).trim(),
    }),
  );
} finally {
  await browser.close();
}
