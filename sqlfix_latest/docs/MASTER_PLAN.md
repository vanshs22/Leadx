# LeadX master plan: fix it, beat the others, sell it

Written 23 December 2026 from the code at `fad5a93`, live free runs made the same day, and public pricing pages. Nothing in this plan is built yet.

## 1. The short version

LeadX already has more parts than most tools it wants to compete with. The problem is not missing features. Several important parts are not connected, some lose work, and most paid and email paths have only been tested with fakes.

**Where LeadX can win:** agencies and sellers who target *local businesses* (dentists, roofers, clinics, gyms, law firms). Apollo-style tools are built around office workers with LinkedIn profiles. LeadX is built around the business itself.

**Where it cannot win for free:** a ready-made database of people at large companies. No free source replaces that. Use the paid fallback there, and do not advertise otherwise.

**The promise to sell:** *"Tell us the trade and the city. Get exclusive leads with proof for every fact, a reason to contact them now, and a reply that becomes a deal. A bad lead is credited back."*

**Order of work:** make it correct (Phase 0), get the contact data up (1), send safely (2), automate (3), finish the CRM (4), then add what nobody else has (5).

## 2. What I measured today

Two live runs, free sources only, no paid keys, target 25 leads each in Austin, TX:

| | Dentists | Software companies |
|---|---|---|
| Leads delivered | 25 of 25 | 25 of 25 |
| Time | 108 s | 125 s |
| Has phone | 25 | 25 |
| Has website | **0** | 24 |
| Has email | **0** | 17 (14 are shared inboxes such as `info@`) |
| Has a person's name | 25 (official US health registry) | **2** |
| Email confirmed as real | 0 | 0 (all "unknown") |
| Typical website fetch | hits the 20 s limit | hits the 20 s limit |

What this shows:

- **The target is met by count, not usefulness.** The dentist run stopped at 25 phone-only leads. The default rule accepts "phone or email", so an email campaign on that list sends nothing.
- **An earlier Austin run was much better** (777 dentists, 590 websites, 403 emails). Today Overture Maps, the main free source of websites, failed in both runs and only wrote a log line. The cause was ours: the database reader signed its requests with our Amazon email keys, and the public bucket refused them. This is fixed (a direct check now finds 1,021 Austin dentists, 881 websites and 436 emails in about 5 seconds). Even so, the product must tell the user when a main source is down.
- **The "timing" score is misleading.** These dentists scored 100 for timing with no buying signal. It measures how fresh the data is, not whether they are ready to buy.
- **Backend tests:** 21 fail and 1 file cannot load. I have not sorted which are real faults and which are outdated tests.

## 3. What is wrong now

### Lead generation

| Problem | Effect |
|---|---|
| A failed main source is hidden | Weak lists look like success |
| Default rule accepts phone-only leads | Email campaigns have nobody to email |
| Most websites reach the 20 s limit | Slow, and data is lost |
| Few decision-makers outside healthcare | 2 of 25 today; about 6% in earlier tests |
| No confirmed mailboxes | Guessed emails can bounce and damage the sender |
| The "why now" engine has 15 signal types but no collector feeds it; it only accepts data posted to an API | The best selling point is mostly empty |
| Of the paid people-data tools listed, only Apollo and Hunter have built-in enrichment | Others need extra setup, although they appear in the catalogue |
| LinkedIn cookie and Instagram login scraping exist | Accounts can be banned; legal and sales risk |

### Email

| Problem | Effect |
|---|---|
| **Resend is in the sending path, but its policy bans cold outreach.** Amazon SES bans bought or rented lists and watches for unsolicited mail. Brevo's rules require consent where the law does and advise against bought lists | The whole platform account can be closed, stopping every client |
| All clients share the platform's SMTP, Resend and Brevo accounts and daily limits | One bad client hurts all; volume is very low |
| No client can connect several mailboxes | This is the core of Instantly |
| Follow-ups are not sent in the same email thread | They look like new cold emails |
| Bounce rate is shown but never stops sending | A bad list can ruin a domain |
| After a timeout, the next provider may send the same email | A lead can get it twice |
| Replies match on the sender's address only | A reply from a colleague is not linked to the lead |
| One shared reply mailbox; the client can be guessed from the address | **A reply could reach the wrong client** |
| Editing a sequence deletes its steps, then adds them back | A failure in between leaves an empty live sequence |

### Automation (GTM)

| Problem | Effect |
|---|---|
| **A positive reply does not create a deal unless the client built a rule.** I reproduced it: event marked "done", 0 deals | The most important moment in the product is lost |
| A job can process a different event from the one it was given | Wrong or late actions |
| Runs that are over a limit or in cooldown are queued, then forgotten | Work silently lost |
| A retry starts again from the first action | Duplicate tasks and alerts |
| If the worker dies mid-event, I found nothing that picks it up again | Event stuck forever |
| **One client's rule can change a lead's scores for every client** | Clients affect each other's data |
| No wait, branch or "or" conditions | Cannot build a real play |

### CRM

Good base: companies, contacts, deals, stages, tasks, notes, activities, reports, a weighted forecast, import, saved views.

Gaps: tasks made by automation are not linked to the lead; connected CRMs receive leads but I found no sync back; no meeting booking that moves a deal; HubSpot and Salesforce delivery has never run against real accounts.

### Platform

- No overall request limit for signed-in users.
- Next.js needs a major upgrade to clear security advisories.
- Several modules do the same job (about eight for discovery), which makes fixes easy to miss.

## 4. The plan

Each phase has a gate. The next phase starts only when the gate passes.

### Phase 0. Make it correct *(first, no new features)*

1. A positive reply always creates one deal, one linked task and one alert, and stops the sequence. Client rules add to this and never replace it.
2. Each job handles its own event. Queued runs resume. Each action is recorded, so a retry skips finished ones. Stuck events recover.
3. Move client-specific scores and states off the shared lead record.
4. Match replies by message ID first, then sender. If the client is not certain, send the reply to an admin queue and never guess.
5. Stop the second send after an unclear timeout. Save sequence edits in one step.
6. Remove Resend and Brevo from cold email. Keep them for account mail such as password resets and alerts.
7. Show source health on every run: "Overture was down, so this list has fewer websites."
8. Sort the 22 test problems: fix the code, or correct the test with a written reason.
9. Turn off LinkedIn cookie and Instagram login scraping by default.

**Gate:** a test sends a positive reply and gets exactly one deal, even when the worker is killed midway. A two-client test shows no shared changes or replies. All tests pass.

### Phase 1. Better leads, free first

**1a. Count only useful leads.** The user picks the channel: email, phone or both. A lead counts only if it can be used on that channel. A shortfall is shown with its reason.

**1b. Faster fetching.** Find why sites reach 20 s. Fetch the home, contact and about/team pages together, and save partial results when time runs out.

**1c. Find the owner for free.** Try in order: official registries (US health, Companies House, state licence boards where terms allow), the site's team page and structured data, review replies signed by the owner, then public search results.

**1d. Confirm emails.** Learn each company's address pattern from known addresses, generate candidates, then check the mailbox. This needs a server with port 25 open. Catch-all domains stay "risky" and are never called verified.

**1e. Real "why now" signals.** Build collectors in this order:

| Signal | Free source |
|---|---|
| Hiring reception or marketing staff | Company careers page and public job boards |
| New business or new location | Registries and changes between Overture releases |
| Website problems or no online booking | Pages already fetched |
| Rating drop or unanswered bad reviews | Where the source's terms allow |
| Running ads | Ad tags on the site; public ad libraries where they cover the country |
| Permits and expansion | City open-data portals, starting with a few large cities |

Fix the timing score to use only these signals. No signal means "unknown", not 100.

**1f. Paid fallback, only for the missing field.**

| Missing | Free first | Then paid |
|---|---|---|
| Business | Overture, registries, OpenStreetMap, directories that allow it | Serper, then Google Places |
| Website | Overture, website finder, own search server | Serper |
| Blocked page | Direct, then browser | Firecrawl, last |
| Owner | Registry, team page, structured data | Apollo |
| Work email | Site, pattern, mailbox check | Hunter, then Apollo |
| Mailbox check | Own checker | A paid verifier |
| Direct phone | Site, registry | One phone vendor, on request only |

Before each paid call, show the likely cost and stop at the client's limit. After each result, record hit rate and price so the cheapest good source goes first. Do not add more vendors until these work with real keys.

**Gate:** on a fixed set of 500 businesses (5 trades, 5 cities), measured after each change:

| Measure | Now | Target |
|---|---|---|
| Any email, when a website exists | about 38% earlier; 17 of 24 today | 60% |
| Named owner, non-healthcare | about 6–8% | 25% free, 50% with paid |
| Hard bounces on a real send | never measured | under 2% |
| Typical fetch time | 20 s | under 8 s |
| At least one real signal | near 0 | 40% |

These targets are goals, not promises. The first full run of the set will confirm or change them.

### Phase 2. Email that is safe to sell

1. **Clients connect their own mailboxes.** Start with SMTP/IMAP and app passwords, which work without a Google review. Add Google and Microsoft sign-in next. Google's sign-in route for reading mail can need a yearly security assessment, so start that application early. The current Outlook permission also lacks the right to send.
2. **Mailbox pool:** several per campaign, each with its own limit, slow ramp-up and health. Follow-ups always use the same mailbox and thread.
3. **Domain check** before sending: SPF, DKIM, DMARC, with the exact record to paste.
4. **Automatic brakes:** pause a mailbox at 2% hard bounces or 0.1% complaints and explain why. Gmail and Yahoo set 0.3% as the complaint ceiling.
5. **One inbox:** all replies, AI draft, one-click approve. Out-of-office replies pause the lead and restart on the return date.
6. **A/B tests judged by positive replies**, not opens. Open tracking stays off by default because it is unreliable and can hurt delivery.
7. **No fake warm-up network.** Exchanging fake mail carries policy risk. Use slow ramp-up and real sending.
8. **Every email must cite a stored fact.** If there is no proof, the sentence is removed.

**Gate:** real test mailboxes on Google and Microsoft: send, thread, reply, unsubscribe, bounce and pause all proven. Then a small real campaign with bounces under 2%.

### Phase 3. Automation people can use

1. Add wait, branch, "and/or", stop conditions and a run history that shows each step.
2. **Ready-made plays before a blank canvas.** Each has a preview: "this would have matched 14 leads last week".
   - Hiring a receptionist: pitch online booking
   - Rating fell: pitch reputation help
   - New business: pitch a website and launch
   - No website but good reviews: pitch a website
   - Lost deal, 90 days later: try again if something changed
3. Email, call task and LinkedIn *manual* task in one sequence. LinkedIn is never automated.
4. Approval levels per play: suggest only, approve each, or automatic within limits.
5. A visual editor last, on the same engine.

**Gate:** each play runs from signal to deal on test data, survives a worker restart, and creates no duplicates.

### Phase 4. A CRM that is enough on its own

1. Every task, email, call and reply appears on one lead and deal timeline.
2. Booking link (Cal.com or Google Calendar). A booking moves the deal and stops emails.
3. Two-way sync with HubSpot first, then Salesforce, with a clear rule for which side wins.
4. Custom fields in lists, filters, import and rules.
5. Today page: replies, calls, deals going cold, and why each matters.
6. Simple dialler: click to call, outcome, next task.

Do not copy Salesforce's depth. Small teams buy speed; large teams keep Salesforce and connect LeadX.

**Gate:** a real HubSpot test account stays in step both ways, with no duplicates.

### Phase 5. What the others do not combine

1. **Proof on every fact:** source, date and confidence, one click away.
2. **Exclusive leads:** a client holds a trade and area; the lead is not sold to another client.
3. **Pay for usable leads:** automatic credit for a bounce, wrong number or closed business.
4. **Cost receipt per lead:** what was free, what was paid and why.
5. **Learns from your wins:** scoring uses replies and closed deals, not guesses.
6. **"Prove it" page:** public hit and bounce rates by trade and city, updated from real runs.
7. **Agency mode:** own brand, client reports, prices and margin.
8. **Sample first:** 10 real leads for the visitor's trade and city before payment.
9. **Connect to AI assistants (MCP)** and a simple table view with AI columns for users coming from Clay.

Parts of 1, 2, 3, 5, 7 and 8 exist in code. The work is to finish them, prove them and put them at the front of the product.

## 5. Against the others

| | They are strong at | Their public price | LeadX's better version |
|---|---|---|---|
| **Clay** | Flexible tables, many data vendors | $185 and $495 a month, two usage meters | No table to build: ready plays, free sources first, one price per usable lead |
| **Apollo** | Large people database | About $49, $79, $119 per seat a month, billed yearly | Local businesses, exclusive, proof per fact, credit for bad data |
| **Instantly** | Many mailboxes, high volume | From about $38 a month billed yearly; leads cost extra | Fewer, better emails, each tied to a real event; leads and CRM included |
| **HubSpot** | Complete, polished CRM | $90–100 per seat plus $1,500 set-up (Sales Pro) | Finds the leads itself; syncs to HubSpot if they have it |
| **Salesforce** | Large, complex teams | $25 to $550 per user a month | Ready the same day; feeds Salesforce rather than replacing it |

Prices come mostly from third-party pages that sometimes disagree. Check each vendor's own page before printing them in marketing.

**Do not claim yet:** "verified emails", "better data than Apollo", "real-time intent" or any delivery rate. Each needs its phase gate first.

**First customer:** agencies serving one local trade. They feel the pain, buy leads every month and can bring many clients.

**Pricing shape to test:** a monthly plan with a number of *usable* leads and one exclusive area, no per-seat fee, and paid look-ups at a visible price. Set the numbers after Phase 1 shows the real cost per lead.

## 6. What I need from you

| Needed | For | When |
|---|---|---|
| Permission to apply missing database updates to the live Supabase | Everything live | End of Phase 0 |
| A small server with port 25 open, and a spare domain | Checking mailboxes | Phase 1 |
| Keys for Serper, Hunter and Apollo, with a small spending limit | Proving the paid fallback | Phase 1 |
| Two or three test mailboxes (Google and Microsoft) on a spare domain | Email tests | Phase 2 |
| HubSpot developer test account | Two-way sync | Phase 4 |

Never paste keys in chat. Add them in the environment's settings.

## 7. Risks

- **Email law differs by country.** The US allows cold business email with rules. The EU, UK and Canada are stricter; keep the EU/UK block and add Canada. Get a lawyer's review before selling email there.
- **Free sources change or fail.** Hence source health, at least two sources per field, and a paid fallback.
- **Directory and social sites may forbid scraping.** Continue to obey `robots.txt` and never bypass a challenge.
- **Too many features.** The code already has more than users can see working. No Phase 5 item starts before Phases 0–2 pass.

## 8. How this was checked

Checked: code reading across lead generation, email, automation and connectors; two live free runs; the lost-deal fault reproduced; the backend test suite run in parallel parts; public pricing and policy pages.

Not checked: any paid data key, real email delivery, real HubSpot or Salesforce accounts, Stripe, or the live Supabase database. Faults other than the lost deal were found by reading code, not reproduced.

Sources: [Clay plans](https://university.clay.com/docs/plans-and-billing), [Clay price index](https://flexprice.io/pricing-index/clay), [Apollo pricing](https://www.apollo.io/pricing), [Apollo price comparison](https://www.salesgear.io/blog/apollo-pricing/), [Instantly pricing](https://instantly.ai/pricing.md), [HubSpot Sales pricing](https://www.hubspot.com/pricing/sales), [CRM cost list](https://crmswitch.com/buying-crm/crm-cost-list), [Resend acceptable use](https://resend.com/legal/acceptable-use), [Amazon SES review FAQ](https://docs.aws.amazon.com/ses/latest/DeveloperGuide/faqs-enforcement.html), [Brevo anti-spam policy](https://www.brevo.com/legal/antispampolicy/), [Google restricted access review](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification), [bulk sender rules](https://redsift.com/guides/bulk-email-sender-requirements).
