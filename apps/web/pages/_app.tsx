import type { AppProps } from "next/app";
import type { ReactElement } from "react";

// FTF-H029-P0-F1: the design tokens (FINE_TUNING_FACTORY_RELEASE_1.md section 72.1) are the app's
// one global stylesheet. Without this import the live app rendered with browser defaults; only the
// test harnesses injected tokens.css. Nothing else belongs here.
import "../styles/tokens.css";

export default function App({ Component, pageProps }: AppProps): ReactElement {
  return <Component {...pageProps} />;
}
