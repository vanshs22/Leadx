-- More data providers in the key pool, and API keys that may write.
ALTER TABLE public.api_key_pool DROP CONSTRAINT IF EXISTS api_key_pool_provider_check;
ALTER TABLE public.api_key_pool ADD CONSTRAINT api_key_pool_provider_check CHECK (provider IN (
  'serper','firecrawl','anthropic','gemini','groq','openai','resend','linkedin_scraper','linkedin','instagram',
  'twilio','vapi','scrapingbee','bright_data','brevo','hunter','prospeo','millionverifier','zerobounce','neverbounce',
  'outscraper','dataforseo','apollo','lusha','coresignal','crunchbase','peopledatalabs','fullenrich','google_places'));

-- Existing keys keep reading only.
ALTER TABLE public.leadx_api_keys ADD COLUMN IF NOT EXISTS can_write boolean NOT NULL DEFAULT false;
