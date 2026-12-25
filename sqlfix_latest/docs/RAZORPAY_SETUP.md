# Razorpay setup (Indian business)

The code was tested against a local stand-in, not against real Razorpay, because no keys were available. Do step 5 in test mode before you go live.

## 1. Ask Razorpay first
Ask in writing whether they accept a business that sells business contact data, and ask them to turn on **Subscriptions** and **international payments**. Keep the answer.

## 2. Create the plans (dashboard, test mode first)
Subscriptions, Plans: one plan for each price you want to sell, for example Starter monthly and Starter yearly. The amount and currency you enter there is what the customer pays; the prices on our pricing page are only shown. Copy each `plan_...` id.

The list prices are in `docs/STRIPE_SETUP.md`, step 1. Growth and Agency became cheaper on 25 December 2026. The amount of a Razorpay plan cannot be edited: create new plans for both and put the new ids in the settings, or customers still pay the old amount.
**Before you replace an id, check that no active subscription uses it.** The server refuses a subscription whose plan id is not in the settings, so its renewals would not be recorded. Move those subscriptions to the new plan in Razorpay at the same time.

## 3. Settings on the server (API and worker, never the browser)
```
RAZORPAY_KEY_ID=...            RAZORPAY_KEY_SECRET=...
RAZORPAY_WEBHOOK_SECRET=...    # any long random text; enter the same text in step 4
RAZORPAY_CURRENCY=INR          # currency of lead packs (INR or USD); prices are in app/core/plans.py, LEAD_PACKS
RAZORPAY_PLAN_STARTER_MONTHLY=plan_...   RAZORPAY_PLAN_STARTER_ANNUAL=plan_...   (same for GROWTH, AGENCY, MANAGED)
APP_PUBLIC_URL=https://your-portal-domain
```
A plan without an id answers "not configured" for that plan only. With Stripe keys present too, set `BILLING_PROVIDER=razorpay`.

## 4. Webhook
Address: `https://acelune.com/backend/billing/webhook/razorpay`. Events: every `subscription.*` event and `payment_link.paid`.
The webhook is only a signal. LeadX then asks Razorpay for the real state, so repeated or late messages do no harm. A job repeats that check every hour for payment pages opened in the last 3 days, late payments and periods that have ended.
Razorpay turns a webhook off after 24 hours of failures. Turn it on again in the dashboard if that happens.

## 5. Check in test mode
1. Buy Starter. The plan changes within seconds of paying, and the checkout page notices by itself.
2. Buy Growth. The old subscription shows as cancelled in the Razorpay dashboard.
3. Settings, Billing: buy a lead pack; the extra leads appear once.
4. Cancel. The plan stays until the paid period ends.
5. Make a test payment fail. The workspace shows the late payment and keeps the plan for 3 days.

## What to know
- If a customer pays twice (two tabs, or an old link for a smaller plan), the bigger plan stays, the other subscription is ended, and the admin gets a notice "Refund a double payment". Refund it in the Razorpay dashboard.
- An upgrade is charged in full at once, starts a new period and ends the old subscription. Money for the unused days is not returned automatically.
- To move to a smaller plan, the customer cancels and subscribes again after the period ends.
- Refunds are made in the Razorpay dashboard. A refund does not take back the plan or the pack; cancel the subscription as well.
- GST invoices: ask your accountant whether Razorpay's invoices are enough for you.
