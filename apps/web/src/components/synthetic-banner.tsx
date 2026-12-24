import { useOperatorI18n } from "@/operator/i18n";

export const SyntheticBanner = () => {
  const { texts } = useOperatorI18n();

  return (
    <aside
      role="status"
      aria-label={texts.syntheticBanner}
      className="border-b border-amber-300 bg-amber-100 px-4 py-2 text-center text-sm font-medium text-amber-950"
    >
      {texts.syntheticBanner}
    </aside>
  );
};
