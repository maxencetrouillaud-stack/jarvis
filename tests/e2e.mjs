// Smoke test interface 0.9.0 (structure façon Claude) dans un vrai navigateur.
//   node tests/e2e.mjs [dossier_captures]
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import assert from "node:assert/strict";
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const shots = process.argv[2];
const py = spawn("python3", ["tests/demo_server.py"], { stdio: ["ignore", "pipe", "inherit"] });
const [port] = await new Promise((res) => py.stdout.once("data", (d) => res(String(d).trim().split(/\s+/))));
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1320, height: 860 } });
const errors = [];
page.on("pageerror", (e) => errors.push(String(e)));
try {
  await page.goto(`http://127.0.0.1:${port}/`);
  await page.getByRole("button", { name: /Nouveau chat/ }).waitFor();
  for (const label of ["Chats", "Projets", "Navigateur", "Pages IA", "Mémoire", "Modèles", "Paramètres"])
    await page.getByText(label, { exact: false }).first().waitFor();
  for (const gone of ["Artefacts", "Images", "Connaissances", "Tableau de bord"])
    assert.equal(await page.getByRole("button", { name: gone, exact: true }).count(), 0, gone);
  await page.getByRole("button", { name: /Mémoire/ }).first().click();
  await page.waitForTimeout(500);
  assert.equal(await page.locator(".sphere-gl").count(), 0);
  if (shots) await page.screenshot({ path: `${shots}/090-interface.png` });
  assert.deepEqual(errors, []);
  console.log("✓ interface 0.9.0 : colonne de gauche, onglets enlevés absents, mémoire en liste");
} finally {
  await browser.close();
  py.kill();
}
