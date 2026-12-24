import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import { useOperatorI18n } from "@/operator/i18n";
import { getOperatorDisplayIdentity, signOut } from "@/operator/session";

import { SyntheticBanner } from "./synthetic-banner";

interface OperatorShellProps {
  children?: ReactNode;
  loading?: boolean;
  error?: boolean;
  showSessionControls?: boolean;
}

export const OperatorShell = ({
  children,
  loading = false,
  error = false,
  showSessionControls = true,
}: OperatorShellProps) => {
  const { dir, language, setLanguage, texts } = useOperatorI18n();
  const [operatorId, setOperatorId] = useState<string | null>(null);
  const [signingOut, setSigningOut] = useState(false);
  const [signOutFailed, setSignOutFailed] = useState(false);

  useEffect(() => {
    setOperatorId(getOperatorDisplayIdentity());
  }, []);

  const finishSignOut = async () => {
    setSigningOut(true);
    setSignOutFailed(false);
    try {
      await signOut();
    } catch {
      // Server messages can contain request details; show only the localized, value-free error.
      setSigningOut(false);
      setSignOutFailed(true);
    }
  };

  return (
    <div
      dir={dir}
      lang={language}
      className="min-h-full bg-slate-50 text-slate-950"
    >
      <SyntheticBanner />
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-4 px-4 py-4 sm:px-6">
          <h1 className="text-xl font-semibold">{texts.consoleTitle}</h1>
          <div className="ms-auto flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-sm font-medium">
              <span>{texts.language}</span>
              <select
                aria-label={texts.language}
                className="rounded-md border border-slate-300 bg-white px-2 py-1.5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700"
                value={language}
                onChange={(event) => {
                  const next = event.target.value;
                  if (next === "en" || next === "ar") {
                    setLanguage(next);
                  }
                }}
              >
                <option value="en">{texts.english}</option>
                <option value="ar">{texts.arabic}</option>
              </select>
            </label>
            {showSessionControls ? (
              <>
                {operatorId === null ? null : (
                  <span className="text-sm text-slate-700">
                    {texts.signedInAs} <span dir="ltr">{operatorId}</span>
                  </span>
                )}
                <button
                  type="button"
                  className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700 disabled:opacity-60"
                  disabled={signingOut}
                  onClick={finishSignOut}
                >
                  {signingOut ? texts.signingOut : texts.signOut}
                </button>
              </>
            ) : null}
          </div>
        </div>
      </header>
      {signOutFailed ? (
        <p role="alert" className="bg-red-50 px-4 py-2 text-sm text-red-900">
          {texts.signOutError}
        </p>
      ) : null}
      <main id="operator-content" className="mx-auto max-w-7xl p-4 sm:p-6">
        {error ? (
          <p
            role="alert"
            aria-label={texts.loadError}
            className="rounded-md border border-red-200 bg-red-50 p-4 text-red-900"
          >
            {texts.loadError}
          </p>
        ) : loading ? (
          <p role="status" className="rounded-md bg-white p-4">
            {texts.loading}
          </p>
        ) : (
          children
        )}
      </main>
    </div>
  );
};
