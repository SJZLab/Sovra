import { resolveLocale, type Locale } from "../ui/phrases";

/**
 * FTF-H029-P0-F1: a link from one journey to another keeps the user's language. The target's
 * query is its own parameters plus `lang=ar` when the page is Arabic (English is the default, so
 * nothing is added); the shell resolves an English-only target back to English on its own.
 */
export function journeyHref(
  slug: string,
  params: Record<string, string>,
  locale: Locale | string = "en",
): string {
  const query = new URLSearchParams(params);
  if (resolveLocale(String(locale)) === "ar") query.set("lang", "ar");
  return `/${slug}?${query.toString()}`;
}
