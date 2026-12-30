"""Say-it-once autopilot, past-win ideas, the website form, referral reward and area counts against the real database.
Run: WITH_WORKER=0 stack.sh python scripts/local_stack/growth_sql.py"""
import asyncio

from bank_sql import sql
from e2e_lib import seed_tenant

from app.api.prod import growth_tools_api as growth
from app.middleware.auth import TenantContext


async def no_limit(*args, **kwargs):
    return None


def main() -> None:
    growth.check_rate_limit_async = no_limit
    tid = seed_tenant("Growth")["tenant_id"]
    ctx = TenantContext(tenant_id=tid, role="owner", user_id="u", email="o@example.com")

    sql(f"""update tenants set settings = jsonb_set(coalesce(settings,'{{}}'), '{{outreach}}',
        '{{"sender_name":"Sam","postal_address":"1 Main St, Austin TX","product_description":"We add online booking to trade websites."}}') where id='{tid}'""")
    said = growth.Say(text="find 200 roofers in Texas without online booking, write, book calls")
    plan = asyncio.run(growth.say(tid, said, ctx))
    assert (plan["region"], plan["count"], plan["offer_category"], plan["per_day"]) == ("TX", 200, "booking", 25), plan
    started = asyncio.run(growth.approve(tid, said, ctx))
    row = sql(f"select status, auto_send, daily_email_limit, max_active_enrollments, locations::text from autonomous_campaigns where id='{started['campaign_id']}'")
    assert row.startswith("active|t|25|200|") and "TX" in row, row
    assert sql(f"select count(*) from email_sequence_steps s join autonomous_campaigns c on c.sequence_id=s.sequence_id where c.id='{started['campaign_id']}'") == "2"

    ids = [sql(f"insert into leads_global (fingerprint,name,state,city,category,source) values (gen_random_uuid()::text,'Roof {n}','TX','austin','roofing contractor','osm') returning id").split()[0] for n in range(22)]
    sql(f"insert into lead_assignments (lead_id,tenant_id,vertical,stage_slug) values ('{ids[0]}','{tid}','roofing','won'), ('{ids[1]}','{tid}','roofing','lost')")
    ideas = growth.ideas_for(tid)
    assert ideas["like_wins"] == [{"trade": "roofing contractor", "state": "TX", "wins": 1, "new_this_month": 22}], ideas
    assert [w["name"] for w in ideas["win_back"]] == ["Roof 1"], ideas

    assert asyncio.run(growth.areas(FakeRequest()))["areas"] is not None  # the function is reachable through the API
    areas = sql("select trade, city, state, leads from leadx_area_counts(1) where state='TX'")
    assert areas == "roofing contractor|Austin|TX|22", areas

    token = growth.form_token(tid)
    note = growth.Enquiry(name="Ana", email="ANA@example.org", message="Please call")
    for _ in range(2):
        assert asyncio.run(growth.send_enquiry(token, note, FakeRequest()))["ok"]
    assert sql(f"select count(*), min(email), min(source) from contacts where tenant_id='{tid}'") == "1|ana@example.org|website_form"
    assert sql(f"select count(*) from activities where tenant_id='{tid}' and subject='Message from your website (sender not confirmed)'") == "2"
    assert sql(f"select count(*) from notifications where tenant_id='{tid}' and kind='website_enquiry'") == "2"

    friend = seed_tenant("Friend")["tenant_id"]
    sql(f"update tenants set referred_by='{tid}', plan='starter', billing_status='active', created_at=now()-interval '20 days' where id='{friend}'")
    assert growth.reward_referrals() == 1
    assert growth.reward_referrals() == 0
    assert sql(f"select sum(rollover_credits) from usage_log where tenant_id='{tid}'") == "50"
    print("growth checks passed")


class FakeRequest:
    headers: dict = {}
    client = None


if __name__ == "__main__":
    main()
