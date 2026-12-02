import Head from "next/head";
import { useEffect, type ReactElement } from "react";

import { OidcLoginButton } from "../components/identity-and-tenancy/oidc_login";
import { phrase } from "../components/ui/phrases";
import { LANG_PARAM, JOURNEYS, journeyLocales } from "../lib/journeys";

// Front door (CLAUDE.md Law 6): "/" is where a user starts. Each journey is a form here.
export default function Home(): ReactElement {
  const apiBaseUrl = process.env.NEXT_PUBLIC_API_BASE_URL ?? "";
  // FTF-H029-P0: the front door is English; it says so on <html> (and undoes a previous journey's
  // lang=ar / dir=rtl after client-side navigation back to "/").
  useEffect(() => {
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  }, []);
  return (
    <main lang="en" dir="ltr">
      <Head>
        <title>Sovra Factory</title>
      </Head>
      <h1>Sovra Factory</h1>
      <section>
        <h2>Sign in</h2>
        {apiBaseUrl ? (
          <OidcLoginButton apiBaseUrl={apiBaseUrl} />
        ) : (
          <p role="alert">NEXT_PUBLIC_API_BASE_URL is not set, so sign-in cannot reach the API.</p>
        )}
      </section>
      {JOURNEYS.map((j) => (
        <section key={j.slug}>
          <h2>{j.title}</h2>
          <form action={`/${j.slug}`} method="get">
            {j.params.map((p) => (
              <label key={p.name}>
                {p.label}
                <input name={p.name} required />
              </label>
            ))}
            {/* FTF-H029-P0: the journey's language travels in its URL (lang=en|ar), so a deep
                link, a refresh and Back keep it. Each option is written in its own language. A
                journey whose component is English-only offers no choice and says so. */}
            {journeyLocales(j).includes("ar") ? (
              <label>
                {phrase("shellLanguage", "en")} ·{" "}
                <span lang="ar" dir="rtl">
                  {phrase("shellLanguage", "ar")}
                </span>
                <select name={LANG_PARAM} defaultValue="en">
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
                {phrase("shellEnglishOnly", "en")} ·{" "}
                <span lang="ar" dir="rtl">
                  {phrase("shellEnglishOnly", "ar")}
                </span>
              </p>
            )}
            <button type="submit">Open</button>
          </form>
        </section>
      ))}
    </main>
  );
}
