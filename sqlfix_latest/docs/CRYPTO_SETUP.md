# Crypto payments (NOWPayments)

Customers can pay for one month or one year of a plan, or for a lead pack, with USDC or USDT. Crypto cannot be charged again each month, so nothing renews.

1. In NOWPayments, add your wallet and enable **only USDC and USDT** in the coin settings. The payment page offers every coin that is enabled there.
2. Create an API key and set it as `NOWPAYMENTS_API_KEY` in the server's settings.
3. In Payment Settings, create the IPN secret and set it as `NOWPAYMENTS_IPN_SECRET`. Turn on recurrent notifications, so that a message that failed is sent again.
4. Webhook address: `https://acelune.com/backend/billing/webhook/crypto`. Each payment page sends it by itself from `PUBLIC_API_URL`, which must be `https://acelune.com/backend`.
5. Keep "partially paid" payments as partially paid. If the account marks small underpayments as finished, they count as paid here.
6. Apply the migration `20261228000100_leadx_crypto_payments.sql` before you start the new version, then restart the API and the worker.

The button appears only when both settings have a value. Test with one small lead pack first. Networks have a minimum payment, so the smallest pack may not work on an expensive network.

Prices come from `app/core/plans.py`, so a price change needs no work in NOWPayments. A payment page that was opened before the change keeps its old amount.

## What happens

- A payment counts when the message is signed, NOWPayments itself says `finished`, and the price and currency match the payment page.
- Paying the same plan again adds the time to the end. A bigger plan starts at once and the unused time of the smaller one is lost.
- The owner gets a reminder 5 days and 1 day before the end. An hourly job then moves the workspace to Free.
- Operators get a notice for a payment that is too small, a second deposit, a wrong price, or a payment to refund. Refunds are made by hand in NOWPayments.
- If no message at all arrived for a payment, open it in the NOWPayments dashboard and send the notification again. The hourly job repairs a payment only after its first message.
- A card subscription cannot replace a crypto plan with more than 5 days left. If an old card page is paid anyway, the subscription is cancelled, the crypto plan stays, and operators get a notice to refund the card payment in Razorpay or Stripe.
