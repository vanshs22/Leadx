"use client";

import { useEffect } from "react";

/** Keeps who sent a visitor (?ref=…) until they make a workspace. */
export function RememberRef() {
  useEffect(() => {
    const ref = new URLSearchParams(window.location.search).get("ref");
    if (ref && /^[0-9a-f]{32}$/.test(ref)) try { window.localStorage.setItem("leadx_ref", ref); } catch {}
  }, []);
  return null;
}
