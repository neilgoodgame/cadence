import { afterEach, describe, expect, it, vi } from "vitest";
import { COACH_DELEGATED_SCOPES, createDelegatedJwt, VIEWER_DELEGATED_SCOPES } from "./auth";

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify(data), { status: 201, headers: { "Content-Type": "application/json" } });
}

describe("createDelegatedJwt", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // Issue #619: the backends enforce token scopes, so a scopeless request (which defaults to
  // activities:read) would leave a coach unable to schedule or comment while viewing an athlete.
  it.each([
    ["coach", COACH_DELEGATED_SCOPES],
    ["viewer", VIEWER_DELEGATED_SCOPES],
  ] as const)("asks for the %s relationship's scopes", async (role, scopes) => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ token: "t", token_type: "Bearer", expires_in: 3600 }));
    vi.stubGlobal("fetch", fetchMock);

    await createDelegatedJwt("usr_1", role);

    const body = JSON.parse(fetchMock.mock.calls[0][1].body as string);
    expect(body).toEqual({ athlete_id: "usr_1", scopes });
  });

  it("never delegates the coach scope, and gives a viewer no write scope", () => {
    expect(COACH_DELEGATED_SCOPES).not.toContain("coach");
    expect(VIEWER_DELEGATED_SCOPES.some((s) => s.endsWith(":write"))).toBe(false);
  });
});
