/**
 * Finding objects inside Steam's UI bundle, for both shapes the client has shipped:
 *  - webpack (older clients): `webpackChunksteamui` gives the require; factories are
 *    pre-filtered by their source text (`needle`), then evaluated;
 *  - native ES modules (current clients): Decky's loader parses the module scripts and
 *    exposes them as `DFLModules.modules` (exports) and `DFLModules.moduleScopes` (each
 *    module's top-level bindings, exported or not). There is no factory source to filter
 *    on, so `needle` is unused and only `pick` decides.
 * webpack is tried first, so a client that still has it behaves exactly as before.
 */

export interface ModuleHit {
  value: any;
  moduleId: string;
}

export interface SteamModules {
  kind: "webpack" | "esm";
  /** First object `pick` accepts: a module's exports object itself, or one of its values. */
  find(needle: string, pick: (value: any) => boolean): ModuleHit | null;
}

function tryPick(v: any, pick: (value: any) => boolean): boolean {
  if (!v || typeof v !== "object") return false;
  try { return pick(v); } catch { return false; }
}

function pickIn(container: any, pick: (value: any) => boolean): any {
  if (tryPick(container, pick)) return container;
  let keys: string[];
  try { keys = Object.keys(container); } catch { return undefined; }
  for (const k of keys) {
    let v: any;
    try { v = container[k]; } catch { continue; }
    if (tryPick(v, pick)) return v;
  }
  return undefined;
}

let req: any;
function webpack(): SteamModules | null {
  if (!req) (window as any).webpackChunksteamui?.push([[Math.random()], {}, (r: any) => { req = r; }]);
  const r = req;
  if (!r?.m) return null;
  return {
    kind: "webpack",
    find(needle, pick) {
      for (const id of Object.keys(r.m)) {
        let src = "";
        try { src = String(r.m[id]); } catch { continue; }
        if (!src.includes(needle)) continue;
        let exp: any;
        try { exp = r(id); } catch { continue; }
        if (!exp || typeof exp !== "object") continue;
        const v = pickIn(exp, pick);
        if (v !== undefined) return { value: v, moduleId: id };
      }
      return null;
    },
  };
}

function esm(): SteamModules | null {
  const dfl = (window as any).DFLModules;
  const maps: Map<string, any>[] = [dfl?.moduleScopes, dfl?.modules].filter((m) => m instanceof Map && m.size > 0);
  if (!maps.length) return null;
  return {
    kind: "esm",
    find(_needle, pick) {
      for (const map of maps) {
        for (const [id, m] of map) {
          if (!m || typeof m !== "object") continue;
          const v = pickIn(m, pick);
          if (v !== undefined) return { value: v, moduleId: id };
        }
      }
      return null;
    },
  };
}

export function steamModules(): SteamModules | null {
  return webpack() ?? esm();
}
