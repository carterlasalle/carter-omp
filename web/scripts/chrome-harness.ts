/**
 * Headless-Chrome plumbing shared by the carter_omp lifecycle-card verification scripts
 * (`verify-cards.ts` against mocked status, `verify-live.ts` against a seeded server).
 */
import { constants } from "node:fs";
import * as fs from "node:fs/promises";
import * as path from "node:path";
import type { Page } from "puppeteer-core";

// Optional browser driver: a static value import would make routine Yarn
// commands require it, so the specifier stays a runtime constant resolved
// only when a verification run actually launches Chrome.
const PUPPETEER_MODULE: string = "puppeteer-core";

export async function loadPuppeteer() {
  try {
    return (await import(PUPPETEER_MODULE)).default;
  } catch (error) {
    throw new Error('This verifier requires the optional "puppeteer-core" dependency. Install it to run this script.', { cause: error });
  }
}

/** Viewport every verification run starts from. */
export const VIEWPORT = { width: 1280, height: 720, deviceScaleFactor: 1 } as const;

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

/** Background and luminance fallbacks for contrast measurement under one theme. */
export interface ContrastPalette {
  fallbackBg: string;
  fallbackLuminance: number;
}

export const DARK_PALETTE: ContrastPalette = { fallbackBg: "lab(15 0 0)", fallbackLuminance: 0 };
export const LIGHT_PALETTE: ContrastPalette = { fallbackBg: "lab(100 0 0)", fallbackLuminance: 1.0 };

/**
 * Contrast of card text (meta/label/error, >= 4.5) and pills (>= 3.0) against their effective
 * backgrounds, plus per-kind samples for diagnostics. Runs in the page through page.evaluate, so it
 * must stay self-contained (no closure over `fs`, `path`, or module state beyond its argument).
 */
export function measureCardContrast(palette: ContrastPalette) {
  const getLuminance = (str: string): number => {
    const s = str.trim().toLowerCase();
    if (s.startsWith("lab")) {
      const m = s.match(/lab\(([\d.]+)\s+([\d.-]+)\s+([\d.-]+)/);
      if (m) {
        const L = parseFloat(m[1]);
        return L > 8 ? Math.pow((L + 16) / 116, 3) : L / 903.3;
      }
    }
    const mRgb = s.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
    if (mRgb) {
      const r = parseInt(mRgb[1]),
        g = parseInt(mRgb[2]),
        b = parseInt(mRgb[3]);
      const a = [r, g, b].map(v => {
        v /= 255;
        return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
      });
      return a[0] * 0.2126 + a[1] * 0.7152 + a[2] * 0.0722;
    }
    return palette.fallbackLuminance;
  };

  const getContrast = (c1: string, c2: string): number => {
    const lum1 = getLuminance(c1);
    const lum2 = getLuminance(c2);
    return (Math.max(lum1, lum2) + 0.05) / (Math.min(lum1, lum2) + 0.05);
  };

  const getBgColor = (el: Element): string => {
    let cur: Element | null = el;
    while (cur) {
      const bg = window.getComputedStyle(cur).backgroundColor;
      if (bg && bg !== "transparent" && !bg.includes("rgba(0, 0, 0, 0)")) {
        return bg;
      }
      cur = cur.parentElement;
    }
    return palette.fallbackBg;
  };

  const ratioOf = (el: Element): number => getContrast(window.getComputedStyle(el).color, getBgColor(el));

  const sample = (selector: string) => {
    const el = document.querySelector(selector);
    if (!el) return null;
    const fg = window.getComputedStyle(el).color;
    const bg = getBgColor(el);
    return {
      tag: el.tagName,
      class: el.className,
      text: el.textContent?.trim()?.slice(0, 30),
      fgStr: fg,
      bgStr: bg,
      ratio: getContrast(fg, bg),
    };
  };

  const textElements = Array.from(document.querySelectorAll(".rmp-card-meta, .rmp-step-label, .rmp-card-error"));
  const pillElements = Array.from(document.querySelectorAll(".pill"));
  return {
    textContrastOk: textElements.every(el => ratioOf(el) >= 4.5),
    pillContrastOk: pillElements.every(el => ratioOf(el) >= 3.0),
    samples: {
      meta: sample(".rmp-card-meta"),
      label: sample(".rmp-step-label"),
      error: sample(".rmp-card-error"),
      pill: sample(".pill"),
    },
  };
}

/** Persist `theme` the way the console's theme toggle does, then reload so it applies from first paint. */
export async function applyTheme(page: Page, theme: "dark" | "light"): Promise<void> {
  await page.evaluate(name => {
    localStorage.setItem("omp-carter_omp-theme", name);
    document.documentElement.dataset.theme = name;
    document.documentElement.style.colorScheme = name;
  }, theme);
  await page.reload({ waitUntil: "networkidle0" });
}

/** Click the cancel (danger) button of the card whose id contains `cardKey`, answering its confirm with `accept`. */
export async function clickCardCancel(page: Page, cardKey: string, accept: boolean): Promise<void> {
  await page.evaluate(
    (key, answer) => {
      window.confirm = () => answer;
      const card = Array.from(document.querySelectorAll(".rmp-card")).find(c =>
        c.querySelector(".rmp-card-id")?.textContent?.includes(key),
      );
      const btn = card?.querySelector("button.danger") as HTMLElement | null;
      btn?.click();
    },
    cardKey,
    accept,
  );
}
