import Head from "next/head";
import { useRouter } from "next/router";
import { useEffect, type ReactElement } from "react";

import { dirFor, phrase, resolveLocale, type Locale } from "../components/ui/phrases";
import { LANG_PARAM, PARAM_LABELS_AR, journeyLocales, type Journey } from "./journeys";

export type JourneyValue = (name: string) => string;

const first = (raw: string | string[] | undefined): string =>
  typeof raw === "string" ? raw : Array.isArray(raw) ? (raw[0] ?? "") : "";

/** A `{name}` placeholder rendered as isolated data (a code token inside a localized sentence). */
function withToken(template: string, token: string): ReactElement {
  const [before, after] = template.split("{name}");
  return (
    <>
      {before}
      <bdi>{token}</bdi>
      {after}
    </>
  );
}

// Shared journey shell: reads the journey's query parameters, refuses to render without the API base
// URL or a required value (shown, never silently defaulted), and mounts the real component.
//
// FTF-H029-P0: the language of the page comes from the optional `lang` query parameter, resolved by
// `resolveLocale` (only "ar" selects Arabic; anything else, or nothing, is English -- the value
// actually rendered, never the raw parameter). It sets <html lang dir>, the shell's own strings come
// from PHRASES, and it is passed to the page as the third `render` argument.
export function JourneyPage({
  journey,
  render,
}: {
  journey: Journey;
  render: (value: JourneyValue, apiBaseUrl: string, locale: Locale) => ReactElement;
}): ReactElement {
  const router = useRouter();
  const apiBaseUrl = process.env.NEXT_PUBLIC_API_BASE_URL ?? "";
  const asked: Locale = router.isReady ? resolveLocale(first(router.query[LANG_PARAM])) : "en";
  // A journey whose component is English-only stays English (and left-to-right): marking English
  // content as Arabic would make screen readers read it in an Arabic voice (WCAG 3.1.1).
  const locale: Locale = journeyLocales(journey).includes(asked) ? asked : "en";
  const dir = dirFor(locale);
  useEffect(() => {
    document.documentElement.lang = locale;
    document.documentElement.dir = dir;
  }, [locale, dir]);
  let body: ReactElement;
  if (!router.isReady) {
    body = <p role="status">{phrase("shellLoading", locale)}</p>;
  } else if (!apiBaseUrl) {
    body = (
      <p role="alert">{withToken(phrase("shellApiUnset", locale), "NEXT_PUBLIC_API_BASE_URL")}</p>
    );
  } else {
    const values = new Map<string, string>();
    const missing: string[] = [];
    for (const p of journey.params) {
      const v = first(router.query[p.name]);
      values.set(p.name, v);
      if (!v) missing.push(locale === "ar" ? (PARAM_LABELS_AR[p.name] ?? p.label) : p.label);
    }
    const value: JourneyValue = (name) => values.get(name) ?? "";
    body =
      missing.length > 0 ? (
        <p role="alert">
          {phrase("shellMissing", locale, {
            fields: missing.join(locale === "ar" ? "، " : ", "),
          })}{" "}
          <a href={`/?${LANG_PARAM}=${locale}`}>{phrase("shellStartAgain", locale)}</a>.
        </p>
      ) : (
        render(value, apiBaseUrl, locale)
      );
  }
  return (
    <main lang={locale} dir={dir}>
      <Head>
        <title>{`${locale === "ar" ? journey.titleAr : journey.title} · Sovra Factory`}</title>
      </Head>
      {body}
    </main>
  );
}
