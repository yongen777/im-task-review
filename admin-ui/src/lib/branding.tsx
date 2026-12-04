import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';

interface Branding {
  brand_name: string;
  brand_subtitle: string;
  bot_name: string;
  logo_url: string;
  export_watermark: string;
  enabled_platforms: string[];
  features: { knowledge_bot: boolean };
}

const defaults: Branding = {
  brand_name: 'IMTask',
  brand_subtitle: '办公任务调度平台',
  bot_name: '任务助手',
  logo_url: '',
  export_watermark: 'IMTask 任务数据统计',
  enabled_platforms: ['zdxlz'],
  features: { knowledge_bot: false },
};

const BrandingContext = createContext(defaults);

export function BrandingProvider({ children }: { children: ReactNode }) {
  const [branding, setBranding] = useState(defaults);

  useEffect(() => {
    const controller = new AbortController();
    fetch('/api/public/branding', { cache: 'no-store', signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) return;
        const data: Partial<Branding> & { ok?: boolean } = await response.json();
        if (data?.ok && !controller.signal.aborted) {
          const brand_name = data.brand_name || defaults.brand_name;
          setBranding({
            ...defaults,
            ...data,
            brand_name,
            brand_subtitle: data.brand_subtitle || defaults.brand_subtitle,
            bot_name: data.bot_name || defaults.bot_name,
            export_watermark: data.export_watermark || `${brand_name} 任务数据统计`,
          });
        }
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    document.title = `${branding.brand_name} ${branding.brand_subtitle} · 管理后台`;
  }, [branding.brand_name, branding.brand_subtitle]);

  return <BrandingContext.Provider value={branding}>{children}</BrandingContext.Provider>;
}

export function useBranding() {
  return useContext(BrandingContext);
}

export function BrandLogo({ fallback }: { fallback: ReactNode }) {
  const { logo_url } = useBranding();
  const [failedUrl, setFailedUrl] = useState('');
  if (!logo_url || failedUrl === logo_url) return fallback;
  return <img src={logo_url} alt="" referrerPolicy="no-referrer"
    className="h-full w-full rounded-[inherit] object-contain"
    onError={() => setFailedUrl(logo_url)} />;
}
