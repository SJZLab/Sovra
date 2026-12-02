import { Head, Html, Main, NextScript } from "next/document";
import type { ReactElement } from "react";

// FTF-H029-P0-F1: the pre-rendered HTML says its language before any script runs. Pages are
// English until a journey's `lang` says otherwise; JourneyPage then sets <html lang dir> itself.
export default function Document(): ReactElement {
  return (
    <Html lang="en" dir="ltr">
      <Head />
      <body>
        <Main />
        <NextScript />
      </body>
    </Html>
  );
}
