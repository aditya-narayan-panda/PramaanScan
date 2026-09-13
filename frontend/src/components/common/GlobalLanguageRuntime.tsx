import { useEffect, useRef } from "react";
import { translateTexts } from "@/api/translation";
import { useLanguage } from "@/context/LanguageContext";

const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "CODE", "PRE", "TEXTAREA", "INPUT"]);
const technical = /^(https?:\/\/|www\.|mailto:|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}$|[0-9a-f]{16,}$|[A-Z0-9_-]{10,}$)/i;

// Translations are the same for every visitor, so persisting them locally
// means a page only ever needs to hit the backend the *first* time a piece
// of text is seen in a given language - every reload and every later switch
// back to that language after that is instant, straight from disk.
const STORAGE_KEY = "pramaanscan-translation-cache-v1";
const BATCH_SIZE = 100;
const BATCH_CONCURRENCY = 4;

function loadPersistedCache(): Map<string, string> {
  const map = new Map<string, string>();
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return map;
    const parsed = JSON.parse(raw) as Record<string, Record<string, string>>;
    Object.entries(parsed).forEach(([lang, dict]) => {
      Object.entries(dict).forEach(([original, translated]) => map.set(`${lang}:${original}`, translated));
    });
  } catch {
    // Corrupt or unavailable storage - fall back to an empty cache.
  }
  return map;
}

function persistLanguageCache(language: string, cache: Map<string, string>) {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const all = raw ? (JSON.parse(raw) as Record<string, Record<string, string>>) : {};
    const dict: Record<string, string> = {};
    const prefix = `${language}:`;
    cache.forEach((value, key) => {
      if (key.startsWith(prefix)) dict[key.slice(prefix.length)] = value;
    });
    all[language] = dict;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(all));
  } catch {
    // Quota exceeded or storage disabled - translation still works, just
    // won't be cached across reloads.
  }
}

// Fetch all the missing batches with a handful of requests in flight at
// once instead of awaiting one batch at a time - cuts wall-clock time
// roughly by the concurrency factor on a page with lots of new text.
async function fetchMissing(
  missing: string[],
  language: string,
  cache: Map<string, string>,
  isStale: () => boolean,
) {
  const batches: string[][] = [];
  for (let i = 0; i < missing.length; i += BATCH_SIZE) batches.push(missing.slice(i, i + BATCH_SIZE));

  let cursor = 0;
  async function worker() {
    while (cursor < batches.length) {
      if (isStale()) return;
      const batch = batches[cursor++];
      try {
        const translated = await translateTexts(batch, language);
        batch.forEach((original, index) => cache.set(`${language}:${original}`, translated[index] ?? original));
      } catch {
        batch.forEach((original) => cache.set(`${language}:${original}`, original));
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(BATCH_CONCURRENCY, batches.length) }, worker));
}

export function GlobalLanguageRuntime() {
  const { language } = useLanguage();
  const languageRef = useRef(language);
  const translating = useRef(false);
  const textOriginals = useRef(new WeakMap<Text, string>());
  const attrOriginals = useRef(new WeakMap<Element, Map<string, string>>());
  const cache = useRef<Map<string, string> | null>(null);
  if (cache.current === null) cache.current = loadPersistedCache();

  useEffect(() => {
    languageRef.current = language;
    document.documentElement.lang = language;
    document.documentElement.dir = language === "ur" ? "rtl" : "ltr";

    if (language === "en") {
      // Restore original English text/attributes when returning to English.
      document.querySelectorAll("[data-ps-no-translate]").forEach(() => {});
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      const nodes: Text[] = [];
      while (walker.nextNode()) nodes.push(walker.currentNode as Text);
      nodes.forEach((node) => {
        const original = textOriginals.current.get(node);
        if (original !== undefined) node.nodeValue = original;
      });
      document.querySelectorAll<HTMLElement>("*").forEach((el) => {
        const originals = attrOriginals.current.get(el);
        originals?.forEach((value, attr) => el.setAttribute(attr, value));
      });
      return;
    }

    const translatePage = async () => {
      if (translating.current) return;
      translating.current = true;
      try {
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        const nodes: Text[] = [];
        const originals: string[] = [];
        while (walker.nextNode()) {
          const node = walker.currentNode as Text;
          const parent = node.parentElement;
          if (!parent || SKIP_TAGS.has(parent.tagName) || parent.closest("[data-ps-no-translate]")) continue;
          const raw = textOriginals.current.get(node) ?? node.nodeValue ?? "";
          if (!textOriginals.current.has(node)) textOriginals.current.set(node, raw);
          const value = raw.trim();
          if (!value || value.length < 2 || technical.test(value)) continue;
          nodes.push(node);
          originals.push(value);
        }

        const unique = [...new Set(originals)];
        const missing = unique.filter((x) => !cache.current!.has(`${language}:${x}`));
        if (missing.length) {
          await fetchMissing(missing, language, cache.current!, () => languageRef.current !== language);
          if (languageRef.current === language) persistLanguageCache(language, cache.current!);
        }
        if (languageRef.current !== language) return;
        nodes.forEach((node, index) => {
          const translated = cache.current!.get(`${language}:${originals[index]}`);
          if (translated) node.nodeValue = (node.nodeValue ?? "").replace(originals[index], translated);
        });

        const attrs = ["placeholder", "aria-label", "title"];
        document.querySelectorAll<HTMLElement>("input,textarea,button,[title],[aria-label]").forEach((el) => {
          if (el.closest("[data-ps-no-translate]")) return;
          for (const attr of attrs) {
            const value = el.getAttribute(attr);
            if (!value || value.length < 2 || technical.test(value)) continue;
            let originalsForEl = attrOriginals.current.get(el);
            if (!originalsForEl) {
              originalsForEl = new Map();
              attrOriginals.current.set(el, originalsForEl);
            }
            const original = originalsForEl.get(attr) ?? value;
            originalsForEl.set(attr, original);
            const translated = cache.current!.get(`${language}:${original}`);
            if (translated) el.setAttribute(attr, translated);
          }
        });
      } finally {
        translating.current = false;
      }
    };

    const timer = window.setTimeout(translatePage, 80);
    const observer = new MutationObserver(() => {
      if (!translating.current) window.setTimeout(translatePage, 40);
    });
    observer.observe(document.body, { subtree: true, childList: true });

    return () => {
      window.clearTimeout(timer);
      observer.disconnect();
    };
  }, [language]);

  return null;
}
