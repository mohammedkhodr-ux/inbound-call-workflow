import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import type { ReactNode } from "react";

export const OPERATOR_LANGUAGE_STORAGE_KEY = "dda-operator-language";

export type OperatorLanguage = "en" | "ar";
export type OperatorDirection = "ltr" | "rtl";

const englishCopy = {
  consoleTitle: "DDA Operator",
  syntheticBanner: "Synthetic demo: no real citizen data.",
  language: "Language",
  english: "English",
  arabic: "Arabic",
  loading: "Loading operator console…",
  loadError: "The operator console could not be loaded. Try again.",
  signedInAs: "Signed in as",
  signOut: "Sign out",
  signingOut: "Signing out…",
  signOutError: "Sign-out failed. Try again.",
  signInTitle: "Sign in to the operator console",
  signInDescription:
    "Use the allowlisted synthetic identity. Authorization stays on the server.",
  operatorId: "Operator ID",
  signIn: "Sign in",
  signingIn: "Signing in…",
  signInValidation: "Enter synthetic-operator to use this demo.",
  signInError: "Sign-in failed. Confirm the demo is enabled and try again.",
} as const;

export type OperatorTexts = {
  [Key in keyof typeof englishCopy]: string;
};

export const operatorCopy: Record<OperatorLanguage, OperatorTexts> = {
  en: englishCopy,
  ar: {
    consoleTitle: "لوحة مشغل DDA",
    syntheticBanner: "عرض تجريبي اصطناعي: لا توجد بيانات مواطنين حقيقية.",
    language: "اللغة",
    english: "الإنجليزية",
    arabic: "العربية",
    loading: "جارٍ تحميل لوحة المشغل…",
    loadError: "تعذر تحميل لوحة المشغل. حاول مرة أخرى.",
    signedInAs: "تم تسجيل الدخول باسم",
    signOut: "تسجيل الخروج",
    signingOut: "جارٍ تسجيل الخروج…",
    signOutError: "تعذر تسجيل الخروج. حاول مرة أخرى.",
    signInTitle: "تسجيل الدخول إلى لوحة المشغل",
    signInDescription:
      "استخدم الهوية الاصطناعية المسموح بها. يبقى التحقق من الصلاحيات على الخادم.",
    operatorId: "معرّف المشغل",
    signIn: "تسجيل الدخول",
    signingIn: "جارٍ تسجيل الدخول…",
    signInValidation: "أدخل synthetic-operator لاستخدام هذا العرض التجريبي.",
    signInError: "تعذر تسجيل الدخول. تأكد من تفعيل العرض التجريبي وحاول مرة أخرى.",
  },
};

interface OperatorI18nValue {
  language: OperatorLanguage;
  dir: OperatorDirection;
  texts: OperatorTexts;
  setLanguage: (language: OperatorLanguage) => void;
}

const OperatorI18nContext = createContext<OperatorI18nValue | null>(null);

const storedLanguage = (): OperatorLanguage | null => {
  try {
    const value = window.localStorage.getItem(OPERATOR_LANGUAGE_STORAGE_KEY);
    return value === "en" || value === "ar" ? value : null;
  } catch {
    // Storage can be blocked; the English default and server authorization still work.
    return null;
  }
};

export const OperatorI18nProvider = ({ children }: { children: ReactNode }) => {
  // The server and the first hydration render always agree on English. A persisted choice is
  // applied in an effect afterwards, never during the hydration render itself.
  const [language, setLanguageState] = useState<OperatorLanguage>("en");
  const dir: OperatorDirection = language === "ar" ? "rtl" : "ltr";

  useEffect(() => {
    const stored = storedLanguage();
    if (stored !== null) {
      setLanguageState(stored);
    }
  }, []);

  useEffect(() => {
    document.documentElement.lang = language;
    document.documentElement.dir = dir;
  }, [dir, language]);

  const setLanguage = useCallback((next: OperatorLanguage) => {
    setLanguageState(next);
    try {
      window.localStorage.setItem(OPERATOR_LANGUAGE_STORAGE_KEY, next);
    } catch {
      // A blocked store must not prevent the in-memory language switch.
    }
  }, []);

  const value = useMemo<OperatorI18nValue>(
    () => ({ language, dir, texts: operatorCopy[language], setLanguage }),
    [dir, language, setLanguage]
  );

  return <OperatorI18nContext value={value}>{children}</OperatorI18nContext>;
};

export const useOperatorI18n = (): OperatorI18nValue => {
  const value = useContext(OperatorI18nContext);
  if (value === null) {
    throw new Error("useOperatorI18n must be used inside OperatorI18nProvider");
  }

  return value;
};
