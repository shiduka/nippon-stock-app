-- ==========================================
-- 最強データベース拡張 マイグレーション 002
-- Gemini引き継ぎ仕様書 (2026-12-25) 対応:
--   1. margin_regulations (売禁・貸株注意喚起・増担保規制)
--   2. delisting_watches (監理・整理・上場維持基準改善期間)
-- ==========================================

-- 1. margin_regulations (売禁・増担保規制テーブル)
CREATE TABLE IF NOT EXISTS public.margin_regulations (
    ticker_symbol VARCHAR(10) NOT NULL REFERENCES public.companies(ticker_symbol) ON DELETE CASCADE,
    regulation_date DATE NOT NULL,
    regulation_type VARCHAR(50) NOT NULL,       -- '売禁' / '貸株注意喚起' / '増担保' 等
    margin_rate DOUBLE PRECISION,               -- 増担保時の委託保証金率(%) 該当しない場合はNULL
    source VARCHAR(20) NOT NULL,                -- 'JSF'(日証金) / 'JPX'
    status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE', -- 'ACTIVE' / 'RELEASED'
    note TEXT,                                  -- 備考（実施内容・該当基準等）
    created_at TIMESTAMP WITH TIME ZONE DEFAULT timezone('utc'::text, now()),
    PRIMARY KEY (ticker_symbol, regulation_date, regulation_type)
);

CREATE INDEX IF NOT EXISTS idx_reg_date ON public.margin_regulations(regulation_date DESC);
CREATE INDEX IF NOT EXISTS idx_reg_status ON public.margin_regulations(status);

-- 2. delisting_watches (上場廃止・監理・整理・改善期間ウォッチテーブル)
CREATE TABLE IF NOT EXISTS public.delisting_watches (
    ticker_symbol VARCHAR(10) NOT NULL REFERENCES public.companies(ticker_symbol) ON DELETE CASCADE,
    watch_type VARCHAR(50) NOT NULL,            -- '監理銘柄（確認中）' / '監理銘柄（審査中）' / '整理銘柄' / '改善期間該当'
    designated_date DATE,                       -- 指定年月日・公表日
    market VARCHAR(50),                         -- 市場区分
    status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE', -- 'ACTIVE' / 'RELEASED'
    note TEXT,                                  -- 備考（超過計画開示・該当基準等）
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT timezone('utc'::text, now()),
    PRIMARY KEY (ticker_symbol, watch_type)
);

CREATE INDEX IF NOT EXISTS idx_delist_status ON public.delisting_watches(status);
CREATE INDEX IF NOT EXISTS idx_delist_type ON public.delisting_watches(watch_type);
