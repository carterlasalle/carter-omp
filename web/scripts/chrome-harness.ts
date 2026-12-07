/**
 * Headless-Chrome plumbing shared by the carter-omp lifecycle-card verification scripts
 * (`verify-cards.ts` against mocked status, `verify-live.ts` against a seeded server).
 */
import { constants } from "node:fs";
import * as fs from "node:fs/promises";
import * as path from "node:path";

/** Viewport every verification run starts from. */
export const VIEWPORT = { width: 1280, height: 720, deviceScaleFactor: 1 } as const;

/** Minimal page surface the harness needs (avoids a static puppeteer-core import). */
export type HarnessPage = {
  evaluate: <T>(fn: (...args: never[]) => T, ...args: never[]) => Promise<T>;
  reload: (options?: { waitUntil?: string }) => Promise<unknown>;
};

/**
 * Resolve a Chrome/Chromium binary. Walks the explicit path, PATH lookups, and
 * well-known absolute locations; each candidate is confirmed with fs.stat so a
 * directory or stale entry never wins.
 */
export async function resolveChrome(explicit: string | undefined): Promise<string> {
  const candidates: string[] = [];
  const fromEnv = explicit ?? process.env.PUPPETEER_EXECUTABLE_PATH ?? process.env.CHROME_PATH;
  if (fromEnv) candidates.push(fromEnv);
  for (const name of ["google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "chrome"]) {
    for (const directory of process.env.PATH?.split(path.delimiter) ?? []) {
      const candidate = path.join(directory, name);
      try {
        await fs.access(candidate, constants.X_OK);
        candidates.push(candidate);
        break;
      } catch {
        // not on PATH — try the next directory
      }
    }
  }
  candidates.push(
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  );
  for (const candidate of candidates) {
    try {
      const stat = await fs.stat(candidate);
      if (stat.isFile()) return candidate;
    } catch {
      // not present — try the next candidate
    }
  }
  throw new Error("No Chrome/Chromium found. Pass --chrome <path> or set PUPPETEER_EXECUTABLE_PATH.");
}

/** Persist `theme` the way the console's theme toggle does, then reload so it applies from first paint. */
export async function applyTheme(page: HarnessPage, theme: "dark" | "light"): Promise<void> {
  await page.evaluate((name: string) => {
    localStorage.setItem("omp-carter_omp-theme", name);
    document.documentElement.dataset.theme = name;
    document.documentElement.style.colorScheme = name;
  }, theme as never);
  await page.reload({ waitUntil: "networkidle0" });
}

/** Click the cancel (danger) button of the card whose id contains `cardKey`, answering its confirm with `accept`. */
export async function clickCardCancel(page: HarnessPage, cardKey: string, accept: boolean): Promise<void> {
  await page.evaluate(
    (key: string, answer: boolean) => {
      window.confirm = () => answer;
      const card = Array.from(document.querySelectorAll(".rmp-card")).find((c) =>
        c.querySelector(".rmp-card-id")?.textContent?.includes(key),
      );
      const btn = card?.querySelector("button.danger") as HTMLElement | null;
      btn?.click();
    },
    cardKey as never,
    accept as never,
  );
}
