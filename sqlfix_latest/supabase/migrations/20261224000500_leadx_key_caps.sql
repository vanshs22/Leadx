-- Monthly cap and cost per call for paid data keys, and the two map-data providers.
ALTER TABLE public.api_key_pool ADD COLUMN IF NOT EXISTS monthly_limit integer;
ALTER TABLE public.api_key_pool ADD COLUMN IF NOT EXISTS month_used integer NOT NULL DEFAULT 0;
ALTER TABLE public.api_key_pool ADD COLUMN IF NOT EXISTS usage_month text;
ALTER TABLE public.api_key_pool ADD COLUMN IF NOT EXISTS cost_per_call_usd numeric(10,5);
ALTER TABLE public.api_key_pool DROP CONSTRAINT IF EXISTS api_key_pool_provider_check;
ALTER TABLE public.api_key_pool ADD CONSTRAINT api_key_pool_provider_check CHECK (provider IN (
  'serper','firecrawl','anthropic','gemini','groq','openai','resend','linkedin_scraper','linkedin','instagram',
  'twilio','vapi','scrapingbee','bright_data','hunter','prospeo','millionverifier','zerobounce','neverbounce',
  'outscraper','dataforseo'));
