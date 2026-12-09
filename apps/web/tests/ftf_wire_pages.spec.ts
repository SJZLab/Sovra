// @vitest-environment jsdom
//
// Wiring: the front door "/" and every journey page that mounts a certified UI component.
// Each case walks the whole path a user takes: it renders the real "/" page, fills the journey's form
// by its visible labels, builds the page's query ONLY from what the form submits (names, method GET),
// renders the real journey page with that query and checks, with only `fetch` and the Next router
// stubbed, that
//   - the page title and the component's own element are rendered,
//   - the component sends exactly the expected requests (full URLs, no extras), and
//   - nothing is hardcoded: two different value sets and two different API hosts are run.
// Faults this reddens: a placeholder for the component, a journey slug or label or parameter name
// changed, a swapped or dropped value, a hardcoded host or value, a wrong or extra route, a form
// whose method, input name or submit button is wrong, a journey missing from "/".
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { JOURNEYS, LANG_PARAM, PARAM_LABELS_AR, journeyLocales } from "../lib/journeys";
import Home from "../pages/index";

type Query = Record<string, string | string[] | undefined>;
const router = vi.hoisted(() => ({ isReady: true, query: {} as Query }));

vi.mock("next/router", () => ({ useRouter: () => router }));
vi.mock("next/head", () => ({
  default: ({ children }: { children?: unknown }) =>
    createElement("div", { "data-testid": "head" }, children as never),
}));

const SETS = [
  {
    host: "http://api-a.test.invalid:8123",
    v: {
      organizationId: "aaaaaaaa-0000-4000-8000-000000000001",
      projectId: "bbbbbbbb-0000-4000-8000-000000000002",
      manifestId: "cccccccc-0000-4000-8000-000000000003",
      datasetId: "dddddddd-0000-4000-8000-000000000004",
      suiteId: "eeeeeeee-0000-4000-8000-000000000005",
      connectionId: "ffffffff-0000-4000-8000-000000000006",
      modelVersionId: "abababab-0000-4000-8000-000000000007",
      modelName: "model-x",
      securityProfile: "strict",
    } as Record<string, string>,
  },
  {
    host: "http://api-b.test.invalid:9911",
    v: {
      organizationId: "a1a1a1a1-1111-4111-8111-111111111111",
      projectId: "b2b2b2b2-2222-4222-8222-222222222222",
      manifestId: "c3c3c3c3-3333-4333-8333-333333333333",
      datasetId: "d4d4d4d4-4444-4444-8444-444444444444",
      suiteId: "e5e5e5e5-5555-4555-8555-555555555555",
      connectionId: "f6f6f6f6-6666-4666-8666-666666666666",
      modelVersionId: "a7a7a7a7-7777-4777-8777-777777777777",
      modelName: "model-y",
      securityProfile: "standard",
    } as Record<string, string>,
  },
];

type Case = {
  slug: string;
  title: string;
  params: Array<[string, string]>; // [query name, visible label], exactly as the front door shows
  mount: () => HTMLElement; // the component's own rendered element
  trigger?: () => void; // control the user uses to send the first request, when not made on mount
  urls: (v: Record<string, string>) => string[]; // exact request paths (with query string)
};

const org = (v: Record<string, string>) => `/api/v1/organizations/${v.organizationId}`;
const proj = (v: Record<string, string>) => `${org(v)}/projects/${v.projectId}`;
const ORG_PROJECT: Array<[string, string]> = [
  ["organizationId", "Organization ID"],
  ["projectId", "Project ID"],
];

const CASES: Case[] = [
  {
    slug: "artifact-mapping",
    title: "Map a model to a trainable artifact",
    params: [
      ["organizationId", "Organization ID"],
      ["connectionId", "Connection ID"],
      ["modelName", "Model name"],
    ],
    mount: () => screen.getByTestId("model-to-artifact-mapping-ui"),
    trigger: () => fireEvent.click(screen.getByTestId("load-mapping-button")),
    urls: (v) => [
      `${org(v)}/connections/litellm/${v.connectionId}/models/${v.modelName}/training-artifact`,
    ],
  },
  {
    slug: "requirements",
    title: "Project requirements",
    params: [...ORG_PROJECT, ["securityProfile", "Security profile"]],
    mount: () => screen.getByTestId("requirements-panel"),
    urls: (v) => [`${proj(v)}/requirements`, `${proj(v)}/budget-policy`],
  },
  {
    slug: "manifest-review",
    title: "Manifest review",
    params: [...ORG_PROJECT, ["manifestId", "Manifest ID"]],
    mount: () => screen.getByTestId("manifest-review-ui"),
    urls: (v) => [
      `${proj(v)}/manifests/${v.manifestId}`,
      `${proj(v)}/manifests/${v.manifestId}/evidence`,
    ],
  },
  {
    slug: "mandate-editor",
    title: "Mandate editor",
    params: [...ORG_PROJECT, ["manifestId", "Manifest ID"]],
    mount: () => screen.getByTestId("mandate-editor-ui"),
    urls: (v) => [`${proj(v)}/manifests/${v.manifestId}`, `${proj(v)}/requirements`],
  },
  {
    slug: "dataset-source",
    title: "Dataset source and purpose authorization",
    params: ORG_PROJECT,
    mount: () => screen.getByTestId("dataset-source-selector"),
    urls: (v) => [`${proj(v)}/dataset-sources`],
  },
  {
    slug: "dataset-issues",
    title: "Dataset issue resolution",
    params: [...ORG_PROJECT, ["datasetId", "Dataset ID"]],
    mount: () => screen.getByRole("region", { name: "Dataset issue resolution" }),
    // (the button's name in either language: FTF-0516-F1)
    trigger: () =>
      fireEvent.click(
        screen.getByRole("button", { name: /^(Load quality report|تحميل تقرير الجودة)$/ }),
      ),
    urls: (v) => [
      `${proj(v)}/datasets/${v.datasetId}/quality-report`,
      `${proj(v)}/datasets/${v.datasetId}/issues?limit=50`,
      `${proj(v)}/datasets/${v.datasetId}/issue-resolutions?limit=50`,
    ],
  },
  {
    // FTF-0520-P1: the dataset report reads the dataset, quality and mapping on mount; lineage,
    // split and review scans follow only once the dataset itself has answered.
    slug: "dataset-report",
    title: "Dataset report",
    params: [...ORG_PROJECT, ["datasetId", "Dataset ID"]],
    mount: () => screen.getByTestId("dataset-report"),
    urls: (v) => [
      `${proj(v)}/datasets/${v.datasetId}`,
      `${proj(v)}/datasets/${v.datasetId}/quality-report`,
      `${proj(v)}/datasets/${v.datasetId}/mappings?limit=200`,
    ],
  },
  {
    // FTF-0520-P2: the review screen looks for the dataset's queue and reads the caller's own role
    // (FTF-0520-P2a, render-only) on mount.
    slug: "dataset-review",
    title: "Dataset review (Argilla)",
    params: [...ORG_PROJECT, ["datasetId", "Dataset ID"]],
    mount: () => screen.getByTestId("dataset-review"),
    urls: (v) => [`${proj(v)}/reviews?limit=200`, `${proj(v)}/my-role`],
  },
  {
    // FTF-H011-P4: the mapping wizard lists the dataset's saved versions on mount.
    slug: "dataset-mapping",
    title: "Dataset preview, field mapping and approval",
    params: [...ORG_PROJECT, ["datasetId", "Dataset ID"]],
    mount: () => screen.getByTestId("dataset-mapping-wizard"),
    urls: (v) => [`${proj(v)}/datasets/${v.datasetId}/mappings?limit=200`],
  },
  {
    slug: "evaluation-cases",
    title: "Evaluation case editor and import",
    params: [...ORG_PROJECT, ["suiteId", "Suite ID"]],
    mount: () => screen.getByRole("region", { name: "Evaluation cases" }),
    trigger: () => fireEvent.click(screen.getByTestId("load-cases-button")),
    urls: (v) => [`${proj(v)}/evaluation-suites/${v.suiteId}/cases`],
  },
  {
    // FTF-0603 UI round 2: the first request is the suite record; its cases are read only after it.
    slug: "suite-validation",
    title: "Evaluation suite validation and locking",
    params: [...ORG_PROJECT, ["suiteId", "Suite ID"]],
    mount: () => screen.getByTestId("suite-lock-load-button"),
    trigger: () => fireEvent.click(screen.getByTestId("suite-lock-load-button")),
    urls: (v) => [`${proj(v)}/evaluation-suites/${v.suiteId}`],
  },
  {
    // FTF-H010-P6: the panel loads the FTF-1001 item and the FTF-H010-P4 roles and actions on mount.
    slug: "model-version",
    title: "Model version: lineage, roles and actions",
    params: [...ORG_PROJECT, ["modelVersionId", "Model version ID"]],
    mount: () => screen.getByTestId("model-version-panel"),
    urls: (v) => [
      `${proj(v)}/model-versions/${v.modelVersionId}`,
      `${proj(v)}/model-versions/${v.modelVersionId}/roles`,
      `${proj(v)}/model-versions/${v.modelVersionId}/actions`,
    ],
  },
  {
    slug: "github-repositories",
    title: "GitHub repositories",
    params: ORG_PROJECT,
    mount: () => screen.getByTestId("github-repository-selector"),
    trigger: () => {
      fireEvent.change(screen.getByTestId("github-credential-input"), {
        target: { value: "ghp_pagewiring" },
      });
      fireEvent.click(screen.getByTestId("github-load-repositories-button"));
    },
    urls: (v) => [`${proj(v)}/target-connections/github-repositories`],
  },
];

beforeEach(() => {
  router.isReady = true;
  router.query = {};
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise(() => {})),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const fetchMock = () => fetch as unknown as ReturnType<typeof vi.fn>;
const requested = () => fetchMock().mock.calls.map((call) => String((call as unknown[])[0]));
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

// FTF-H029-P0 declared gaps (journeys.ts `locales: ["en"]`), pinned here so they cannot be
// forgotten: the shell keeps them English and left-to-right whatever `lang` asks for.
// None remain: dataset-upload became bilingual in FTF-0501-F1, dataset-issues in FTF-0516-F1.
// The shell's English-only rule is pinned below on a synthetic journey declared locales ["en"].
const ENGLISH_ONLY = new Set<string>([]);

// Render "/" and submit one journey's form the way a browser does: fill each input by its visible
// label, then read the query string from what the form would actually send.
function submitFrontDoor(c: Case, values: Record<string, string>, lang?: "en" | "ar"): Query {
  const { container } = render(createElement(Home));
  const form = container.querySelector(`form[action="/${c.slug}"]`) as HTMLFormElement | null;
  expect(form, `front door has no form for /${c.slug}`).toBeTruthy();
  const f = form as HTMLFormElement;
  expect(f.method, `/${c.slug}: form method`).toBe("get");
  expect(f.querySelector('button[type="submit"]'), `/${c.slug}: no submit button`).toBeTruthy();
  expect(f.querySelectorAll("input").length, `/${c.slug}: input count`).toBe(c.params.length);
  for (const [name, label] of c.params) {
    // FTF-WEB-LOCALE: the door renders each field with the UX01 Field, which always marks a
    // required field in its label, so the visible label is "<label> (required)".
    const input = within(f).getByLabelText(`${label} (required)`) as HTMLInputElement;
    expect(input.name, `/${c.slug}: input named for "${label}"`).toBe(name);
    expect(input.required, `/${c.slug}: "${label}" must be required`).toBe(true);
    fireEvent.change(input, { target: { value: values[name] } });
  }
  // FTF-H029-P0: the form's language select, found by its visible label, named `lang` -- or, for
  // an English-only journey, no select and a bilingual "English only" notice.
  if (ENGLISH_ONLY.has(c.slug)) {
    expect(within(f).queryByLabelText(/Language/), `/${c.slug}: no language choice`).toBeNull();
    const notice = within(f).getByTestId(`english-only-${c.slug}`);
    expect(notice.textContent).toContain("This page is available in English only.");
    expect(notice.querySelector('span[lang="ar"][dir="rtl"]')?.textContent).toBe(
      "هذه الصفحة متاحة باللغة الإنجليزية فقط.",
    );
  } else {
    const select = within(f).getByLabelText(/Language/) as HTMLSelectElement;
    expect(select.tagName, `/${c.slug}: language control`).toBe("SELECT");
    expect(select.name, `/${c.slug}: language control name`).toBe(LANG_PARAM);
    expect(Array.from(select.options).map((o) => [o.value, o.lang])).toEqual([
      ["en", "en"],
      ["ar", "ar"],
    ]);
    expect(select.labels?.[0]?.querySelector('span[lang="ar"][dir="rtl"]')?.textContent).toBe(
      "اللغة",
    );
    if (lang) fireEvent.change(select, { target: { value: lang } });
  }
  const query: Query = {};
  new FormData(f).forEach((value, key) => {
    query[key] = String(value);
  });
  cleanup();
  return query;
}

async function openPage(slug: string) {
  const mod = await import(`../pages/${slug}.tsx`);
  return render(createElement(mod.default));
}

for (const c of CASES) {
  for (const set of SETS) {
    test(`[WIRE-PAGE] ${c.slug}: "/" form to page to exact requests (${new URL(set.host).port})`, async () => {
      vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
      router.query = submitFrontDoor(c, set.v);
      const bilingual = !ENGLISH_ONLY.has(c.slug);
      expect(Object.keys(router.query).sort()).toEqual(
        [...c.params.map(([name]) => name), ...(bilingual ? [LANG_PARAM] : [])].sort(),
      );
      if (bilingual) expect(router.query[LANG_PARAM], `${c.slug}: default language`).toBe("en");

      await openPage(c.slug);
      expect(screen.getByTestId("head").textContent, `${c.slug}: page title`).toBe(
        `${c.title} · Sovra Factory`,
      );
      expect(c.mount(), `${c.slug}: component not rendered`).toBeTruthy();
      c.trigger?.();

      const expected = c.urls(set.v).map((path) => `${set.host}${path}`);
      await waitFor(() =>
        expect(fetchMock().mock.calls.length).toBeGreaterThanOrEqual(expected.length),
      );
      await settle();
      expect(requested().sort(), `${c.slug}: requests`).toEqual([...expected].sort());
    });
  }
}

test("[WIRE-PAGE] requirements shows the security profile it was given", async () => {
  const c = CASES[1] as Case;
  for (const set of SETS) {
    vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
    router.query = submitFrontDoor(c, set.v);
    await openPage(c.slug);
    expect(screen.getByTestId("security-profile-value").textContent).toBe(set.v.securityProfile);
    cleanup();
  }
});

test("[WIRE-FRONT-DOOR] the registry pins every journey's slug, label and parameter list", () => {
  for (const c of CASES) {
    const j = JOURNEYS.find((journey) => journey.slug === c.slug);
    expect(j, `no journey ${c.slug}`).toBeTruthy();
    expect(j?.title).toBe(c.title);
    expect(j?.params.map((p) => [p.name, p.label])).toEqual(c.params);
  }
});

test("[WIRE-FRONT-DOOR] / offers a form with every parameter for every journey", () => {
  const { container } = render(createElement(Home));
  for (const j of JOURNEYS) {
    const form = container.querySelector(`form[action="/${j.slug}"]`) as HTMLFormElement | null;
    expect(form, `front door has no form for /${j.slug}`).toBeTruthy();
    expect((form as HTMLFormElement).method).toBe("get");
    expect((form as HTMLFormElement).querySelector('button[type="submit"]')).toBeTruthy();
    for (const p of j.params) {
      const input = within(form as HTMLElement).getByLabelText(
        `${p.label} (required)`,
      ) as HTMLInputElement;
      expect(input.name, `/${j.slug}: ${p.label}`).toBe(p.name);
    }
  }
});

test("[WIRE-SHELL] a missing journey value is shown, never defaulted, and nothing is requested", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.query = {
    organizationId: set.v.organizationId,
    projectId: set.v.projectId,
  };
  await openPage("dataset-issues");
  expect(screen.getByRole("alert").textContent).toContain("Missing Dataset ID");
  await settle();
  expect(fetchMock()).not.toHaveBeenCalled();
});

test("[WIRE-SHELL] an unset NEXT_PUBLIC_API_BASE_URL is shown and nothing is requested", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", "");
  router.query = { organizationId: set.v.organizationId, projectId: set.v.projectId };
  await openPage("dataset-source");
  expect(screen.getByRole("alert").textContent).toContain("NEXT_PUBLIC_API_BASE_URL");
  await settle();
  expect(fetchMock()).not.toHaveBeenCalled();
});

test("[WIRE-SHELL] before the router is ready the page loads and requests nothing", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.isReady = false;
  router.query = { organizationId: set.v.organizationId, projectId: set.v.projectId };
  await openPage("dataset-source");
  expect(screen.getByText("Loading…")).toBeTruthy();
  await settle();
  expect(fetchMock()).not.toHaveBeenCalled();
});

test("[WIRE-SHELL] a repeated query key uses its first value", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.query = {
    organizationId: [set.v.organizationId!, "ffffffff-9999-4999-8999-999999999999"],
    projectId: [set.v.projectId!, "ffffffff-8888-4888-8888-888888888888"],
  };
  await openPage("dataset-source");
  await waitFor(() => expect(fetchMock().mock.calls.length).toBe(1));
  expect(requested()).toEqual([`${set.host}${proj(set.v)}/dataset-sources`]);
});

// ---- FTF-H029-P0: the journey's language, chosen on "/", carried by the URL ----------------------

const ARABIC = /[\u0600-\u06FF]/;

for (const c of CASES) {
  test(`[WIRE-LANG] ${c.slug}: "/" with Arabic selected -> the page renders in Arabic, right to left, same requests`, async () => {
    const set = SETS[0]!;
    vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
    const englishOnly = ENGLISH_ONLY.has(c.slug);
    // An English-only journey offers no choice on "/"; a hand-made deep link may still ask for ar.
    router.query = englishOnly
      ? { ...submitFrontDoor(c, set.v), [LANG_PARAM]: "ar" }
      : submitFrontDoor(c, set.v, "ar");
    expect(router.query[LANG_PARAM]).toBe("ar");
    const want = englishOnly ? { lang: "en", dir: "ltr" } : { lang: "ar", dir: "rtl" };
    const { container } = await openPage(c.slug);
    expect(document.documentElement.lang, c.slug).toBe(want.lang);
    expect(document.documentElement.dir, c.slug).toBe(want.dir);
    // (found by the page's <main>: a component's own accessible name is Arabic now)
    const main = container.querySelector("main")!;
    expect(main.getAttribute("lang"), c.slug).toBe(want.lang);
    expect(main.getAttribute("dir"), c.slug).toBe(want.dir);
    // The shell itself prints nothing here: Arabic text means the component got the locale.
    expect(ARABIC.test(main.textContent ?? ""), c.slug).toBe(!englishOnly);
    c.trigger?.();
    const expected = c.urls(set.v).map((path) => `${set.host}${path}`);
    await waitFor(() =>
      expect(fetchMock().mock.calls.length).toBeGreaterThanOrEqual(expected.length),
    );
    await settle();
    expect(requested().sort(), `${c.slug}: requests`).toEqual([...expected].sort());
  });
}

const sample = (name: string, i: number): string =>
  name === "modelName"
    ? "model-x"
    : name === "securityProfile"
      ? "strict"
      : `0000000${i}-0000-4000-8000-00000000000${i}`.slice(-36);

test("[WIRE-LANG] every journey page forwards lang=ar to its component (Arabic, rtl), except the declared gap", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", SETS[0]!.host);
  for (const j of JOURNEYS) {
    router.query = Object.fromEntries([
      ...j.params.map((p, i) => [p.name, sample(p.name, i + 1)]),
      [LANG_PARAM, "ar"],
    ]);
    const { container } = await openPage(j.slug);
    const main = container.querySelector("main")!;
    const englishOnly = ENGLISH_ONLY.has(j.slug);
    expect(main.getAttribute("lang"), j.slug).toBe(englishOnly ? "en" : "ar");
    expect(main.getAttribute("dir"), j.slug).toBe(englishOnly ? "ltr" : "rtl");
    expect(document.documentElement.lang, j.slug).toBe(englishOnly ? "en" : "ar");
    expect(document.documentElement.dir, j.slug).toBe(englishOnly ? "ltr" : "rtl");
    expect(ARABIC.test(main.textContent ?? ""), j.slug).toBe(!englishOnly);
    cleanup();
  }
});

test("[WIRE-LANG] only lang=ar selects Arabic: missing, other, wrong-case values and a repeated key's first value", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  for (const [lang, expected] of [
    [undefined, "en"],
    ["en", "en"],
    ["fr", "en"],
    ["AR", "en"],
    [" ar", "en"],
    ["ar-SA", "en"],
    ["arabic", "en"],
    ["", "en"],
    [["ar", "en"], "ar"],
    [["en", "ar"], "en"],
  ] as Array<[string | string[] | undefined, string]>) {
    router.query = { organizationId: set.v.organizationId, projectId: set.v.projectId, lang };
    const { container } = await openPage("dataset-source");
    expect(container.querySelector("main")!.getAttribute("lang"), String(lang)).toBe(expected);
    expect(document.documentElement.lang, String(lang)).toBe(expected);
    expect(document.documentElement.dir, String(lang)).toBe(expected === "ar" ? "rtl" : "ltr");
    cleanup();
  }
});

test("[WIRE-LANG] the shell's own messages are Arabic under lang=ar (missing values, unset API URL, loading)", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.query = { organizationId: set.v.organizationId, projectId: set.v.projectId, lang: "ar" };
  await openPage("dataset-report");
  const alert = screen.getByRole("alert");
  expect(alert.textContent).toContain("قيم ناقصة: معرّف مجموعة البيانات.");
  expect(within(alert).getByRole("link").textContent).toBe("ابدأ من جديد");
  await settle();
  expect(fetchMock()).not.toHaveBeenCalled();
  cleanup();
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", "");
  await openPage("dataset-source");
  const unset = screen.getByRole("alert");
  expect(unset.textContent).toContain("لم يُضبط");
  expect(unset.querySelector("bdi")?.textContent).toBe("NEXT_PUBLIC_API_BASE_URL");
  cleanup();
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.isReady = false;
  await openPage("dataset-source");
  // before the router is ready the language is not known yet: English, and nothing requested
  expect(screen.getByRole("status").textContent).toBe("Loading…");
  await settle();
  expect(fetchMock()).not.toHaveBeenCalled();
});

test("[WIRE-LANG] every journey parameter has an Arabic label for the shell", () => {
  for (const j of JOURNEYS)
    for (const p of j.params)
      expect(PARAM_LABELS_AR[p.name]?.trim(), `${j.slug}: ${p.name}`).toBeTruthy();
});

test("[WIRE-LANG] the front door is English on <html>, also after an Arabic journey", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", SETS[0]!.host);
  router.query = { ...SETS[0]!.v, lang: "ar" };
  await openPage("dataset-source");
  expect(document.documentElement.lang).toBe("ar");
  cleanup();
  // The real router has no `lang` at "/" after navigating back (FTF-WEB-LOCALE: the door reads it).
  router.query = {};
  render(createElement(Home));
  expect(document.documentElement.lang).toBe("en");
  expect(document.documentElement.dir).toBe("ltr");
});

test("[WIRE-LANG] no journey is declared English-only any more (FTF-0501-F1, FTF-0516-F1)", () => {
  expect(
    JOURNEYS.filter((j) => !journeyLocales(j).includes("ar"))
      .map((j) => j.slug)
      .sort(),
  ).toEqual([...ENGLISH_ONLY].sort());
  for (const j of JOURNEYS) expect(journeyLocales(j)).toContain("en");
});

test("[WIRE-LANG] the real Next.js transition: not ready (English) then ready with lang=ar updates <html> and <main>", async () => {
  const set = SETS[0]!;
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", set.host);
  router.isReady = false;
  router.query = { organizationId: set.v.organizationId, projectId: set.v.projectId, lang: "ar" };
  const mod = await import("../pages/dataset-source");
  const view = render(createElement(mod.default));
  expect(document.documentElement.lang).toBe("en");
  expect(document.documentElement.dir).toBe("ltr");
  router.isReady = true;
  view.rerender(createElement(mod.default));
  await waitFor(() => expect(document.documentElement.lang).toBe("ar"));
  expect(document.documentElement.dir).toBe("rtl");
  expect(view.container.querySelector("main")!.getAttribute("lang")).toBe("ar");
});

test("[WIRE-LANG] several missing values are joined with the Arabic comma under lang=ar", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", SETS[0]!.host);
  router.query = { organizationId: SETS[0]!.v.organizationId, lang: "ar" };
  await openPage("dataset-report");
  expect(screen.getByRole("alert").textContent).toContain(
    "قيم ناقصة: معرّف المشروع، معرّف مجموعة البيانات.",
  );
});

test("[WIRE-LANG] the front door's own <main> says English", () => {
  const { container } = render(createElement(Home));
  expect(container.querySelector("main")!.getAttribute("lang")).toBe("en");
  expect(container.querySelector("main")!.getAttribute("dir")).toBe("ltr");
});

test("[WIRE-LANG] the shell still keeps a journey declared English-only in English and left-to-right under lang=ar (synthetic journey)", async () => {
  // No real journey is English-only any more (FTF-0501-F1, FTF-0516-F1); the shell's rule for one
  // declared `locales: ["en"]` is pinned on a synthetic journey whose component would turn Arabic.
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", SETS[0]!.host);
  const { JourneyPage } = await import("../lib/JourneyPage");
  const base = JOURNEYS.find((x) => x.slug === "dataset-report")!;
  router.query = Object.fromEntries([
    ...base.params.map((p, i) => [p.name, sample(p.name, i + 1)]),
    [LANG_PARAM, "ar"],
  ]);
  for (const locales of [["en"], undefined] as const) {
    const journey = { ...base, locales: locales as ["en"] | undefined };
    const { container } = render(
      createElement(JourneyPage, {
        journey,
        render: (_v: unknown, _api: string, locale: string) =>
          createElement(
            "p",
            { "data-testid": "child", dir: locale === "ar" ? "rtl" : "ltr" },
            locale,
          ),
      }),
    );
    const main = container.querySelector("main")!;
    if (locales) {
      expect(main.getAttribute("lang")).toBe("en");
      expect(main.getAttribute("dir")).toBe("ltr");
      expect(container.querySelectorAll('[dir="rtl"]').length).toBe(0);
      expect(screen.getByTestId("child").textContent).toBe("en");
      expect(screen.getByTestId("head").textContent).toBe(`${base.title} · Sovra Factory`);
    } else {
      expect(main.getAttribute("lang")).toBe("ar");
      expect(screen.getByTestId("child").textContent).toBe("ar");
    }
    cleanup();
  }
});

test("[WIRE-LANG] N2: under lang=ar every bilingual journey's page title is Arabic; English-only journeys keep the English title", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", SETS[0]!.host);
  for (const j of JOURNEYS) {
    expect(ARABIC.test(j.titleAr), `${j.slug}: titleAr`).toBe(true);
    router.query = Object.fromEntries([
      ...j.params.map((p, i) => [p.name, sample(p.name, i + 1)]),
      [LANG_PARAM, "ar"],
    ]);
    await openPage(j.slug);
    const want = journeyLocales(j).includes("ar") ? j.titleAr : j.title;
    expect(screen.getByTestId("head").textContent, j.slug).toBe(`${want} · Sovra Factory`);
    cleanup();
  }
});
