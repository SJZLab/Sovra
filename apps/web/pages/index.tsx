import Head from "next/head";
import { useRouter } from "next/router";
import { useEffect, type ReactElement } from "react";

import { OidcLoginButton } from "../components/identity-and-tenancy/oidc_login";
import { Button, Field, dirFor, phrase, resolveLocale } from "../components/ui";
import type { Locale } from "../components/ui/phrases";
import {
  JOURNEYS,
  LANG_PARAM,
  PARAM_LABELS_AR,
  journeyLocales,
  type Journey,
} from "../lib/journeys";

const first = (raw: string | string[] | undefined): string =>
  typeof raw === "string" ? raw : Array.isArray(raw) ? (raw[0] ?? "") : "";

// A `{name}` placeholder rendered as isolated data (a code token inside a localized sentence).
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

// FTF-WEB-LOCALE: the title and field labels of a journey in the door's language. A journey whose
// component is English-only keeps its English title, marked as such, so a screen reader does not
// read English words in an Arabic voice.
function JourneyForm({ journey: j, locale }: { journey: Journey; locale: Locale }): ReactElement {
  const bilingual = journeyLocales(j).includes("ar");
  const title = locale === "ar" && bilingual ? j.titleAr : j.title;
  const titleLang = locale === "ar" && bilingual ? "ar" : "en";
  return (
    <section>
      <h2 lang={titleLang} dir={dirFor(titleLang)}>
        {title}
      </h2>
      <form action={`/${j.slug}`} method="get" lang={locale} dir={dirFor(locale)}>
        {j.params.map((p) => (
          <Field
            key={p.name}
            id={`${j.slug}-${p.name}`}
            name={p.name}
            label={locale === "ar" ? (PARAM_LABELS_AR[p.name] ?? p.label) : p.label}
            requirement="required"
            required
            locale={locale}
          />
        ))}
        {/* FTF-H029-P0: the journey's language travels in its URL (lang=en|ar), so a deep link, a
            refresh and Back keep it. Each option is written in its own language; the door's own
            language is the default. A journey whose component is English-only offers no choice
            and says so. */}
        {bilingual ? (
          <label>
            <span lang="en" dir="ltr">
              {phrase("shellLanguage", "en")}
            </span>{" "}
            ·{" "}
            <span lang="ar" dir="rtl">
              {phrase("shellLanguage", "ar")}
            </span>
            <select name={LANG_PARAM} defaultValue={locale} key={locale}>
              <option value="en" lang="en">
                English
              </option>
              <option value="ar" lang="ar">
                العربية
              </option>
            </select>
          </label>
        ) : (
          <p data-testid={`english-only-${j.slug}`}>
            <span lang="en" dir="ltr">
              {phrase("shellEnglishOnly", "en")}
            </span>{" "}
            ·{" "}
            <span lang="ar" dir="rtl">
              {phrase("shellEnglishOnly", "ar")}
            </span>
          </p>
        )}
        <Button type="submit" variant="primary">
          {phrase("shellOpen", locale)}
        </Button>
      </form>
    </section>
  );
}

// Front door (CLAUDE.md Law 6): "/" is where a user starts. Each journey is a form here.
// FTF-WEB-LOCALE: the door itself is bilingual. Its language is the same `lang` parameter the
// journeys read (only "ar" selects Arabic), it sets <html lang dir>, and the two language links
// below the title keep a deep link, a refresh and Back on the chosen language.
export default function Home(): ReactElement {
  const router = useRouter();
  const apiBaseUrl = process.env.NEXT_PUBLIC_API_BASE_URL ?? "";
  const locale: Locale = router.isReady ? resolveLocale(first(router.query[LANG_PARAM])) : "en";
  const dir = dirFor(locale);
  useEffect(() => {
    document.documentElement.lang = locale;
    document.documentElement.dir = dir;
  }, [locale, dir]);
  return (
    <main lang={locale} dir={dir}>
      <Head>
        <title>Sovra Factory</title>
      </Head>
      <h1>Sovra Factory</h1>
      <nav aria-label={phrase("shellLanguage", locale)}>
        <a
          href={`/?${LANG_PARAM}=en`}
          lang="en"
          dir="ltr"
          aria-current={locale === "en" ? "page" : undefined}
        >
          English
        </a>{" "}
        <a
          href={`/?${LANG_PARAM}=ar`}
          lang="ar"
          dir="rtl"
          aria-current={locale === "ar" ? "page" : undefined}
        >
          العربية
        </a>
      </nav>
      <section>
        <h2>{phrase("shellSignIn", locale)}</h2>
        {apiBaseUrl ? (
          <OidcLoginButton apiBaseUrl={apiBaseUrl} locale={locale} />
        ) : (
          <p role="alert" dir={dir}>
            {withToken(phrase("shellDoorApiUnset", locale), "NEXT_PUBLIC_API_BASE_URL")}
          </p>
        )}
      </section>
      {JOURNEYS.map((j) => (
        <JourneyForm key={j.slug} journey={j} locale={locale} />
      ))}
    </main>
  );
}
