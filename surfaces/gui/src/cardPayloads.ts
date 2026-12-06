// Pure builders for the transcript/card items a server event becomes, kept out of App.tsx so
// they can be unit-tested. (Upstream keeps a larger file of these; here only what is ported.)
import type { Item } from "./types";

type PlanItem = Extract<Item, { kind: "planreq" }>;

/** `plan_proposed`. */
export function planItemFromPayload(d: any): PlanItem {
  // OPE-237: steps arrive only from auto-approve; anything malformed is dropped.
  const steps = Array.isArray(d?.steps)
    ? d.steps
        .filter((s: any) => s && typeof s === "object" && typeof s.kind === "string" && typeof s.target === "string")
        .map((s: any) => ({
          kind: s.kind,
          target: s.target,
          destination: typeof s.destination === "string" && s.destination ? s.destination : undefined,
          note: typeof s.note === "string" && s.note ? s.note : undefined,
          risky: !!s.risky,
        }))
    : undefined;
  return {
    kind: "planreq",
    plan: d?.plan || "",
    ...(steps ? { steps } : {}),
    ...(d?.auto_approve ? { autoApprove: true } : {}),
  };
}
