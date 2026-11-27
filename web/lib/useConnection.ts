"use client";

import { useCallback, useSyncExternalStore } from "react";
import type { Connection } from "./api";

const KEY = "docai.connection";
const DEFAULT: Connection = {
  baseUrl: process.env.NEXT_PUBLIC_DOCAI_API_URL ?? "http://localhost:8000",
  apiKey: "",
};

const listeners = new Set<() => void>();
let cached: Connection | null = null;

function read(): Connection {
  if (cached) return cached;
  try {
    const raw = window.localStorage.getItem(KEY);
    cached = raw ? { ...DEFAULT, ...(JSON.parse(raw) as Partial<Connection>) } : DEFAULT;
  } catch {
    cached = DEFAULT;
  }
  return cached;
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

/** API URL + key, persisted in this browser only (a playground convenience). */
export function useConnection(): [Connection, (c: Connection) => void] {
  const conn = useSyncExternalStore(subscribe, read, () => DEFAULT);
  const save = useCallback((c: Connection) => {
    cached = c;
    try {
      window.localStorage.setItem(KEY, JSON.stringify(c));
    } catch {
      // storage unavailable (private mode); keep in memory
    }
    listeners.forEach((l) => l());
  }, []);
  return [conn, save];
}
