import { useCallback, useRef } from "react";

/** For refetches that overlap: an answer older than one already applied is dropped. */
export function useLatest() {
  const asked = useRef(0);
  const applied = useRef(0);
  return useCallback(<T>(request: Promise<T>, apply: (value: T) => void, fail: () => void) => {
    const n = ++asked.current;
    const unlessStale = (then: () => void) => {
      if (n < applied.current) return;
      applied.current = n;
      then();
    };
    request.then(
      (value) => {
        unlessStale(() => {
          apply(value);
        });
      },
      () => {
        unlessStale(fail);
      },
    );
  }, []);
}
