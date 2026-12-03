// FTF-UX07 (certifier N1): ONE map for the platform's access refusals, used on every screen.
// A refusal for who the user is -- signed out, wrong organization, a role without the right, a
// failed security check -- is never worded as retryable: it names the recovery that applies, in
// the page's language, with standard phrases. The codes are the backend's own
// (apps/api/app/auth/rbac_middleware.py, csrf_protection.py, oidc_login.py, model_role_routes.py).
import { phrase, resolveLocale, type Locale } from "./phrases";

type RecoveryPhrase =
  "recoverySignIn" | "recoveryPermission" | "recoverySecurityCheck" | "recoveryMembership";

const RBAC_RECOVERY: Record<string, RecoveryPhrase> = {
  not_authenticated: "recoverySignIn",
  role_not_authorized: "recoveryPermission",
  tenant_mismatch: "recoveryPermission",
  forbidden: "recoveryPermission",
  membership_not_active: "recoveryMembership",
  csrf_origin_mismatch: "recoverySecurityCheck",
  csrf_token_unavailable: "recoverySecurityCheck",
  csrf_token_mismatch: "recoverySecurityCheck",
};

/** The backend's access-refusal codes this map covers. */
export const RBAC_CODES: readonly string[] = Object.keys(RBAC_RECOVERY);

/** True for a backend access-refusal code (never an object-prototype key). */
export function isRbacCode(code: string | null | undefined): code is string {
  return typeof code === "string" && Object.hasOwn(RBAC_RECOVERY, code);
}

/** The shared text for an access refusal in the page's language, or null for any other code. */
export function rbacText(code: string | null | undefined, locale: Locale | string): string | null {
  return isRbacCode(code) ? phrase(RBAC_RECOVERY[code]!, resolveLocale(locale)) : null;
}
